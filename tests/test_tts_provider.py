from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from translation.providers.gemini import tts as tts_module
from translation.providers.gemini.tts import GeminiTTSProvider


def _response(pcm=b"", finish="STOP"):
    parts = [SimpleNamespace(inline_data=SimpleNamespace(data=pcm), text=None)] if pcm else []
    cand = SimpleNamespace(finish_reason=finish, content=SimpleNamespace(parts=parts))
    return SimpleNamespace(candidates=[cand], usage_metadata=None)


class GeminiTTSProviderTests(SimpleTestCase):
    def setUp(self):
        self.provider = GeminiTTSProvider(model="primary-tts", fallback_model="fallback-tts")

    @patch.object(tts_module.client.models, "generate_content")
    def test_primary_gets_bare_text(self, gen):
        gen.return_value = _response(b"\x01\x00" * 100)
        result = self.provider.synthesize("Ẹ káàárọ̀", "yo")
        self.assertTrue(result["success"])
        self.assertTrue(result["audio_data"].startswith(b"RIFF"))
        self.assertEqual(gen.call_count, 1)
        self.assertEqual(gen.call_args.kwargs["model"], "models/primary-tts")
        self.assertEqual(gen.call_args.kwargs["contents"], "Ẹ káàárọ̀")  # no instruction to be read aloud

    @patch.object(tts_module.client.models, "generate_content")
    def test_falls_back_with_language_named_when_primary_returns_no_audio(self, gen):
        gen.side_effect = [_response(finish="OTHER"), _response(b"\x01\x00" * 100)]
        result = self.provider.synthesize("Ẹ káàárọ̀", "yo")
        self.assertTrue(result["success"])
        self.assertEqual(result["model"], "models/fallback-tts")
        self.assertEqual(gen.call_args.kwargs["contents"], "Read this aloud in Yoruba: Ẹ káàárọ̀")

    @patch.object(tts_module.client.models, "generate_content")
    def test_reports_failure_when_no_model_returns_audio(self, gen):
        gen.side_effect = [_response(finish="OTHER"), RuntimeError("boom")]
        result = self.provider.synthesize("hello", "en")
        self.assertFalse(result["success"])
        self.assertIsNone(result["audio_data"])
