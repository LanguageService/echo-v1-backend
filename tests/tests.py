"""
Voice translation: API endpoints, background tasks, models and error handling.

Rewritten against the current code. The old version tested endpoints that no longer exist
(``translation:voice_translate`` & co.) and the unused ``AsyncVoiceTranslationService``
pipeline; the live path is ``TranslationOrchestrator`` behind ``/api/v1/translations/speech/``.
Gemini is always mocked here.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from translation.choices import TranslationMode, TranslationStatus
from translation.models import LanguageSupport, SpeechTranslation, TextTranslation, UserSettings
from translation.tasks import async_voice_translation_task, batch_translation_task

User = get_user_model()
SPEECH = "/api/v1/translations/speech"


def active_user(email):
    """New accounts are inactive until the email is verified; tests use verified users."""
    user = User.objects.create_user(email=email, password="testpass123")
    user.is_active = True
    user.save()
    return user


def wav(name="clip.wav"):
    return SimpleUploadedFile(name, b"RIFF0000WAVEfmt fake audio", content_type="audio/wav")


class VoiceTranslationAPITestCase(APITestCase):
    """Short speech translation, background speech jobs and status polling."""

    def setUp(self):
        self.user = active_user("voice@example.com")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(self.user).access_token}")
        from wallet.models import Wallet
        wallet = Wallet.fetch_for_user(self.user)
        wallet.balance = 10
        wallet.save()

    @patch("translation.views.structured.TranslationOrchestrator")
    def test_short_speech_translation(self, orch):
        orch.return_value.translate_speech.return_value = {
            "success": True, "translation_id": "t1", "original_text": "Hello world",
            "translated_text": "Bawo ni aye", "original_audio_url": "u1", "translated_audio_url": "u2"}
        r = self.client.post(f"{SPEECH}/base/", {"audio_file": wav(), "source_language": "en",
                                                 "target_language": "yo"}, format="multipart")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.content)
        self.assertEqual(r.json()["translated_text"], "Bawo ni aye")
        kwargs = orch.return_value.translate_speech.call_args.kwargs
        self.assertEqual((kwargs["source_lang"], kwargs["target_lang"]), ("en", "yo"))
        self.assertEqual(kwargs["user"], self.user)

    def test_missing_audio_is_rejected(self):
        r = self.client.post(f"{SPEECH}/base/", {"target_language": "yo"}, format="multipart")
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_background_speech_job_and_status_polling(self):
        with patch("translation.views.structured.async_voice_translation_task.delay") as delay, \
             patch("translation.cloud_storage.cloud_storage.is_available", return_value=False), \
             self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(f"{SPEECH}/document/", {"audio_file": wav(), "target_language": "sw"},
                                 format="multipart")
            self.assertEqual(r.status_code, status.HTTP_200_OK, r.content)
        tid = r.json()["translation_id"]
        delay.assert_called_once_with(tid)
        record = SpeechTranslation.objects.get(id=tid)
        self.assertEqual((record.mode, record.status), (TranslationMode.LARGE, TranslationStatus.PENDING))
        poll = self.client.get(f"{SPEECH}/{tid}/")
        self.assertEqual(poll.status_code, status.HTTP_200_OK)
        self.assertEqual(poll.json()["status"], TranslationStatus.PENDING)

    def test_users_only_see_their_own_jobs(self):
        other = User.objects.create_user(email="other@example.com", password="testpass123")
        theirs = SpeechTranslation.objects.create(user=other, original_language="en", target_language="yo")
        self.assertEqual(self.client.get(f"{SPEECH}/{theirs.id}/").status_code, status.HTTP_404_NOT_FOUND)

    def test_history_lists_speech_translations(self):
        SpeechTranslation.objects.create(user=self.user, original_text="Hi", translated_text="Bawo",
                                         original_language="en", target_language="yo",
                                         status=TranslationStatus.COMPLETED)
        r = self.client.get("/api/v1/translations/history/")
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.content)
        self.assertIn("Bawo", r.content.decode())

    def test_expired_token_gets_401(self):
        self.client.credentials(HTTP_AUTHORIZATION="Bearer expired.or.invalid")
        r = self.client.get(f"{SPEECH}/")
        self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)


class CeleryTaskTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="tasks@example.com", password="testpass123")
        self.record = SpeechTranslation.objects.create(
            user=self.user, original_language="en", target_language="sw", mode=TranslationMode.LARGE,
            original_audio_url="https://files.example/in.wav", status=TranslationStatus.PENDING)

    @patch("translation.orchestrator.TranslationOrchestrator.translate_speech")
    def test_voice_task_runs_orchestrator_with_record_fields(self, translate):
        translate.return_value = {"success": True, "translation_id": str(self.record.id)}
        with patch("users.services.EmailService.send_translation_ready_email"):
            result = async_voice_translation_task.apply(args=[str(self.record.id)]).get()
        self.assertTrue(result["success"])
        kwargs = translate.call_args.kwargs
        self.assertEqual(kwargs["translation_id"], str(self.record.id))
        self.assertEqual(kwargs["original_file_url"], "https://files.example/in.wav")
        self.assertEqual(kwargs["target_lang"], "sw")

    @patch("translation.orchestrator.TranslationOrchestrator.translate_speech", side_effect=RuntimeError("boom"))
    def test_voice_task_marks_record_failed(self, _):
        async_voice_translation_task.apply(args=[str(self.record.id)], throw=False)
        self.record.refresh_from_db()
        self.assertEqual(self.record.status, TranslationStatus.FAILED)
        self.assertIn("boom", self.record.error_message)

    def test_batch_task_dispatches_each_request(self):
        requests = [{"translation_id": str(self.record.id), "request_id": "req1"},
                    {"translation_id": str(self.record.id), "request_id": "req2"}]
        with patch("translation.tasks.async_voice_translation_task.delay") as delay:
            delay.return_value.id = "task-id"
            result = batch_translation_task.apply(args=[requests]).get()
        self.assertEqual((result["total_requests"], result["successful_dispatches"], result["errors"]), (2, 2, 0))
        self.assertEqual([r["request_id"] for r in result["results"]], ["req1", "req2"])


class ModelTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="models@example.com", password="testpass123")

    def test_speech_translation_defaults(self):
        t = SpeechTranslation.objects.create(user=self.user, original_text="Hello", translated_text="Bawo",
                                             original_language="en", target_language="yo")
        self.assertEqual(str(t), f"Speech: en -> yo ({t.mode})")
        self.assertEqual(t.channel, "UI")
        self.assertIsNotNone(t.id)

    def test_text_translation_billing_defaults(self):
        t = TextTranslation.objects.create(user=self.user, original_language="en", target_language="ha")
        self.assertEqual((t.billing_cost_deducted, t.billing_currency_used), (0, "CREDITS"))

    def test_user_settings(self):
        settings, _ = UserSettings.objects.get_or_create(user=self.user)
        settings.source_language, settings.target_language, settings.voice, settings.autoplay = "en", "sw", "Aoede", True
        settings.save()
        settings.refresh_from_db()
        self.assertEqual((settings.target_language, settings.voice, settings.autoplay), ("sw", "Aoede", True))
        self.assertEqual(str(settings), "Settings for models@example.com")

    def test_language_support(self):
        lang = LanguageSupport.objects.create(code="sw", name="Swahili", native_name="Kiswahili",
                                              speech_to_text_supported=True, text_to_speech_supported=True,
                                              text_to_text_supported=True, is_african_language=True)
        self.assertEqual(str(lang), "Swahili (sw)")
        self.assertTrue(lang.is_african_language)


class ErrorHandlingTestCase(APITestCase):
    def setUp(self):
        self.user = active_user("errors@example.com")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(self.user).access_token}")
        from wallet.models import Wallet
        wallet = Wallet.fetch_for_user(self.user)
        wallet.balance = 10
        wallet.save()

    @patch("translation.views.structured.TranslationOrchestrator")
    def test_pipeline_failure_returns_400_with_message(self, orch):
        orch.return_value.translate_speech.return_value = {"success": False, "error": "ASR failed: no speech"}
        r = self.client.post(f"{SPEECH}/base/", {"audio_file": wav(), "target_language": "yo"}, format="multipart")
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r.json()["error"], "ASR failed: no speech")

    def test_empty_wallet_is_payment_required(self):
        from wallet.models import Wallet
        Wallet.objects.filter(user=self.user).update(balance=0)
        r = self.client.post(f"{SPEECH}/base/", {"audio_file": wav(), "target_language": "yo"}, format="multipart")
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("Payment Required", r.json()["detail"])

    def test_unsupported_document_type(self):
        r = self.client.post("/api/v1/translations/text/document/",
                             {"file": SimpleUploadedFile("old.doc", b"x"), "target_language": "yo"},
                             format="multipart")
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
