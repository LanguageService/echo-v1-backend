"""The examples in the public developer docs (/developer/docs) must keep working.

Each request below is copied from the docs: same path, same field names, same headers.
Translation work is mocked; this checks routing, parsing, auth and response shape only.
"""
import io
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from api_keys.models import DeveloperApp
from wallet.models import Wallet

User = get_user_model()
API = "/api/v1/translations"


def ok(**fields):
    return {"success": True, "translation_id": "00000000-0000-0000-0000-000000000001", **fields}


def upload(name, data=b"RIFF0000WAVEfmt "):
    f = io.BytesIO(data)
    f.name = name
    return f


class DeveloperDocsContractTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(email="docs@example.com", password="pw-12345")
        user.user_type = "customer"
        user.save()
        wallet = Wallet.fetch_for_user(user)
        wallet.balance = Decimal("50")
        wallet.save()
        app = DeveloperApp.objects.create(user=user, name="docs")
        self.c = APIClient()
        self.c.credentials(HTTP_X_CLIENT_ID=app.client_id, HTTP_X_CLIENT_SECRET=app.client_secret)

    @patch("translation.views.structured.TranslationOrchestrator")
    def test_text(self, orch):
        orch.return_value.translate_text.return_value = ok(original_text="Hello", translated_text="Bawo", error=None)
        r = self.c.post(f"{API}/text/base/", {"text": "Hello, how are you?", "source_language": "en",
                                              "target_language": "yo"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(set(r.json()), {"success", "translation_id", "original_text", "translated_text", "error"})

    @patch("translation.views.structured.TranslationOrchestrator")
    def test_speech_to_speech(self, orch):
        orch.return_value.translate_speech.return_value = ok(
            original_text="a", translated_text="b", original_audio_url="u1", translated_audio_url="u2")
        r = self.c.post(f"{API}/speech/base/", {"audio_file": upload("clip.wav"), "source_language": "en",
                                                "target_language": "sw"}, format="multipart")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIn("translated_audio_url", r.json())

    @patch("translation.views.structured.TranslationOrchestrator")
    def test_speech_to_text(self, orch):
        orch.return_value.speech_to_text.return_value = ok(original_text="a", translated_text="b", language="en", confidence=0.9)
        r = self.c.post(f"{API}/speech/stt/", {"audio_file": upload("clip.mp3"), "source_language": "en",
                                               "target_language": "sw"}, format="multipart")
        self.assertEqual(r.status_code, 201, r.content)

    @patch("translation.views.structured.TranslationOrchestrator")
    def test_text_to_speech_json(self, orch):
        orch.return_value.text_to_speech.return_value = ok(translated_audio_url="u", original_text="a", translated_text="b")
        r = self.c.post(f"{API}/speech/tts/", {"text": "The weather is nice today.", "source_language": "en",
                                               "target_language": "sw", "voice": "Aria"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)

    def test_document_and_status_polling(self):
        with patch("translation.views.structured.async_ebook_translation_task.delay"):
            r = self.c.post(f"{API}/text/document/", {"file": upload("book.epub", b"PK"), "source_language": "en",
                                                      "target_language": "ha"}, format="multipart")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual(set(body), {"success", "message", "translation_id", "translation"})
        status = self.c.get(f"{API}/text/{body['translation_id']}/")
        self.assertEqual(status.status_code, 200, status.content)
        self.assertIn(status.json()["status"], {"PENDING", "PROCESSING", "COMPLETED", "FAILED"})

    def test_unsupported_document_type_is_400(self):
        for name in ("old.doc", "old.xls", "photo.png"):
            r = self.c.post(f"{API}/text/document/", {"file": upload(name), "target_language": "ha"}, format="multipart")
            self.assertEqual(r.status_code, 400, name)
            self.assertIn("file", r.json())

    def test_bad_key_message(self):
        c = APIClient()
        c.credentials(HTTP_X_CLIENT_ID="echo_nope", HTTP_X_CLIENT_SECRET="sk_echo_nope")
        r = c.post(f"{API}/text/base/", {"text": "hi", "target_language": "yo"}, format="json")
        self.assertEqual((r.status_code, r.json()), (401, {"detail": "Invalid Client Credentials"}))

    def test_unauthenticated_and_expired_tokens_get_401(self):
        from django.urls import reverse
        me = reverse("users-me")
        anon = APIClient()
        self.assertEqual(anon.get(me).status_code, 401)
        anon.credentials(HTTP_AUTHORIZATION="Bearer not-a-real-token")
        r = anon.get(me)
        self.assertEqual(r.status_code, 401)
        self.assertIn("Bearer", r.headers.get("WWW-Authenticate", ""))

    def test_languages_endpoint_from_docs(self):
        self.assertEqual(self.c.get(f"{API}/base/languages/").status_code, 200)

    def test_swagger_and_schema_offer_developer_keys(self):
        self.assertEqual(self.client.get("/api/v1/doc/").status_code, 200)
        schema = self.client.get("/api/schema/", HTTP_ACCEPT="application/json").json()
        schemes = schema["components"]["securitySchemes"]
        self.assertEqual(schemes["clientId"]["name"], "X-Client-Id")
        self.assertEqual(schemes["clientSecret"]["name"], "X-Client-Secret")
        image = schema["paths"][f"{API}/image/"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
        ref = image["$ref"].rsplit("/", 1)[-1]
        self.assertIn("image", schema["components"]["schemas"][ref]["properties"])
