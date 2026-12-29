"""Image translation: read the text in a picture and translate it (Gemini mocked)."""
import io
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APITestCase

from api_keys.models import DeveloperApp
from translation.models import ImageTranslation
from translation.orchestrator import _image_mime_type, _parse_image_reply
from wallet.models import Wallet

User = get_user_model()
URL = "/api/v1/translations/image/"


def jpeg(name="sign.jpg"):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (40, 20), "white").save(buf, "JPEG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/jpeg")


def gemini_reply(payload):
    return SimpleNamespace(text=json.dumps(payload, ensure_ascii=False), usage_metadata=None)


GOOD = {"source_text": "Welcome to the market", "source_language": "en", "translated_text": "Ẹ kú àbọ̀ sí ọjà"}


class ImageTranslationAPITests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="img@example.com", password="x-12345678")
        self.user.is_active = True
        self.user.save()
        self.client.force_authenticate(self.user)
        self.set_balance("5")

    def set_balance(self, amount):
        wallet = Wallet.fetch_for_user(self.user)
        wallet.balance = Decimal(amount)
        wallet.save()

    def balance(self):
        return Wallet.fetch_for_user(self.user).balance

    def post(self, **extra):
        data = {"image": jpeg(), "target_language": "yo", **extra}
        return self.client.post(URL, data, format="multipart")

    @patch("google.genai.Client")
    def test_translates_and_charges_one_image(self, client):
        client.return_value.models.generate_content.return_value = gemini_reply(GOOD)
        r = self.post()
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual(body["ocr_text"], "Welcome to the market")
        self.assertEqual(body["translated_text"], "Ẹ kú àbọ̀ sí ọjà")
        self.assertEqual(body["original_language"], "en")  # detected from 'auto'
        self.assertEqual((Decimal(body["cost"]), body["currency"]), (Decimal("0.01"), "CREDITS"))
        self.assertEqual(self.balance(), Decimal("4.99"))

        # Gemini got the real MIME type and the language name, not the code
        kwargs = client.return_value.models.generate_content.call_args.kwargs
        part, prompt = kwargs["contents"]
        self.assertEqual(part.inline_data.mime_type, "image/jpeg")
        self.assertIn("Yoruba", prompt)
        self.assertIn("tone marks", prompt)

        record = ImageTranslation.objects.get(id=body["translation_id"])
        self.assertEqual((record.status, record.units_processed, record.channel), ("COMPLETED", Decimal("1"), "UI"))

    @patch("google.genai.Client")
    def test_no_text_is_an_error_and_not_charged(self, client):
        client.return_value.models.generate_content.return_value = gemini_reply(
            {"source_text": "", "source_language": "", "translated_text": ""})
        r = self.post()
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"], "No readable text was found in this image.")
        self.assertEqual(self.balance(), Decimal("5"))
        self.assertEqual(ImageTranslation.objects.get().status, "FAILED")

    @patch("google.genai.Client")
    def test_balance_below_price_is_refused_before_calling_gemini(self, client):
        self.set_balance("0.005")
        r = self.post()
        self.assertEqual(r.status_code, 400)
        self.assertIn("Insufficient wallet balance", r.json()["error"])
        client.return_value.models.generate_content.assert_not_called()

    def test_empty_wallet_is_payment_required(self):
        self.set_balance("0")
        r = self.post()
        self.assertEqual(r.status_code, 403)
        self.assertIn("Payment Required", r.json()["detail"])

    def test_login_required(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.post().status_code, 401)

    def test_rejects_unsupported_type_and_oversized_images(self):
        r = self.client.post(URL, {"image": SimpleUploadedFile("notes.pdf", b"%PDF"), "target_language": "yo"},
                             format="multipart")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Unsupported image type", r.json()["image"][0])
        big = SimpleUploadedFile("big.png", b"\x89PNG" + b"0" * (10 * 1024 * 1024 + 1), content_type="image/png")
        r = self.client.post(URL, {"image": big, "target_language": "yo"}, format="multipart")
        self.assertEqual(r.status_code, 400)
        self.assertIn("too large", r.json()["image"][0])

    def test_users_only_see_their_own_images(self):
        other = User.objects.create_user(email="other-img@example.com", password="x-12345678")
        theirs = ImageTranslation.objects.create(user=other, original_language="en", target_language="yo",
                                                 translated_text="secret")
        mine = ImageTranslation.objects.create(user=self.user, original_language="en", target_language="yo")
        listed = self.client.get(URL).json()
        ids = [row["id"] for row in (listed["results"] if isinstance(listed, dict) else listed)]
        self.assertEqual(ids, [str(mine.id)])
        self.assertEqual(self.client.get(f"{URL}{theirs.id}/").status_code, 404)
        self.assertEqual(self.client.delete(f"{URL}{theirs.id}/").status_code, 404)
        self.assertTrue(ImageTranslation.objects.filter(id=theirs.id).exists())

    def test_rename_with_json(self):
        mine = ImageTranslation.objects.create(user=self.user, original_language="en", target_language="yo")
        r = self.client.patch(f"{URL}{mine.id}/", {"title": "Market sign"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        mine.refresh_from_db()
        self.assertEqual(mine.title, "Market sign")

    @patch("google.genai.Client")
    def test_developer_api_is_billed_at_api_price(self, client):
        client.return_value.models.generate_content.return_value = gemini_reply(GOOD)
        app = DeveloperApp.objects.create(user=self.user, name="shop")
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_X_CLIENT_ID=app.client_id, HTTP_X_CLIENT_SECRET=app.client_secret)
        r = self.post()
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((Decimal(r.json()["cost"]), r.json()["currency"]), (Decimal("0.015"), "USD"))
        self.assertEqual(ImageTranslation.objects.get().channel, "API")


class ImageHelpersTests(APITestCase):
    def test_parse_reply_formats(self):
        self.assertEqual(_parse_image_reply('```json\n{"source_text":"Hi","source_language":"en","translated_text":"Bawo"}\n```'),
                         ("Hi", "en", "Bawo"))
        self.assertEqual(_parse_image_reply("OCR: Hi\nTRANSLATION: Bawo"), ("Hi", "", "Bawo"))
        self.assertEqual(_parse_image_reply("Bawo"), ("", "", "Bawo"))

    def test_mime_type_is_sniffed_from_bytes(self):
        upload = SimpleNamespace(content_type="application/octet-stream")
        self.assertEqual(_image_mime_type(upload, b"\xff\xd8\xff\xe0rest"), "image/jpeg")
        self.assertEqual(_image_mime_type(upload, b"\x89PNG\r\n"), "image/png")
        self.assertEqual(_image_mime_type(upload, b"RIFF\x00\x00\x00\x00WEBPVP8 "), "image/webp")
        self.assertEqual(_image_mime_type(upload, b"\x00\x00\x00\x18ftypheic"), "image/heic")
