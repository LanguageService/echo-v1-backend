"""
WebSocket tests. Run locally with:  ENV_MODE=local python manage.py test realtime
(ENV_MODE=local keeps the test database on SQLite instead of the configured Postgres.)
"""
import asyncio
import json
from decimal import Decimal
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from rest_framework_simplejwt.tokens import AccessToken

from billing.models import PricingConfig
from core.asgi import application
from realtime.live_translate import BaseEngine, SilenceGate, TurnEngine, pcm16_to_wav
from translation.models import SpeechTranslation
from wallet.models import Wallet

User = get_user_model()
ONE_SECOND = b"\x01\x00" * 16000  # 1 s of 16 kHz PCM16
ORIGIN = (b"origin", b"http://localhost:3000")


class FakeEngine(BaseEngine):
    name = "live"
    started = False

    async def start(self):
        FakeEngine.started = True

    async def send_audio(self, chunk):
        pass

    async def end_turn(self):
        self.input_transcript.append("Good morning")
        self.output_transcript.append("Ẹ káàárọ̀")
        await self.emit({"type": "input_transcript", "text": "Good morning"})
        await self.emit({"type": "output_transcript", "text": "Ẹ káàárọ̀"})
        await self.emit(b"\x00\x01" * 2400)
        await self.emit({"type": "turn_complete"})


def fake_build(kind, emit, source, target, voice=None):
    return FakeEngine(emit, source, target, voice)


@override_settings(
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    CORS_ALLOWED_ORIGINS=["http://localhost:3000"],
    LIVE_TRANSLATE_SECONDS_PER_UNIT=60,
    LIVE_TRANSLATE_MAX_SECONDS=1800,
)
class LiveTranslateConsumerTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="live@example.com", password="x", active=True)
        self.user.is_active = True
        self.user.user_type = "customer"
        self.user.save()
        self.token = str(AccessToken.for_user(self.user))
        PricingConfig.objects.update_or_create(
            channel="UI", translation_type="STS",
            defaults={"unit_name": "minute", "cost_per_unit": Decimal("1")},
        )
        self.set_balance("5")

    def set_balance(self, amount):
        w = Wallet.fetch_for_user(self.user)
        w.balance = Decimal(amount)
        w.save()

    def balance(self):
        return Wallet.fetch_for_user(self.user).balance

    def comm(self, query="source=en&target=yo", token=True, origin=ORIGIN):
        q = query + (f"&token={self.token}" if token else "")
        headers = [origin] if origin else []
        return WebsocketCommunicator(application, f"/ws/live-translate/?{q}", headers=headers)

    async def recv_until(self, c, wanted, limit=20):
        seen = []
        for _ in range(limit):
            out = await c.receive_output(timeout=3)
            if out["type"] == "websocket.close":
                seen.append(("close", out.get("code")))
                break
            if out.get("bytes") is not None:
                seen.append(("bytes", len(out["bytes"])))
                continue
            msg = json.loads(out["text"])
            seen.append((msg["type"], msg))
            if msg["type"] == wanted:
                break
        return seen

    def test_rejects_anonymous(self):
        async def run():
            c = self.comm(token=False)
            connected, _ = await c.connect()
            self.assertTrue(connected)  # accepted so the client can read the reason
            seen = await self.recv_until(c, "close")
            self.assertEqual(seen[0][1]["code"], "unauthenticated")
            self.assertEqual(seen[-1], ("close", 4401))
        asyncio.run(run())

    def test_rejects_foreign_origin(self):
        async def run():
            c = self.comm(origin=(b"origin", b"https://evil.example"))
            connected, code = await c.connect()
            self.assertFalse(connected)
            self.assertEqual(code, 4403)
        asyncio.run(run())

    @patch("realtime.consumers.build_engine", side_effect=fake_build)
    def test_requires_target(self, _):
        async def run():
            c = self.comm(query="source=en")
            connected, _ = await c.connect()
            self.assertTrue(connected)
            seen = await self.recv_until(c, "close")
            self.assertEqual(seen[0][1]["code"], "bad_request")
            self.assertEqual(seen[-1], ("close", 4400))
        asyncio.run(run())

    @patch("realtime.consumers.build_engine", side_effect=fake_build)
    def test_no_funds(self, _):
        self.set_balance("0")

        async def run():
            c = self.comm()
            await c.connect()
            seen = await self.recv_until(c, "close")
            self.assertEqual(seen[0][1]["code"], "insufficient_funds")
            self.assertEqual(seen[-1], ("close", 4402))
        asyncio.run(run())

    @patch("realtime.consumers.build_engine", side_effect=fake_build)
    def test_full_session_bills_and_saves_history(self, _):
        async def run():
            c = self.comm()
            connected, _ = await c.connect()
            self.assertTrue(connected)
            ready = await self.recv_until(c, "ready")
            self.assertEqual(ready[-1][1]["target"], "yo")

            await c.send_to(bytes_data=ONE_SECOND)
            billing = await self.recv_until(c, "billing")
            self.assertEqual(billing[-1][1]["units_charged"], 1)

            await c.send_json_to({"type": "end_turn"})
            turn = await self.recv_until(c, "turn_complete")
            kinds = [k for k, _ in turn]
            self.assertIn("input_transcript", kinds)
            self.assertIn("output_transcript", kinds)
            self.assertIn("bytes", kinds)

            await c.send_json_to({"type": "stop"})
            summary = await self.recv_until(c, "summary")
            s = summary[-1][1]
            self.assertEqual(s["original_text"], "Good morning")
            self.assertEqual(s["translated_text"], "Ẹ káàárọ̀")
            self.assertIsNotNone(s["translation_id"])
            await c.disconnect()
            return s["translation_id"]

        tid = asyncio.run(run())
        self.assertEqual(self.balance(), Decimal("4"))
        rec = SpeechTranslation.objects.get(id=tid)
        self.assertEqual((rec.original_language, rec.target_language), ("en", "yo"))
        self.assertEqual(rec.units_processed, Decimal("1"))

    @patch("realtime.consumers.build_engine", side_effect=fake_build)
    def test_stops_when_balance_runs_out(self, _):
        self.set_balance("1")

        async def run():
            c = self.comm()
            await c.connect()
            await self.recv_until(c, "ready")
            await c.send_to(bytes_data=ONE_SECOND * 60)  # first minute: charged
            await self.recv_until(c, "billing")
            await c.send_to(bytes_data=ONE_SECOND)  # second minute starts: no funds
            seen = await self.recv_until(c, "close", limit=10)
            codes = [m.get("code") for k, m in seen if isinstance(m, dict)]
            self.assertIn("insufficient_funds", codes)
            self.assertEqual(seen[-1], ("close", 4402))
        asyncio.run(run())
        self.assertEqual(self.balance(), Decimal("0"))

    def test_unauthenticated_legacy_sockets_rejected(self):
        async def run():
            for path in ("/ws/voice/", "/ws/ocr/", "/ws/processing/"):
                c = WebsocketCommunicator(application, path, headers=[ORIGIN])
                await c.connect()
                seen = await self.recv_until(c, "close")
                self.assertEqual(seen[0][1]["code"], "unauthenticated", path)
                self.assertEqual(seen[-1], ("close", 4401), path)
        asyncio.run(run())

    def test_voice_socket_returns_orchestrator_fields(self):
        result = {"success": True, "translation_id": "t1", "original_text": "hello",
                  "translated_text": "bawo", "translated_audio_url": "https://x/a.wav"}

        async def run():
            with patch("translation.orchestrator.TranslationOrchestrator.translate_speech", return_value=result):
                c = WebsocketCommunicator(application, f"/ws/voice/?token={self.token}", headers=[ORIGIN])
                self.assertTrue((await c.connect())[0])
                await c.send_json_to({"type": "voice_process", "audio": "AAAA", "target_language": "yo"})
                seen = await self.recv_until(c, "complete")
                r = seen[-1][1]["result"]
                self.assertEqual((r["original_text"], r["translated_text"], r["audio_url"]),
                                 ("hello", "bawo", "https://x/a.wav"))
                await c.disconnect()
        asyncio.run(run())


class TurnEngineTests(TransactionTestCase):
    def test_turn_runs_pipeline_and_streams_audio(self):
        events = []

        async def emit(item):
            events.append(item)

        class ASR:
            def transcribe(self, f, lang):
                return {"success": True, "text": "Good morning"}

        class TR:
            def translate(self, text, s, t):
                return {"success": True, "translated_text": "Ẹ káàárọ̀"}

        class TTS:
            def synthesize(self, text, lang, **kw):
                return {"success": True, "audio_data": pcm16_to_wav(b"\x00\x01" * 24000, 24000)}

        with patch("translation.providers.factory.ProviderFactory.get_asr_provider", return_value=ASR()), \
             patch("translation.providers.factory.ProviderFactory.get_translation_provider", return_value=TR()), \
             patch("translation.providers.factory.ProviderFactory.get_tts_provider", return_value=TTS()):
            async def run():
                e = TurnEngine(emit, "en", "yo")
                await e.send_audio(ONE_SECOND)
                await e.end_turn()
            asyncio.run(run())

        texts = [x for x in events if isinstance(x, dict)]
        audio = b"".join(x for x in events if isinstance(x, bytes))
        self.assertEqual(texts[0], {"type": "input_transcript", "text": "Good morning"})
        self.assertEqual(texts[1], {"type": "output_transcript", "text": "Ẹ káàárọ̀"})
        self.assertEqual(texts[-1], {"type": "turn_complete"})
        self.assertEqual(len(audio), 48000)  # 1 s of 24 kHz PCM16, header stripped


import os
import unittest
import wave


@unittest.skipUnless(os.environ.get("RUN_LIVE_GEMINI") == "1" and os.environ.get("LIVE_TEST_WAV"),
                     "set RUN_LIVE_GEMINI=1 and LIVE_TEST_WAV=/path/to/speech.wav to call the real Gemini live model")
@override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
                   CORS_ALLOWED_ORIGINS=["http://localhost:3000"])
class LiveGeminiIntegrationTest(TransactionTestCase):
    """End-to-end through the real consumer and gemini-4-live-translate (uses API quota)."""

    def test_streams_translation(self):
        user = User.objects.create_user(email="int@example.com", password="x", active=True)
        user.is_active = True
        user.save()
        w = Wallet.fetch_for_user(user)
        w.balance = Decimal("10")
        w.save()
        token = str(AccessToken.for_user(user))

        with wave.open(os.environ["LIVE_TEST_WAV"]) as f:
            rate, raw = f.getframerate(), f.readframes(f.getnframes())
        import numpy as np
        a = np.frombuffer(raw, dtype=np.int16)
        x = np.linspace(0, len(a) - 1, int(len(a) * 16000 / rate))
        pcm = np.interp(x, np.arange(len(a)), a).astype(np.int16).tobytes()
        target = os.environ.get("LIVE_TEST_TARGET", "sw")

        async def run():
            c = WebsocketCommunicator(application, f"/ws/live-translate/?source=en&target={target}&token={token}",
                                      headers=[ORIGIN])
            self.assertTrue((await c.connect(timeout=20))[0])
            msg = json.loads((await c.receive_output(timeout=20))["text"])
            self.assertEqual(msg["type"], "ready", msg)
            for i in range(0, len(pcm), 3200):
                await c.send_to(bytes_data=pcm[i:i + 3200])
                await asyncio.sleep(0.1)
            for _ in range(20):  # ~2 s of trailing silence
                await c.send_to(bytes_data=b"\x00" * 3200)
                await asyncio.sleep(0.1)
            audio, transcripts = 0, []
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 15
            while loop.time() < deadline:
                try:  # read the queue directly: receive_output() cancels the app on timeout
                    out = await asyncio.wait_for(c.output_queue.get(), deadline - loop.time())
                except asyncio.TimeoutError:
                    break
                if out.get("bytes"):
                    audio += len(out["bytes"])
                elif out.get("text"):
                    m = json.loads(out["text"])
                    if m["type"] == "output_transcript":
                        transcripts.append(m["text"])
                    self.assertNotEqual(m["type"], "error", m)
            print(f"\n[live] streamed: audio_out={audio / 48000:.1f}s translated={''.join(transcripts)!r}")
            await c.send_json_to({"type": "stop"})
            summary = None
            for _ in range(50):
                out = await c.receive_output(timeout=10)
                if out.get("text") and json.loads(out["text"])["type"] == "summary":
                    summary = json.loads(out["text"])
                    break
            print(f"\n[live] audio_out={audio / 48000:.1f}s  translated={''.join(transcripts)!r}  summary_id={summary and summary['translation_id']}")
            self.assertGreater(audio, 48000)  # > 1 s of translated speech
            self.assertTrue(transcripts)
            self.assertIsNotNone(summary and summary["translation_id"])
        asyncio.run(run())


class SilenceGateTests(SimpleTestCase):
    """The live model streams silence continuously; the gate trims it and marks turn ends."""

    CHUNK = 12000  # 250 ms at 24 kHz, the size gemini-4-live-translate sends

    def voiced(self):
        return (b"\x10\x27" * (self.CHUNK // 2))  # constant 10000

    def silent(self):
        return b"\x00" * self.CHUNK

    def test_leading_silence_is_dropped(self):
        gate = SilenceGate()
        self.assertEqual(gate.feed(self.silent()), (b"", False))

    def test_voiced_audio_passes_through(self):
        gate = SilenceGate()
        self.assertEqual(gate.feed(self.voiced()), (self.voiced(), False))

    def test_pause_is_trimmed_and_turn_ends_once(self):
        gate = SilenceGate()  # keeps 400 ms of each pause, turn ends after 800 ms
        gate.feed(self.voiced())
        kept, ended = [], []
        for _ in range(8):  # 2 s of silence
            audio, end = gate.feed(self.silent())
            kept.append(len(audio))
            ended.append(end)
        self.assertEqual(sum(kept), 24000 * 2 * 400 // 1000)
        self.assertEqual(ended, [False, False, False, True, False, False, False, False])

    def test_short_pause_inside_speech_is_kept(self):
        gate = SilenceGate()
        gate.feed(self.voiced())
        self.assertEqual(gate.feed(self.silent()), (self.silent(), False))
        self.assertEqual(gate.feed(self.voiced()), (self.voiced(), False))
