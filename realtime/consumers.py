import asyncio
import base64
import io
import json
import logging
import time
import uuid
from decimal import Decimal

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings

from .live_translate import BYTES_PER_SECOND_IN, build_engine, choose_engine

logger = logging.getLogger(__name__)

# WebSocket close codes (4000-4999 are application-defined)
CLOSE_UNAUTHENTICATED = 4401
CLOSE_NO_FUNDS = 4402
CLOSE_BAD_REQUEST = 4400
CLOSE_UPSTREAM = 4502


def _is_authenticated(user) -> bool:
    return bool(user and getattr(user, "is_authenticated", False))


@database_sync_to_async
def _has_balance(user) -> bool:
    from billing.services import is_billing_exempt
    from wallet.models import Wallet

    if is_billing_exempt(user):
        return True
    return Wallet.fetch_for_user(user).balance > 0


class AuthenticatedConsumer(AsyncWebsocketConsumer):
    """Accepts only users authenticated by JWTAuthMiddleware and joins a per-user group."""
    group_prefix = ""

    async def reject_unauthenticated(self):
        # Accept first: closing before accept becomes a bare HTTP 403, and clients would
        # never see the 4401 code or the message telling them to sign in again.
        await self.accept()
        await self.send_json({"type": "error", "code": "unauthenticated",
                              "message": "Authentication required. Please sign in again."})
        await self.close(code=CLOSE_UNAUTHENTICATED)

    async def connect(self):
        self.user = self.scope.get("user")
        if not _is_authenticated(self.user):
            await self.reject_unauthenticated()
            return
        if self.group_prefix:
            self.group_name = f"{self.group_prefix}_{self.user.id}"
            await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if getattr(self, "group_name", None):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def send_json(self, payload: dict):
        await self.send(text_data=json.dumps(payload))

    async def _parse(self, text_data):
        try:
            return json.loads(text_data or "")
        except json.JSONDecodeError:
            await self.send_json({"type": "error", "message": "Invalid JSON data"})
            return None

    # Group messages pushed from Celery / performance tasks (needs a shared channel layer)
    async def processing_update(self, event):
        await self.send_json(event["data"])

    async def processing_complete(self, event):
        await self.send_json(event["data"])


class OCRConsumer(AuthenticatedConsumer):
    """
    Client -> {"type": "ocr_process", "image": "<base64>", "target_language": "yo",
               "source_language": "auto", "title": "optional"}
    Server -> processing_started, progress..., complete | error
    """
    group_prefix = "ocr"

    async def receive(self, text_data=None, bytes_data=None):
        data = await self._parse(text_data)
        if not data or data.get("type") != "ocr_process":
            return
        await self.send_json({"type": "processing_started", "status": "Processing your image...", "progress": 0})
        try:
            if not await _has_balance(self.user):
                await self.send_json({"type": "error", "code": "insufficient_funds",
                                      "message": "Payment Required. Please top-up your wallet to continue."})
                return
            raw = data.get("image") or ""
            if "," in raw[:100]:  # strip data:image/...;base64,
                raw = raw.split(",", 1)[1]
            image_bytes = base64.b64decode(raw)
            if not image_bytes:
                raise ValueError("No image data provided")
            await self.send_json({"type": "progress", "step": "ocr", "progress": 30,
                                  "message": "Extracting and translating text..."})
            result = await self._translate_image(
                image_bytes,
                data.get("target_language", "en"),
                data.get("source_language", "auto"),
                data.get("title"),
            )
            if not result.get("success"):
                raise RuntimeError(result.get("error") or "Image translation failed")
            await self.send_json({
                "type": "complete",
                "progress": 100,
                "result": {
                    "translation_id": result.get("translation_id"),
                    "original_text": result.get("ocr_text"),
                    "translated_text": result.get("translated_text"),
                    "image_url": result.get("image_url"),
                    "source_language": data.get("source_language", "auto"),
                    "target_language": data.get("target_language", "en"),
                },
            })
        except Exception as e:
            logger.exception("OCR websocket failed")
            await self.send_json({"type": "error", "message": f"Processing failed: {e}"})

    @database_sync_to_async
    def _translate_image(self, image_bytes, target, source, title):
        from django.core.files.base import ContentFile
        from translation.orchestrator import TranslationOrchestrator

        image = ContentFile(image_bytes, name=f"ws_{uuid.uuid4().hex[:8]}.png")
        return TranslationOrchestrator().translate_image(
            user=self.user, image_file=image, target_lang=target, source_lang=source, title=title
        )


class VoiceConsumer(AuthenticatedConsumer):
    """
    One-shot voice translation over a socket (whole clip in one message).
    For streaming, use LiveTranslateConsumer at ws/live-translate/.
    """
    group_prefix = "voice"

    async def receive(self, text_data=None, bytes_data=None):
        data = await self._parse(text_data)
        if not data or data.get("type") != "voice_process":
            return
        await self.send_json({"type": "processing_started", "status": "Processing your audio...", "progress": 0})
        try:
            if not await _has_balance(self.user):
                await self.send_json({"type": "error", "code": "insufficient_funds",
                                      "message": "Payment Required. Please top-up your wallet to continue."})
                return
            audio_b64 = data.get("audio")
            if not audio_b64:
                raise ValueError("No audio data provided")
            target_lang = data.get("target_language", "en")
            source_lang = data.get("source_language", "auto")
            await self.send_json({"type": "progress", "step": "processing", "progress": 50,
                                  "message": "Processing translation..."})
            result = await self._translate(base64.b64decode(audio_b64), target_lang, source_lang)
            if not result.get("success"):
                raise RuntimeError(result.get("error", "Processing failed"))
            await self.send_json({
                "type": "complete",
                "progress": 100,
                "result": {
                    "translation_id": result.get("translation_id"),
                    "original_text": result.get("original_text"),
                    "translated_text": result.get("translated_text"),
                    "source_language": source_lang,
                    "target_language": target_lang,
                    "audio_url": result.get("translated_audio_url"),
                },
            })
        except Exception as e:
            logger.exception("Voice websocket failed")
            await self.send_json({"type": "error", "message": f"Processing failed: {e}"})

    @database_sync_to_async
    def _translate(self, audio_bytes, target_lang, source_lang):
        from translation.orchestrator import TranslationOrchestrator

        return TranslationOrchestrator().translate_speech(
            user=self.user, audio_file=io.BytesIO(audio_bytes),
            target_lang=target_lang, source_lang=source_lang, mode="SHORT",
        )


class ProcessingConsumer(AuthenticatedConsumer):
    """Generic channel for background-task progress pushed via the channel layer."""
    group_prefix = "processing"

    async def receive(self, text_data=None, bytes_data=None):
        if await self._parse(text_data) is not None:
            await self.send_json({"type": "acknowledgment", "message": "Processing request received"})

    async def task_update(self, event):
        await self.send_json(event["data"])

    async def task_complete(self, event):
        await self.send_json(event["data"])


class LiveTranslateConsumer(AuthenticatedConsumer):
    """
    Streaming speech-to-speech translation.

    Connect: wss://<host>/ws/live-translate/?token=<JWT>&source=en&target=yo[&engine=live|turn][&voice=Kore]

    Client -> server
      binary frames : PCM16 LE, 16 kHz, mono (send ~100 ms / 3200-byte chunks)
      {"type": "end_turn"}  speaker paused (required for engine=turn)
      {"type": "stop"}      finish the session (server saves history, then closes)
      {"type": "ping"}

    Server -> client
      binary frames : translated speech, PCM16 LE, 24 kHz, mono
      {"type": "ready", "engine", "source", "target", "session_id", "max_seconds"}
      {"type": "input_transcript" | "output_transcript", "text"}
      {"type": "turn_complete"} {"type": "billing", "seconds", "units_charged"}
      {"type": "session_ending", "reason"|"time_left"} {"type": "error", "code", "message"}
      {"type": "summary", "translation_id", "original_text", "translated_text", "seconds"}
    """

    async def connect(self):
        self.user = self.scope.get("user")
        self.engine = None
        self.finished = False
        if not _is_authenticated(self.user):
            await self.reject_unauthenticated()
            return

        qs = self._query()
        self.source = (qs.get("source") or "auto").lower()
        self.target = (qs.get("target") or "").lower()
        voice = qs.get("voice") or None
        await self.accept()

        if not self.target:
            await self._fail("bad_request", "Query parameter 'target' is required.", CLOSE_BAD_REQUEST)
            return
        if not await _has_balance(self.user):
            await self._fail("insufficient_funds", "Payment Required. Please top-up your wallet to continue.",
                             CLOSE_NO_FUNDS)
            return

        self.session_id = uuid.uuid4().hex
        self.started_at = time.monotonic()
        self.audio_bytes = 0
        self.units_charged = 0
        self.cost_total = Decimal("0")
        self.currency = "CREDITS"
        self.max_seconds = settings.LIVE_TRANSLATE_MAX_SECONDS
        self.last_audio_at = time.monotonic()

        kind = choose_engine(qs.get("engine"), self.source)
        self.engine = build_engine(kind, self._emit, self.source, self.target, voice)
        try:
            await self.engine.start()
        except Exception as e:
            logger.exception("Could not start live translation engine")
            self.engine = None
            await self._fail("upstream_error", f"Could not start translation session: {str(e)[:200]}",
                             CLOSE_UPSTREAM)
            return

        self.keepalive = asyncio.create_task(self._keepalive())
        await self.send_json({"type": "ready", "engine": kind, "source": self.source, "target": self.target,
                              "session_id": self.session_id, "max_seconds": self.max_seconds})

    def _query(self) -> dict:
        from urllib.parse import parse_qs

        q = parse_qs(self.scope.get("query_string", b"").decode())
        return {k: v[0] for k, v in q.items() if v}

    async def _emit(self, item):
        try:
            if isinstance(item, (bytes, bytearray)):
                await self.send(bytes_data=bytes(item))
            else:
                await self.send_json(item)
                if item.get("type") == "error" and item.get("code") == "upstream_error":
                    # Called from the engine's own receive task: finish in a separate task so
                    # engine.close() (which cancels that receive task) does not cancel us mid-way.
                    asyncio.create_task(self._finish(close_code=CLOSE_UPSTREAM))
        except Exception:
            pass  # client already gone

    async def _fail(self, code, message, close_code):
        await self.send_json({"type": "error", "code": code, "message": message})
        await self.close(code=close_code)

    async def receive(self, text_data=None, bytes_data=None):
        if self.engine is None or self.finished:
            return
        if bytes_data is not None:
            await self._on_audio(bytes_data)
            return
        data = await self._parse(text_data)
        if not data:
            return
        kind = data.get("type")
        if kind == "end_turn":
            await self.engine.end_turn()
        elif kind == "stop":
            await self._finish()
        elif kind == "ping":
            await self.send_json({"type": "pong"})

    async def _on_audio(self, chunk: bytes):
        if not chunk:
            return
        seconds_before = self.audio_bytes / BYTES_PER_SECOND_IN
        self.audio_bytes += len(chunk)
        self.last_audio_at = time.monotonic()

        # Pre-pay each started billing unit (default: per minute of input audio).
        per_unit = settings.LIVE_TRANSLATE_SECONDS_PER_UNIT
        if int(seconds_before // per_unit) + 1 > self.units_charged:
            ok, message = await self._charge_unit()
            if not ok:
                await self.send_json({"type": "error", "code": "insufficient_funds", "message": message})
                await self._finish(close_code=CLOSE_NO_FUNDS)
                return
            await self.send_json({"type": "billing", "seconds": round(seconds_before, 1),
                                  "units_charged": self.units_charged})

        if seconds_before >= self.max_seconds:
            await self.send_json({"type": "session_ending", "reason": "max_duration"})
            await self._finish()
            return
        try:
            await self.engine.send_audio(chunk)
        except Exception as e:
            logger.exception("Forwarding audio failed")
            await self.send_json({"type": "error", "code": "upstream_error", "message": str(e)[:200]})
            await self._finish(close_code=CLOSE_UPSTREAM)

    @database_sync_to_async
    def _charge_unit(self):
        from billing.services import BillingService

        res = BillingService.calculate_and_deduct_cost(self.user, "UI", "STS", Decimal("1"))
        if res.get("success"):
            self.units_charged += 1
            self.cost_total += Decimal(str(res.get("cost_deducted") or 0))
            self.currency = res.get("currency") or self.currency
            return True, ""
        error = res.get("error") or ""
        if error.startswith("Insufficient"):
            return False, "Your wallet balance ran out. Please top up to continue."
        # Same behaviour as the REST pipeline: a missing price config does not block the user.
        logger.warning("Live translate billing skipped: %s", error)
        self.units_charged += 1
        return True, ""

    async def _keepalive(self):
        """Gemini closes idle sessions after 120 s; feed silence while the mic is muted."""
        silence = b"\x00" * 3200
        try:
            while not self.finished:
                await asyncio.sleep(15)
                if self.engine and self.engine.name == "live" and time.monotonic() - self.last_audio_at > 60:
                    await self.engine.send_audio(silence)
                    self.last_audio_at = time.monotonic()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("keepalive stopped", exc_info=True)

    async def _finish(self, close_code: int = 1000):
        if self.finished:
            return
        self.finished = True
        if getattr(self, "keepalive", None):
            self.keepalive.cancel()
        engine, self.engine = self.engine, None
        if engine:
            if engine.name == "turn":
                try:
                    await engine.end_turn()  # translate whatever is still buffered
                except Exception:
                    pass
            await engine.close()
            summary = await self._save(engine)
            try:
                await self.send_json({"type": "summary", **summary})
            except Exception:
                pass
        try:
            await self.close(code=close_code)
        except Exception:
            pass

    @database_sync_to_async
    def _save(self, engine) -> dict:
        from translation.choices import TranslationStatus
        from translation.models import SpeechTranslation

        original = " ".join(t.strip() for t in engine.input_transcript if t.strip())
        translated = " ".join(t.strip() for t in engine.output_transcript if t.strip())
        seconds = round(self.audio_bytes / BYTES_PER_SECOND_IN, 1)
        summary = {"translation_id": None, "original_text": original, "translated_text": translated,
                   "seconds": seconds, "units_charged": self.units_charged}
        if not (original or translated):
            return summary
        record = SpeechTranslation.objects.create(
            user=self.user,
            title=f"Live: {original[:60]}" if original else "Live translation",
            original_language=self.source,
            target_language=self.target,
            original_text=original,
            translated_text=translated,
            status=TranslationStatus.COMPLETED,
            mode="SHORT",
            session_id=self.session_id,
            duration=seconds,
            speech_service="STS",
            audio_format="pcm16",
            channel="UI",
            units_processed=Decimal(self.units_charged),
            billing_cost_deducted=self.cost_total,
            billing_currency_used=self.currency,
            total_processing_time=time.monotonic() - self.started_at,
        )
        summary["translation_id"] = str(record.id)
        return summary

    async def disconnect(self, close_code):
        if self.engine is not None and not self.finished:
            await self._finish()
