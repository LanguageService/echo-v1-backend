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
        data = {"image": jpeg(), "target_language": "yo", "mode": "SHORT", "generate_image": "false", **extra}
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
        r = self.post(mode="")  # API keys default to waiting for the result
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((Decimal(r.json()["cost"]), r.json()["currency"]), (Decimal("0.015"), "USD"))
        self.assertEqual(ImageTranslation.objects.get().channel, "API")


def run_task_now(*args):
    from translation.tasks import async_image_translation_task
    return async_image_translation_task(*args)


@patch("translation.views.structured.async_image_translation_task.delay", side_effect=run_task_now)
class BackgroundImageTranslationTests(APITestCase):
    """The Echo app sends images to the background worker and polls the record."""

    def setUp(self):
        self.user = User.objects.create_user(email="bg-img@example.com", password="x-12345678")
        self.user.is_active = True
        self.user.save()
        self.client.force_authenticate(self.user)
        wallet = Wallet.fetch_for_user(self.user)
        wallet.balance = Decimal("5")
        wallet.save()

    def start(self, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            data = {"image": jpeg(), "target_language": "yo", "generate_image": "false", **extra}
            return self.client.post(URL, data, format="multipart")

    @patch("google.genai.Client")
    def test_app_default_runs_in_background_and_record_completes(self, client, delay):
        client.return_value.models.generate_content.return_value = gemini_reply(GOOD)
        r = self.start()
        self.assertEqual(r.status_code, 202, r.content)
        body = r.json()
        self.assertEqual(body["status"], "PENDING")
        self.assertEqual(body["translation"]["mode"], "LARGE")
        delay.assert_called_once()
        tid, path = delay.call_args.args
        import os
        self.assertFalse(os.path.exists(path))  # temp upload cleaned up

        rec = self.client.get(f"{URL}{tid}/").json()
        self.assertEqual((rec["status"], rec["ocr_text"], rec["translated_text"]),
                         ("COMPLETED", "Welcome to the market", "Ẹ kú àbọ̀ sí ọjà"))
        self.assertEqual(Decimal(rec["billing_cost_deducted"]), Decimal("0.01"))
        self.assertEqual(Wallet.fetch_for_user(self.user).balance, Decimal("4.99"))
        part, _ = client.return_value.models.generate_content.call_args.kwargs["contents"]
        self.assertEqual(part.inline_data.mime_type, "image/jpeg")

    @patch("translation.orchestrator.time.sleep")
    @patch("google.genai.Client")
    def test_transient_gemini_errors_are_retried(self, client, _sleep, delay):
        from google.genai import errors
        busy = errors.ServerError(503, {"error": {"message": "The model is overloaded."}})
        client.return_value.models.generate_content.side_effect = [busy, gemini_reply(GOOD)]
        tid = self.start().json()["translation_id"]
        self.assertEqual(ImageTranslation.objects.get(id=tid).status, "COMPLETED")
        self.assertEqual(client.return_value.models.generate_content.call_count, 2)

    @patch("translation.orchestrator.time.sleep")
    @patch("google.genai.Client")
    def test_failure_is_saved_on_the_record_and_not_charged(self, client, _sleep, delay):
        client.return_value.models.generate_content.side_effect = RuntimeError("connection reset")
        tid = self.start().json()["translation_id"]
        rec = ImageTranslation.objects.get(id=tid)
        self.assertEqual((rec.status, rec.error_message), ("FAILED", "Image translation failed. Please try again."))
        self.assertIn("connection reset", rec.metadata["error_detail"])
        self.assertEqual(client.return_value.models.generate_content.call_count, 3)
        self.assertEqual(Wallet.fetch_for_user(self.user).balance, Decimal("5"))

    @patch("google.genai.Client")
    def test_low_balance_is_refused_before_queueing(self, client, delay):
        wallet = Wallet.fetch_for_user(self.user)
        wallet.balance = Decimal("0.005")
        wallet.save()
        r = self.start()
        self.assertEqual(r.status_code, 400)
        self.assertIn("Insufficient wallet balance", r.json()["error"])
        delay.assert_not_called()

    @patch("api_keys.webhooks.deliver_webhook.delay")
    @patch("google.genai.Client")
    def test_api_large_mode_sends_an_image_webhook(self, client, deliver, delay):
        client.return_value.models.generate_content.return_value = gemini_reply(GOOD)
        app = DeveloperApp.objects.create(user=self.user, name="shop")
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_X_CLIENT_ID=app.client_id, HTTP_X_CLIENT_SECRET=app.client_secret)
        with patch("api_keys.webhooks.validate_webhook_url", side_effect=lambda u: u):
            r = self.start(mode="LARGE", webhook_url="https://hooks.example.com/echo")
        self.assertEqual(r.status_code, 202, r.content)
        deliver.assert_called_once()
        payload = json.loads(deliver.call_args.args[1])
        self.assertEqual(payload["event_type"], "image.translation.completed")
        self.assertEqual(payload["data"]["source_text"], "Welcome to the market")
        self.assertEqual(payload["data"]["translated_text"], "Ẹ kú àbọ̀ sí ọjà")


def rendered_image(data=b"\x89PNG-translated"):
    part = SimpleNamespace(inline_data=SimpleNamespace(data=data, mime_type="image/png"), thought=False)
    return SimpleNamespace(text=None, usage_metadata=None,
                           candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])


@patch("translation.orchestrator.cloud_storage.private_download_url", side_effect=lambda url: url + "?signed")
@patch("translation.orchestrator.cloud_storage.upload_image_output_file", return_value="https://bucket/out.png")
@patch("translation.views.structured.async_image_translation_task.delay", side_effect=run_task_now)
class TranslatedImageTests(APITestCase):
    """The picture is redrawn with the translation and billed as its own mode (IMGT)."""

    def setUp(self):
        self.user = User.objects.create_user(email="render@example.com", password="x-12345678")
        self.user.is_active = True
        self.user.save()
        self.client.force_authenticate(self.user)
        self.set_balance("5")

    def set_balance(self, amount):
        wallet = Wallet.fetch_for_user(self.user)
        wallet.balance = Decimal(amount)
        wallet.save()

    def start(self, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(URL, {"image": jpeg(), "target_language": "yo", **extra}, format="multipart")

    @patch("google.genai.Client")
    def test_app_redraws_the_image_and_charges_both_modes(self, client, delay, upload, sign):
        gen = client.return_value.models.generate_content
        gen.side_effect = [gemini_reply(GOOD), rendered_image()]
        tid = self.start().json()["translation_id"]
        rec = self.client.get(f"{URL}{tid}/").json()
        self.assertEqual(rec["status"], "COMPLETED")
        self.assertEqual(rec["translated_image_status"], "done")
        self.assertEqual(rec["translated_image_url"], "https://bucket/out.png?signed")
        self.assertEqual(upload.call_args.args[0], b"\x89PNG-translated")
        # 0.01 for reading + translating, 0.30 for the redrawn picture
        self.assertEqual(Decimal(rec["billing_cost_deducted"]), Decimal("0.31"))
        self.assertEqual(Wallet.fetch_for_user(self.user).balance, Decimal("4.69"))

        render_call = gen.call_args_list[1].kwargs
        self.assertEqual(render_call["model"], "gemini-3-pro-image")
        self.assertIn("Ẹ kú àbọ̀ sí ọjà", render_call["contents"][1])
        self.assertIn("Welcome to the market", render_call["contents"][1])
        from billing.models import UsageRecord
        self.assertEqual(set(UsageRecord.objects.filter(reference=tid).values_list("translation_type", flat=True)),
                         {"IMG", "IMGT"})

    @patch("translation.orchestrator.time.sleep")
    @patch("google.genai.Client")
    def test_failed_drawing_keeps_the_text_and_is_not_charged(self, client, _sleep, delay, upload, sign):
        client.return_value.models.generate_content.side_effect = [
            gemini_reply(GOOD), RuntimeError("overloaded"), gemini_reply(GOOD), rendered_image(b"")]
        tid = self.start().json()["translation_id"]
        rec = self.client.get(f"{URL}{tid}/").json()
        self.assertEqual((rec["status"], rec["translated_text"]), ("COMPLETED", "Ẹ kú àbọ̀ sí ọjà"))
        self.assertEqual(rec["translated_image_status"], "failed")
        self.assertIn("could not be created", rec["translated_image_error"])
        self.assertIsNone(rec["translated_image_url"])
        self.assertEqual(Wallet.fetch_for_user(self.user).balance, Decimal("4.99"))  # text only
        upload.assert_not_called()

    @patch("google.genai.Client")
    def test_not_enough_for_the_picture_still_returns_the_text(self, client, delay, upload, sign):
        self.set_balance("0.2")
        client.return_value.models.generate_content.return_value = gemini_reply(GOOD)
        tid = self.start().json()["translation_id"]
        rec = self.client.get(f"{URL}{tid}/").json()
        self.assertEqual((rec["status"], rec["translated_image_status"]), ("COMPLETED", "skipped"))
        self.assertIn("Not enough balance", rec["translated_image_error"])
        self.assertEqual(client.return_value.models.generate_content.call_count, 1)
        self.assertEqual(Wallet.fetch_for_user(self.user).balance, Decimal("0.19"))

    @patch("google.genai.Client")
    def test_api_keys_do_not_redraw_unless_asked(self, client, delay, upload, sign):
        client.return_value.models.generate_content.return_value = gemini_reply(GOOD)
        app = DeveloperApp.objects.create(user=self.user, name="shop")
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_X_CLIENT_ID=app.client_id, HTTP_X_CLIENT_SECRET=app.client_secret)
        r = self.client.post(URL, {"image": jpeg(), "target_language": "yo"}, format="multipart")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIsNone(r.json()["translated_image"])
        self.assertEqual(client.return_value.models.generate_content.call_count, 1)

        client.return_value.models.generate_content.side_effect = [gemini_reply(GOOD), rendered_image()]
        r = self.client.post(URL, {"image": jpeg(), "target_language": "yo", "generate_image": "true"},
                             format="multipart")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["translated_image_url"], "https://bucket/out.png?signed")
        self.assertEqual(Decimal(r.json()["cost"]), Decimal("0.315"))  # API: $0.015 + $0.30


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
