"""Developer webhooks, tested against a real local HTTP receiver."""
import hashlib
import hmac
import io
import json
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from api_keys.models import DeveloperApp, WebhookEndpoint, WebhookJob
from api_keys.webhooks import WebhookURLError, validate_webhook_url
from translation.choices import TranslationStatus
from translation.models import SpeechTranslation, TextTranslation
from wallet.models import Wallet

User = get_user_model()


class Receiver:
    """Tiny HTTP server recording every POST; can be told to fail the first N requests."""

    def __init__(self, fail_first=0):
        self.calls, self.fail_left = [], fail_first
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.calls.append({"path": self.path, "headers": dict(self.headers), "body": body})
                code = 500 if outer.fail_left > 0 else 200
                outer.fail_left -= 1
                self.send_response(code)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def verify_webhook(req_body: bytes, signature: str, secret: str) -> bool:
    """Exactly the verification snippet from the developer docs."""
    expected = hmac.new(secret.encode("utf-8"), req_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def finish(status, **fields):
    """Stand-in for the Celery job: mark the record finished the way the real tasks do."""
    def run(translation_id, *args, **kwargs):
        rec = (TextTranslation.objects.filter(id=translation_id).first()
               or SpeechTranslation.objects.get(id=translation_id))
        rec.status = status
        for k, v in fields.items():
            setattr(rec, k, v)
        rec.save()
    return run


@override_settings(DEBUG=True, WEBHOOK_ALLOW_PRIVATE_HOSTS=True, CELERY_TASK_ALWAYS_EAGER=True)
class WebhookDeliveryTests(TransactionTestCase):
    def setUp(self):
        from core.celery import app as celery_app
        celery_app.conf.task_always_eager = True
        self.user = User.objects.create_user(email="dev@example.com", password="pw-12345")
        self.user.user_type = "customer"
        self.user.save()
        w = Wallet.fetch_for_user(self.user)
        w.balance = Decimal("100")
        w.save()
        self.app = DeveloperApp.objects.create(user=self.user, name="shop")
        self.client = APIClient()
        self.client.credentials(HTTP_X_CLIENT_ID=self.app.client_id, HTTP_X_CLIENT_SECRET=self.app.client_secret)
        self.rx = Receiver()
        self.addCleanup(self.rx.close)

    def post_document(self, **extra):
        f = io.BytesIO(b"Hello world"); f.name = "report.txt"
        data = {"file": f, "target_language": "yo", "source_language": "en", **extra}
        return self.client.post("/api/v1/translations/text/document/", data, format="multipart")

    def test_document_completed_is_signed_and_matches_docs(self):
        done = finish(TranslationStatus.COMPLETED, translated_file_url="https://cdn.example/out.txt")
        with patch("translation.views.structured.async_ebook_translation_task.delay", side_effect=done):
            r = self.post_document(webhook_url=f"{self.rx.url}/hook")
        self.assertEqual(r.status_code, 200, r.content)

        self.assertEqual(len(self.rx.calls), 1)
        call = self.rx.calls[0]
        self.assertEqual(call["path"], "/hook")
        self.assertTrue(verify_webhook(call["body"], call["headers"]["X-Echo-Signature"], self.app.client_secret))
        payload = json.loads(call["body"])
        self.assertEqual(payload["event_type"], "document.translation.completed")
        self.assertEqual(payload["job_id"], r.json()["translation_id"])
        self.assertEqual(payload["data"]["status"], "success")
        self.assertEqual(payload["data"]["document_type"], "t2t")
        self.assertEqual(payload["data"]["target_language"], "yo")
        self.assertEqual(payload["data"]["translated_file_url"], "https://cdn.example/out.txt")
        self.assertTrue(payload["created_at"].endswith("Z"))

    def test_registered_endpoint_also_receives_and_failure_event(self):
        WebhookEndpoint.objects.create(developer_app=self.app, url=f"{self.rx.url}/registered")
        done = finish(TranslationStatus.FAILED, error_message="No text found in document")
        with patch("translation.views.structured.async_ebook_translation_task.delay", side_effect=done):
            self.post_document(webhook_url=f"{self.rx.url}/per-request")
        paths = sorted(c["path"] for c in self.rx.calls)
        self.assertEqual(paths, ["/per-request", "/registered"])
        payload = json.loads(self.rx.calls[0]["body"])
        self.assertEqual(payload["event_type"], "document.translation.failed")
        self.assertEqual(payload["data"]["error"], "No text found in document")

    def test_audio_job_uses_audio_event(self):
        done = finish(TranslationStatus.COMPLETED, translated_audio_url="https://cdn.example/out.wav")
        wav = io.BytesIO(b"RIFF....WAVE"); wav.name = "a.wav"
        with patch("translation.views.structured.async_voice_translation_task.delay", side_effect=done), \
             patch("translation.cloud_storage.cloud_storage.is_available", return_value=False):
            self.client.post("/api/v1/translations/speech/document/",
                             {"audio_file": wav, "target_language": "sw", "webhook_url": f"{self.rx.url}/a"},
                             format="multipart")
        payload = json.loads(self.rx.calls[0]["body"])
        self.assertEqual(payload["event_type"], "audio.translation.completed")
        self.assertEqual(payload["data"]["document_type"], "s2s")
        self.assertEqual(payload["data"]["translated_file_url"], "https://cdn.example/out.wav")

    def test_failed_delivery_is_retried(self):
        self.rx.fail_left = 2  # receiver answers 500 twice, then 200
        done = finish(TranslationStatus.COMPLETED)
        with patch("translation.views.structured.async_ebook_translation_task.delay", side_effect=done):
            self.post_document(webhook_url=f"{self.rx.url}/flaky")
        self.assertEqual(len(self.rx.calls), 3)
        self.assertEqual(WebhookJob.objects.get().attempts, 3)

    def test_each_event_sent_once_even_if_record_saved_again(self):
        done = finish(TranslationStatus.COMPLETED)
        with patch("translation.views.structured.async_ebook_translation_task.delay", side_effect=done):
            r = self.post_document(webhook_url=f"{self.rx.url}/once")
        rec = TextTranslation.objects.get(id=r.json()["translation_id"])
        rec.title = "renamed"
        rec.save()
        self.assertEqual(len(self.rx.calls), 1)

    def test_web_users_never_create_webhook_jobs(self):
        from rest_framework_simplejwt.tokens import AccessToken
        web = APIClient()
        web.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.user)}")
        f = io.BytesIO(b"Hello"); f.name = "a.txt"
        with patch("translation.views.structured.async_ebook_translation_task.delay"):
            web.post("/api/v1/translations/text/document/",
                     {"file": f, "target_language": "yo", "webhook_url": f"{self.rx.url}/x"}, format="multipart")
        self.assertFalse(WebhookJob.objects.exists())


@override_settings(DEBUG=False, WEBHOOK_ALLOW_PRIVATE_HOSTS=False)
class WebhookURLSafetyTests(TransactionTestCase):
    def test_rejects_internal_and_plain_http_urls(self):
        for url in ("http://example.com/hook",                        # not https
                    "https://127.0.0.1/hook",                         # loopback
                    "https://169.254.169.254/latest/meta-data/",      # cloud metadata
                    "https://10.0.0.5/hook",                          # private network
                    "https://localhost/hook",
                    "ftp://example.com/x"):
            with self.assertRaises(WebhookURLError, msg=url):
                validate_webhook_url(url)

    def test_api_request_with_internal_webhook_url_is_rejected(self):
        user = User.objects.create_user(email="d2@example.com", password="pw-12345")
        app = DeveloperApp.objects.create(user=user, name="x")
        c = APIClient()
        c.credentials(HTTP_X_CLIENT_ID=app.client_id, HTTP_X_CLIENT_SECRET=app.client_secret)
        f = io.BytesIO(b"Hello"); f.name = "a.txt"
        r = c.post("/api/v1/translations/text/document/",
                   {"file": f, "target_language": "yo", "webhook_url": "https://169.254.169.254/x"},
                   format="multipart")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"], "INVALID_WEBHOOK_URL")
        self.assertFalse(TextTranslation.objects.exists())
