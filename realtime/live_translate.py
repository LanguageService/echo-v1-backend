"""
Real-time speech translation engines used by ``LiveTranslateConsumer``.

Two engines share one small interface so the consumer does not care which one runs:

* ``GeminiLiveEngine`` streams audio to ``gemini-4-live-translate`` over the Gemini
  Live API and relays translated audio + transcripts as they arrive (~3s to first audio).
* ``TurnEngine`` buffers one utterance and, when the client ends the turn, runs the
  existing ASR -> translate -> TTS providers. Slower, but uses the same pipeline as the
  REST voice endpoint; useful for source languages the live model recognises poorly.

Audio contract (both engines):
    input  : raw PCM16 little-endian, 16 kHz, mono
    output : raw PCM16 little-endian, 24 kHz, mono
"""
import array
import asyncio
import io
import logging
import sys
import wave
from typing import Awaitable, Callable, Optional

from django.conf import settings

logger = logging.getLogger(__name__)

INPUT_RATE = 16000
OUTPUT_RATE = 24000
BYTES_PER_SECOND_IN = INPUT_RATE * 2  # 16-bit mono

# Event callback: (event_dict) for JSON events, or raw bytes for translated audio.
Emit = Callable[[object], Awaitable[None]]


class SilenceGate:
    """Trim the silence the live model streams between utterances.

    ``gemini-4-live-translate`` emits audio continuously in real time, roughly half of it
    silent padding, and never sends ``turn_complete``. Clients that mute the mic while
    translated audio plays (half-duplex) would then stay muted for good. The gate keeps
    up to ``keep_ms`` of each pause (so speech still sounds natural), drops the rest, and
    reports when a pause has lasted ``turn_end_ms`` after speech, so the engine can emit
    a ``turn_complete`` the clients already understand.
    """

    def __init__(self, rate: int = OUTPUT_RATE, threshold: int = 300,
                 keep_ms: int = 400, turn_end_ms: int = 800):
        self.threshold = threshold
        self.keep_bytes = rate * 2 * keep_ms // 1000
        self.turn_end_bytes = rate * 2 * turn_end_ms // 1000
        self._silent_run = 0      # bytes of silence since the last voiced chunk
        self._in_speech = False   # voiced audio sent and its turn not yet closed

    @staticmethod
    def peak(chunk: bytes) -> int:
        samples = array.array("h")
        samples.frombytes(chunk[: len(chunk) - len(chunk) % 2])
        if sys.byteorder == "big":
            samples.byteswap()
        return max(max(samples, default=0), -min(samples, default=0))

    def feed(self, chunk: bytes) -> tuple[bytes, bool]:
        """Return (audio to forward, possibly empty; whether a turn just ended)."""
        if self.peak(chunk) > self.threshold:
            self._silent_run = 0
            self._in_speech = True
            return chunk, False
        if not self._in_speech:
            return b"", False  # leading silence or silence between turns
        keep = max(0, min(len(chunk), self.keep_bytes - self._silent_run))
        self._silent_run += len(chunk)
        if self._silent_run >= self.turn_end_bytes:
            self._in_speech = False
            self._silent_run = 0
            return chunk[:keep], True
        return chunk[:keep], False


def pcm16_to_wav(pcm: bytes, rate: int = INPUT_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def wav_to_pcm16(wav_bytes: bytes) -> tuple[bytes, int]:
    """Return (pcm, sample_rate). Falls back to treating input as raw PCM at 24 kHz."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            return w.readframes(w.getnframes()), w.getframerate()
    except wave.Error:
        return wav_bytes, OUTPUT_RATE


class BaseEngine:
    name = "base"

    def __init__(self, emit: Emit, source_lang: str, target_lang: str, voice: Optional[str] = None):
        self.emit = emit
        self.source_lang = source_lang
        self.target_lang = target_lang
        self.voice = voice
        self.input_transcript: list[str] = []
        self.output_transcript: list[str] = []

    async def start(self) -> None: ...
    async def send_audio(self, chunk: bytes) -> None: ...
    async def end_turn(self) -> None: ...
    async def close(self) -> None: ...


class GeminiLiveEngine(BaseEngine):
    name = "live"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._session = None
        self._ctx = None
        self._recv_task: Optional[asyncio.Task] = None
        self._closed = False
        self._gate = SilenceGate()

    def _config(self):
        from google.genai import types

        cfg = dict(
            response_modalities=["AUDIO"],
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            translation_config=types.TranslationConfig(
                target_language_code=self.target_lang,
                echo_target_language=False,
            ),
        )
        if self.voice:
            cfg["speech_config"] = types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice)
                )
            )
        return types.LiveConnectConfig(**cfg)

    async def start(self) -> None:
        from google import genai

        client = genai.Client(
            api_key=settings.GEMINI_API_KEY,
            http_options={"api_version": "v1beta"},
        )
        self._ctx = client.aio.live.connect(model=settings.LIVE_TRANSLATE_MODEL, config=self._config())
        self._session = await self._ctx.__aenter__()
        self._recv_task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        """Relay everything Gemini sends until the session ends."""
        try:
            while not self._closed:
                got_any = False
                async for resp in self._session.receive():
                    got_any = True
                    if resp.go_away is not None:
                        await self.emit({"type": "session_ending",
                                         "time_left": str(resp.go_away.time_left or "")})
                    sc = resp.server_content
                    if not sc:
                        continue
                    if sc.input_transcription and sc.input_transcription.text:
                        self.input_transcript.append(sc.input_transcription.text)
                        await self.emit({"type": "input_transcript", "text": sc.input_transcription.text})
                    if sc.output_transcription and sc.output_transcription.text:
                        self.output_transcript.append(sc.output_transcription.text)
                        await self.emit({"type": "output_transcript", "text": sc.output_transcription.text})
                    if sc.model_turn:
                        for part in sc.model_turn.parts or []:
                            if part.inline_data and part.inline_data.data:
                                audio, turn_ended = self._gate.feed(part.inline_data.data)
                                if audio:
                                    await self.emit(audio)
                                if turn_ended:
                                    await self.emit({"type": "turn_complete"})
                    if sc.turn_complete:
                        await self.emit({"type": "turn_complete"})
                if not got_any and not self._closed:
                    # receive() ended without yielding anything: the upstream socket is closed.
                    raise ConnectionError("Live translation session closed by provider")
        except asyncio.CancelledError:
            pass
        except Exception as e:  # upstream dropped / quota / bad config
            if not self._closed:
                logger.exception("Gemini live session failed")
                await self.emit({"type": "error", "code": "upstream_error", "message": str(e)[:300]})

    async def send_audio(self, chunk: bytes) -> None:
        from google.genai import types

        await self._session.send_realtime_input(
            audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={INPUT_RATE}")
        )

    async def end_turn(self) -> None:
        # The live model segments speech itself; flushing tells it the speaker paused.
        await self._session.send_realtime_input(audio_stream_end=True)

    async def close(self) -> None:
        self._closed = True
        if self._recv_task:
            self._recv_task.cancel()
        if self._ctx:
            try:
                await self._ctx.__aexit__(None, None, None)
            except Exception:
                pass


class TurnEngine(BaseEngine):
    """Push-to-talk style: buffer an utterance, translate it when the turn ends."""
    name = "turn"

    MAX_TURN_SECONDS = 60

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._buf = bytearray()
        self._lock = asyncio.Lock()

    async def send_audio(self, chunk: bytes) -> None:
        if len(self._buf) < self.MAX_TURN_SECONDS * BYTES_PER_SECOND_IN:
            self._buf.extend(chunk)

    async def end_turn(self) -> None:
        async with self._lock:
            pcm, self._buf = bytes(self._buf), bytearray()
            if len(pcm) < BYTES_PER_SECOND_IN // 4:  # < 250 ms: nothing said
                await self.emit({"type": "turn_complete"})
                return
            try:
                text, translated, audio = await asyncio.to_thread(self._translate, pcm)
            except Exception as e:
                logger.exception("Turn translation failed")
                await self.emit({"type": "error", "code": "turn_failed", "message": str(e)[:300]})
                return
            if text:
                self.input_transcript.append(text)
                await self.emit({"type": "input_transcript", "text": text})
            if translated:
                self.output_transcript.append(translated)
                await self.emit({"type": "output_transcript", "text": translated})
            if audio:
                pcm_out, rate = wav_to_pcm16(audio)
                if rate != OUTPUT_RATE:
                    await self.emit({"type": "audio_format", "sample_rate": rate})
                for i in range(0, len(pcm_out), 9600):  # ~200 ms frames
                    await self.emit(pcm_out[i:i + 9600])
            await self.emit({"type": "turn_complete"})

    def _translate(self, pcm: bytes):
        from translation.providers.factory import ProviderFactory

        asr = ProviderFactory.get_asr_provider()
        tr = ProviderFactory.get_translation_provider()
        tts = ProviderFactory.get_tts_provider()

        heard = asr.transcribe(io.BytesIO(pcm16_to_wav(pcm)), self.source_lang)
        if not heard.get("success"):
            raise RuntimeError(f"transcription failed: {heard.get('error')}")
        text = (heard.get("text") or "").strip()
        if not text:
            return "", "", b""
        out = tr.translate(text, self.source_lang, self.target_lang)
        if not out.get("success"):
            raise RuntimeError(f"translation failed: {out.get('error')}")
        translated = out.get("translated_text", "")
        speech = tts.synthesize(translated, self.target_lang, **({"voice": self.voice} if self.voice else {}))
        if not speech.get("success"):
            # Still useful: the user gets the text even if TTS is rate-limited.
            return text, translated, b""
        return text, translated, speech.get("audio_data") or b""


def choose_engine(requested: Optional[str], source_lang: str) -> str:
    if requested in ("live", "turn"):
        return requested
    turn_sources = {c.strip() for c in settings.LIVE_TRANSLATE_TURN_SOURCES.split(",") if c.strip()}
    return "turn" if source_lang in turn_sources else "live"


def build_engine(kind: str, emit: Emit, source_lang: str, target_lang: str, voice: Optional[str] = None) -> BaseEngine:
    cls = GeminiLiveEngine if kind == "live" else TurnEngine
    return cls(emit, source_lang, target_lang, voice)
