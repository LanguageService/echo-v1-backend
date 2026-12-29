"""Uploads to S3 must leave the caller's file readable.

boto3's ``upload_fileobj`` closes the file object it receives. Production uploads the
input file first and then reads it for ASR/OCR/document processing, which failed with
"I/O operation on closed file" for every speech, image and document request.
"""
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from translation.cloud_storage import CloudStorageService
from translation.models import TextTranslation

User = get_user_model()


class ClosingS3Client:
    """Behaves like boto3: reads the whole object, then closes it."""

    def __init__(self):
        self.uploads = {}

    def upload_fileobj(self, fileobj, bucket, key, ExtraArgs=None):
        self.uploads[key] = (fileobj.read(), ExtraArgs)
        fileobj.close()


def s3_storage():
    storage = CloudStorageService.__new__(CloudStorageService)
    storage.client = ClosingS3Client()
    storage.config = SimpleNamespace(provider="s3", region="eu-west-1", bucket_name="bucket")
    storage.get_bucket_name = lambda: "bucket"
    return storage


class UploadKeepsFileOpenTests(TestCase):
    def test_file_is_still_readable_after_s3_upload(self):
        storage = s3_storage()
        upload = SimpleUploadedFile("clip.wav", b"RIFF-audio-bytes", content_type="audio/wav")
        upload.read(4)  # caller already consumed part of it
        url = storage._upload_file(upload, "translation/x/speech/clip.wav", resource_type="video")

        self.assertEqual(url, "https://bucket.s3-eu-west-1.amazonaws.com/translation/x/speech/clip.wav")
        body, extra = storage.client.uploads["translation/x/speech/clip.wav"]
        self.assertEqual(body, b"RIFF-audio-bytes")  # whole file, not the unread tail
        self.assertEqual(extra["ContentType"], "audio/wav")
        self.assertFalse(upload.closed)
        self.assertEqual(upload.read(), b"RIFF-audio-bytes")  # rewound for ASR/OCR


class DocumentUploadIsStashedTests(TestCase):
    def test_document_upload_is_copied_to_cloud_for_the_worker(self):
        from translation.views.structured import stash_document_upload
        user = User.objects.create_user(email="doc-stash@example.com", password="x-12345678")
        record = TextTranslation.objects.create(user=user, original_language="en", target_language="sw", mode="LARGE")
        upload = SimpleUploadedFile("hours.docx", b"PK-docx", content_type="application/octet-stream")
        storage = s3_storage()
        storage.is_available = lambda: True
        with patch("translation.cloud_storage.cloud_storage", storage):
            stash_document_upload(record, upload)
        record.refresh_from_db()
        self.assertTrue(record.original_file_url.startswith("https://bucket.s3-eu-west-1.amazonaws.com/"))
        self.assertFalse(upload.closed)
