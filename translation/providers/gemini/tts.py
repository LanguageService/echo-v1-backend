import io
import logging
import time
import wave
import base64
from typing import Dict, Any, Optional
from google import genai
from google.genai import types
from django.conf import settings
from translation.providers.base import BaseTTSProvider

logger = logging.getLogger(__name__)

# Names for the prompt when the LanguageSupport table is unavailable.
_LANGUAGE_NAMES = {
    "en": "English", "yo": "Yoruba", "ig": "Igbo", "ha": "Hausa",
    "sw": "Swahili", "rw": "Kinyarwanda", "fr": "French",
}


def language_name(code: str) -> str:
    """Human-readable language name for a code such as 'yo'; falls back to the code itself."""
    code = (code or "").strip()
    try:
        from translation.models import LanguageSupport

        row = LanguageSupport.objects.filter(code=code).values_list("name", flat=True).first()
        if row:
            return row
    except Exception:  # no DB access (e.g. outside a request); use the static names
        pass
    return _LANGUAGE_NAMES.get(code.lower(), code)

# Initialize GenAI client with HTTP/2 disabled to prevent protocol errors
client = genai.Client(
    api_key=settings.GEMINI_API_KEY,
    http_options=types.HttpOptions(client_args={"http2": False})
)

class GeminiTTSProvider(BaseTTSProvider):
    """Gemini-based Text-to-Speech (TTS) provider"""
    
    def __init__(self, model: Optional[str] = None, fallback_model: Optional[str] = None):
        self.model = model or getattr(settings, "GEMINI_TTS_MODEL", "gemini-3.8-flash-tts")
        fallback = fallback_model if fallback_model is not None else getattr(
            settings, "GEMINI_TTS_FALLBACK_MODEL", "gemini-2.5-flash-preview-tts")
        self.models = [self.model] + ([fallback] if fallback and fallback != self.model else [])

    @staticmethod
    def _extract_audio(response, model_id: str) -> Optional[bytes]:
        """Join every audio part into one WAV; None if the model sent no audio."""
        cands = getattr(response, "candidates", None)
        if not cands:
            logger.error(f"No candidates returned from Gemini TTS model {model_id}.")
            return None
        cand = cands[0]
        if cand.finish_reason and cand.finish_reason != "STOP":
            logger.warning(f"Gemini TTS {model_id} finish reason: {cand.finish_reason}")
        pcm = b""
        for part in (getattr(cand.content, "parts", None) or []):
            if getattr(part, "inline_data", None) and part.inline_data.data:
                pcm += part.inline_data.data  # raw 24 kHz 16-bit mono PCM
            elif getattr(part, "text", None):
                logger.warning(f"Model returned text instead of audio: {part.text[:100]}")
        return GeminiTTSProvider._pcm_to_wav(pcm) if pcm else None

    @staticmethod
    def _pcm_to_wav(pcm_data: bytes, sample_rate: int = 24000,
                    num_channels: int = 1, sample_width: int = 2) -> bytes:
        """Wrap raw PCM bytes in a proper WAV (RIFF) container.
        
        Gemini TTS returns 24 kHz, 16-bit (2-byte), mono PCM.
        Without this header, the file cannot be played by any standard player.
        """
        buf = io.BytesIO()
        with wave.open(buf, 'wb') as wf:
            wf.setnchannels(num_channels)
            wf.setsampwidth(sample_width)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_data)
        return buf.getvalue()
    
    def synthesize(self, text: str, language: str, voice: Optional[str] = 'Zephyr') -> Dict[str, Any]:
        """Synthesize text to speech using Gemini AI"""
        start_time = time.time()
        try:
            if not text or len(text.strip()) == 0:
                return { 'success': False, 'audio_data': None, 'error': 'No text to synthesize' }
            
            # Map common voice names to Gemini names
            voice_mapping = {
                'Zephyr': 'Zephyr',
                'Nova': 'Puck',
                'Orbit': 'Charon',
                'Echo': 'Kore',
                'Breeze': 'Fenrir',
                'Aria': 'Aoede'
            }
            gemini_voice = voice_mapping.get(voice, 'Aoede')
            
            # Try the primary model, then the fallback if it returns no audio.
            audio_data, response, model_id = None, None, None
            for i, model in enumerate(self.models):
                model_id = model if model.startswith("models/") else f"models/{model}"
                # The primary gets the bare text: any instruction in the prompt can end up
                # spoken (3.8-flash-tts read "Read this aloud in Hausa" out loud). The
                # 2.5 fallback needs the language named, or it returns no audio
                # (finish_reason OTHER) for Yoruba and Igbo.
                prompt = text if i == 0 else f"Read this aloud in {language_name(language)}: {text}"
                try:
                    response = client.models.generate_content(
                        model=model_id,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_modalities=["AUDIO"],
                            speech_config=types.SpeechConfig(
                                voice_config=types.VoiceConfig(
                                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                        voice_name=gemini_voice
                                    )
                                )
                            )
                        )
                    )
                except Exception as e:
                    logger.warning(f"Gemini TTS call to {model_id} failed: {e}")
                    response = None
                    continue
                audio_data = self._extract_audio(response, model_id)
                if audio_data:
                    break
                logger.warning(f"Gemini TTS {model_id} returned no audio for language '{language}'")
            if response is None:
                raise Exception("All Gemini TTS models failed")

            processing_time = time.time() - start_time
            
            # Extract usage
            usage = None
            if getattr(response, 'usage_metadata', None):
                usage = {
                    'prompt_tokens': response.usage_metadata.prompt_token_count,
                    'candidates_tokens': response.usage_metadata.candidates_token_count,
                    'total_tokens': response.usage_metadata.total_token_count
                }
            
            return {
                'success': True if audio_data else False,
                'audio_data': audio_data,
                'processing_time': processing_time,
                'usage': usage,
                'char_count': len(text),
                'error': None if audio_data else 'No audio data returned from model',
                'model': model_id,
                'provider': 'Google'
            }
            
        except Exception as e:
            logger.error(f"Error in Gemini TTS provider: {str(e)}")
            return {
                'success': False,
                'audio_data': None,
                'error': str(e),
                'processing_time': time.time() - start_time
            }
