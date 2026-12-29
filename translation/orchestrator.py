import logging
import os
import time
from typing import Dict, Any, Optional, BinaryIO
from django.core.files.base import ContentFile
from .providers.factory import ProviderFactory
from .models import TextTranslation, SpeechTranslation, ImageTranslation
from .choices import TranslationStatus, TranslationMode, SpeechServiceType
from .cloud_storage import cloud_storage
from billing.metering import metered

logger = logging.getLogger(__name__)


class ImageTranslationError(Exception):
    """A user-facing reason an image could not be translated (not charged)."""


def _image_mime_type(image_file, data: bytes) -> str:
    """Real MIME type of the upload (Gemini needs it); sniffed from the bytes first."""
    signatures = [
        (b"\x89PNG", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF8", "image/gif"), (b"BM", "image/bmp"),
    ]
    for sig, mime in signatures:
        if data.startswith(sig):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypmsf1"):
        return "image/heic"
    return getattr(image_file, "content_type", None) or "image/png"


def _parse_image_reply(text: str):
    """(source_text, source_language, translated_text) from the model's JSON reply.

    Falls back to the older "OCR: ... TRANSLATION: ..." format, then to the raw text.
    """
    import json
    import re
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    try:
        data = json.loads(raw, strict=False)
        if isinstance(data, dict):
            return (str(data.get("source_text") or ""), str(data.get("source_language") or ""),
                    str(data.get("translated_text") or ""))
    except ValueError:
        pass
    if "OCR:" in raw and "TRANSLATION:" in raw:
        ocr, translated = raw.split("TRANSLATION:", 1)
        return ocr.replace("OCR:", "").strip(), "", translated.strip()
    return "", "", raw

class TranslationOrchestrator:
    """Orchestrates translation workflows using decoupled providers"""
    
    def __init__(self):
        self.asr = ProviderFactory.get_asr_provider()
        self.translator = ProviderFactory.get_translation_provider()
        self.tts = ProviderFactory.get_tts_provider()

    def _save_audio(self, translation_record: SpeechTranslation, audio_data: bytes,
                    filename: str, user_id: str, language: str) -> None:
        """Save synthesised audio. Try cloud first, fallback to local."""
        
        # Step 1 – try cloud upload first (to avoid read-only file system errors)
        try:
            if cloud_storage.is_available():
                remote_url = cloud_storage.upload_voice_output_file(
                    file_content=audio_data,
                    language=language,
                    user_id=str(user_id)
                )
                if remote_url:
                    translation_record.translated_audio_url = remote_url
                    translation_record.translated_audio.name = None
                    translation_record.save(update_fields=['translated_audio', 'translated_audio_url'])
                    return
                else:
                    logger.warning("Cloud upload returned no URL – falling back to local.")
        except Exception as exc:
            logger.error(f"Cloud upload failed: {exc}")

        # Step 2 – fallback to local storage
        try:
            translation_record.translated_audio.save(filename, ContentFile(audio_data), save=True)
            logger.info(f"Audio saved locally to {translation_record.translated_audio.name}")
        except Exception as e:
            logger.error(f"Failed to save audio locally: {str(e)}")

    def _save_input_audio(self, translation_record: SpeechTranslation, audio_file: Any,
                          filename: str, user_id: str, language: str) -> None:
        """Save input audio file. Try cloud first, fallback to local."""
        
        # Step 1 - try cloud upload first
        try:
            if cloud_storage.is_available():
                if hasattr(audio_file, 'seek'):
                    audio_file.seek(0)

                remote_url = cloud_storage.upload_voice_input_file(
                    file=audio_file,
                    language=language,
                    user_id=str(user_id)
                )
                if remote_url:
                    translation_record.original_audio_url = remote_url
                    translation_record.original_audio.name = None
                    translation_record.save(update_fields=['original_audio', 'original_audio_url'])
                    return
        except Exception as exc:
            logger.error(f"Input audio cloud upload failed: {exc}")

        # Step 2 - fallback to local storage
        try:
            translation_record.original_audio.save(filename, audio_file, save=True)
        except Exception as e:
            logger.error(f"Failed to save input audio locally: {str(e)}")

    def _save_input_image(self, translation_record: ImageTranslation, image_file: Any,
                          filename: str, user_id: str, language: str) -> None:
        """Save input image file. Try cloud first, fallback to local."""
        
        # Step 1 - try cloud upload
        try:
            if cloud_storage.is_available():
                if hasattr(image_file, 'seek'):
                    image_file.seek(0)

                remote_url = cloud_storage.upload_image_input_file(
                    file=image_file,
                    language=language,
                    user_id=str(user_id)
                )
                if remote_url:
                    translation_record.original_image_url = remote_url
                    translation_record.original_image.name = None
                    translation_record.save(update_fields=['original_image', 'original_image_url'])
                    return
        except Exception as exc:
            logger.error(f"Input image cloud upload failed: {exc}")

        # Step 2 - fallback to local storage
        try:
            translation_record.original_image.save(filename, image_file, save=True)
        except Exception as e:
            logger.error(f"Failed to save input image locally: {str(e)}")


    def _log_usage(self, user, result: Dict[str, Any], function_performed: str, 
                   translation_record: Optional[Any] = None) -> None:
        """Log LLM usage metadata"""
        try:
            from .models import LLMLog, TextTranslation, SpeechTranslation, ImageTranslation
            
            usage = result.get('usage')
            input_tokens = 0
            output_tokens = 0
            total_tokens = 0
            
            if usage:
                input_tokens = usage.get('prompt_tokens') or 0
                output_tokens = usage.get('candidates_tokens') or 0
                total_tokens = usage.get('total_tokens') or 0
            
            # For TTS, we might track character count if tokens aren't available
            if function_performed == 'TTS' and not total_tokens:
                input_tokens = result.get('char_count', 0)
            
            # Create log entry
            log_entry = LLMLog.objects.create(
                user=user if user and not user.is_anonymous else None,
                provider=result.get('provider', 'Google'),
                model_name=result.get('model', 'gemini-2.5-flash'),
                function_performed=function_performed,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                latency=result.get('processing_time', 0.0),
                status='success' if result.get('success') else 'failure',
                error_message=result.get('error')
            )
            
            # Link to translation record
            if translation_record:
                if isinstance(translation_record, TextTranslation):
                    log_entry.text_translation = translation_record
                elif isinstance(translation_record, SpeechTranslation):
                    log_entry.speech_translation = translation_record
                elif isinstance(translation_record, ImageTranslation):
                    log_entry.image_translation = translation_record
                log_entry.save()
        except Exception as e:
            logger.error(f"Failed to log LLM usage: {str(e)}")

    def _generate_default_title(self, text: Optional[str] = None, file_obj: Optional[Any] = None, 
                               url: Optional[str] = None, prefix: str = "Translation") -> str:
        """Generate a default title from content"""
        if text:
            # First 50 chars or first line
            clean_text = text.strip()
            if clean_text:
                title = clean_text[:50].split('\n')[0]
                return title + ("..." if len(clean_text) > 50 else "")
        
        if file_obj and hasattr(file_obj, 'name'):
            return f"{prefix}: {file_obj.name}"
        
        if url:
            # Extract filename from URL
            from urllib.parse import urlparse
            import os
            try:
                path = urlparse(url).path
                filename = os.path.basename(path)
                if filename:
                    return f"{prefix}: {filename}"
            except Exception:
                pass
        
        return f"{prefix} {int(time.time())}"

    @metered('TTT')
    def translate_text(self, user, text: Optional[str], target_lang: str, source_lang: str = 'auto', 
                      is_sms: bool = False, mode: str = 'SHORT', session_id: Optional[str] = None,
                      original_file_url: Optional[str] = None, title: Optional[str] = None, channel: str = 'UI') -> Dict[str, Any]:
        """Orchestrate text-to-text translation"""
        start_time = time.time()
        
        # Generate default title if not provided
        if not title:
            title = self._generate_default_title(text=text, url=original_file_url, prefix="Text")
            
        # Create record
        translation_record = TextTranslation.objects.create(
            user=user,
            title=title,
            original_text=text,
            original_language=source_lang,
            target_language=target_lang,
            is_sms=is_sms,
            mode=mode,
            session_id=session_id,
            original_file_url=original_file_url,
            status=TranslationStatus.PROCESSING
        )
        
        try:
            # Handle empty text with valid URL
            if not text and original_file_url:
                import requests
                # Download and extract logic ...
                response = requests.get(original_file_url, timeout=120)
                response.raise_for_status()
                text = response.text
                translation_record.original_text = text[:1000] + "..." if len(text) > 1000 else text
                translation_record.save()

            # Execute translation
            result = self.translator.translate(text, source_lang, target_lang)
            
            # Log usage
            self._log_usage(user, result, 'Translation', translation_record)
            
            if result['success']:
                translation_record.translated_text = result['translated_text']
                translation_record.status = TranslationStatus.COMPLETED
                
                # Calculate billing cost (Text = per million characters)
                if text and user and not user.is_anonymous:
                    from billing.services import BillingService
                    from decimal import Decimal
                    units = Decimal(str(len(text))) / Decimal('1000000.0')
                    billing_res = BillingService.calculate_and_deduct_cost(user, channel, 'TTT', units, reference=translation_record.id)
                    if billing_res['success']:
                        translation_record.billing_cost_deducted = billing_res['cost_deducted']
                        translation_record.billing_currency_used = billing_res['currency']
                        translation_record.units_processed = units
                        translation_record.channel = channel
            else:
                translation_record.status = TranslationStatus.FAILED
                translation_record.error_message = result.get('error', 'Translation failed')
            
            translation_record.total_processing_time = time.time() - start_time
            translation_record.save()
            
            return {
                'success': result['success'],
                'translation_id': str(translation_record.id),
                'original_text': translation_record.original_text,
                'translated_text': translation_record.translated_text,
                'error': translation_record.error_message
            }
            
        except Exception as e:
            logger.error(f"Orchestrator error in text translation: {str(e)}")
            translation_record.status = TranslationStatus.FAILED
            translation_record.error_message = str(e)
            translation_record.save()
            return {'success': False, 'error': str(e)}

    @metered('STS')
    def translate_speech(self, user, audio_file: Any, target_lang: str, source_lang: str = 'auto', 
                         mode: str = 'SHORT', session_id: Optional[str] = None, 
                         original_file_url: Optional[str] = None,
                         translation_id: Optional[str] = None, title: Optional[str] = None, channel: str = 'UI') -> Dict[str, Any]:
        """Orchestrate speech-to-speech translation"""
        start_time = time.time()
        
        if translation_id:
            translation_record = SpeechTranslation.objects.get(id=translation_id)
            if translation_record.status != TranslationStatus.PROCESSING:
                translation_record.status = TranslationStatus.PROCESSING
                translation_record.save()
        else:
            # Generate default title if not provided
            if not title:
                title = self._generate_default_title(file_obj=audio_file, url=original_file_url, prefix="Speech")
                
            # Create record
            translation_record = SpeechTranslation.objects.create(
                user=user,
                title=title,
                original_language=source_lang,
                target_language=target_lang,
                mode=mode,
                session_id=session_id,
                original_audio_url=original_file_url,
                status=TranslationStatus.PROCESSING,
                speech_service=SpeechServiceType.STS
            )
        
        # Save original audio (locally + cloud upload + local cleanup)
        if audio_file and not isinstance(audio_file, (str, bytes)) and hasattr(audio_file, 'name'):
            self._save_input_audio(
                translation_record=translation_record,
                audio_file=audio_file,
                filename=f"input_{translation_record.id}.wav",
                user_id=translation_record.user_id,
                language=translation_record.original_language
            )
        
        try:
            # 1. ASR - Convert speech to text
            asr_result = self.asr.transcribe(audio_file or original_file_url, source_lang)
            self._log_usage(user, asr_result, 'ASR', translation_record)
            
            if not asr_result['success']:
                raise Exception(f"ASR failed: {asr_result.get('error')}")
            
            translation_record.original_text = asr_result['text']
            translation_record.original_language = asr_result.get('language', source_lang)
            translation_record.confidence_score = asr_result.get('confidence', 0.0)
            
            # 2. Translation
            trans_result = self.translator.translate(asr_result['text'], translation_record.original_language, target_lang)
            self._log_usage(user, trans_result, 'Translation', translation_record)
            
            if not trans_result['success']:
                raise Exception(f"Translation failed: {trans_result.get('error')}")
            
            translation_record.translated_text = trans_result['translated_text']
            
            # 3. TTS - Synthesize (If mode is SHORT or explicitly requested via STS)
            if mode == 'SHORT' or translation_record.speech_service == 'STS':
                tts_result = self.tts.synthesize(translation_record.translated_text, target_lang)
                self._log_usage(user, tts_result, 'TTS', translation_record)
                
                if tts_result['success'] and tts_result['audio_data']:
                    # Save translated audio (locally + cloud upload + local cleanup)
                    self._save_audio(
                        translation_record=translation_record,
                        audio_data=tts_result['audio_data'],
                        filename=f"output_{translation_record.id}.wav",
                        user_id=translation_record.user_id,
                        language=translation_record.target_language
                    )
            
            translation_record.status = TranslationStatus.COMPLETED
            translation_record.total_processing_time = time.time() - start_time
            
            # Calculate billing cost (Speech = per minute)
            # TODO: Extract exact audio duration. Using 1.0 minute default for now.
            if user and not user.is_anonymous:
                from billing.services import BillingService
                from decimal import Decimal
                units = Decimal('1.0')
                billing_res = BillingService.calculate_and_deduct_cost(user, channel, 'STS', units, reference=translation_record.id)
                if billing_res['success']:
                    translation_record.billing_cost_deducted = billing_res['cost_deducted']
                    translation_record.billing_currency_used = billing_res['currency']
                    translation_record.units_processed = units
                    translation_record.channel = channel
                
            translation_record.save()
            
            # Prefer the cloud URL when available, fall back to local FileField URLs
            translated_audio_url = (
                translation_record.translated_audio_url
                or (translation_record.translated_audio.url if translation_record.translated_audio else None)
            )
            original_audio_url = (
                translation_record.original_audio_url
                or (translation_record.original_audio.url if translation_record.original_audio else None)
            )
            
            return {
                'success': True,
                'translation_id': str(translation_record.id),
                'original_text': translation_record.original_text,
                'translated_text': translation_record.translated_text,
                'original_audio_url': original_audio_url,
                'translated_audio_url': translated_audio_url
            }
            
        except Exception as e:
            logger.error(f"Orchestrator error in speech translation: {str(e)}")
            translation_record.status = TranslationStatus.FAILED
            translation_record.error_message = str(e)
            translation_record.save()
            return {'success': False, 'error': str(e)}
            
    @metered('STT')
    def speech_to_text(self, user, audio_file: Any, source_language: str = 'auto', 
                       target_language: Optional[str] = None,
                       mode: str = 'SHORT', session_id: Optional[str] = None,
                       original_file_url: Optional[str] = None,
                       translation_id: Optional[str] = None, title: Optional[str] = None, channel: str = 'UI') -> Dict[str, Any]:
        """Standalone Speech-to-Text (ASR) with optional translation"""
        # Maintain backward compatibility if language was passed positionally
        # (Though we prefer keyword arguments now)
        target_lang = target_language or source_language
        start_time = time.time()
        
        if translation_id:
            translation_record = SpeechTranslation.objects.get(id=translation_id)
            if translation_record.status != TranslationStatus.PROCESSING:
                translation_record.status = TranslationStatus.PROCESSING
                translation_record.save()
        else:
            # Generate default title if not provided
            if not title:
                title = self._generate_default_title(file_obj=audio_file, url=original_file_url, prefix="STT")
                
            # Create record
            translation_record = SpeechTranslation.objects.create(
                user=user,
                title=title,
                original_language=source_language,
                target_language=target_lang,
                mode=mode,
                session_id=session_id,
                original_audio_url=original_file_url,
                status=TranslationStatus.PROCESSING,
                speech_service=SpeechServiceType.STT
            )
        
        # Save audio file if provided (locally + cloud upload + local cleanup)
        if audio_file and not isinstance(audio_file, (str, bytes)) and hasattr(audio_file, 'name'):
            self._save_input_audio(
                translation_record=translation_record,
                audio_file=audio_file,
                filename=f"stt_input_{translation_record.id}.wav",
                user_id=translation_record.user_id,
                language=translation_record.original_language
            )
            
        try:
            # Execute ASR
            asr_result = self.asr.transcribe(audio_file or original_file_url, source_language)
            self._log_usage(user, asr_result, 'ASR', translation_record)
            
            if not asr_result['success']:
                raise Exception(f"ASR failed: {asr_result.get('error')}")
            
            transcription = asr_result['text']
            detected_source_lang = asr_result.get('language', source_language)
            
            # Update record with transcription
            translation_record.original_text = transcription
            translation_record.original_language = detected_source_lang
            translation_record.confidence_score = asr_result.get('confidence', 0.0)
            
            # Optional: Perform translation if target differs from source
            final_text = ''
            if target_lang != detected_source_lang and target_lang != 'auto':
                trans_result = self.translator.translate(transcription, detected_source_lang, target_lang)
                self._log_usage(user, trans_result, 'Translation', translation_record)
                if trans_result['success']:
                    final_text = trans_result['translated_text']
            
            translation_record.translated_text = final_text
            translation_record.status = TranslationStatus.COMPLETED
            translation_record.total_processing_time = time.time() - start_time
            
            # Calculate billing cost (Speech-to-Text = per minute)
            if user and not user.is_anonymous:
                from billing.services import BillingService
                from decimal import Decimal
                units = Decimal('1.0')
                billing_res = BillingService.calculate_and_deduct_cost(user, channel, 'STT', units, reference=translation_record.id)
                if billing_res['success']:
                    translation_record.billing_cost_deducted = billing_res['cost_deducted']
                    translation_record.billing_currency_used = billing_res['currency']
                    translation_record.units_processed = units
                    translation_record.channel = channel
                
            translation_record.save()
            
            # Prefer the cloud URL when available, fall back to local FileField URL
            original_audio_url = (
                translation_record.original_audio_url
                or (translation_record.original_audio.url if translation_record.original_audio else None)
            )
            
            return {
                'success': True,
                'translation_id': str(translation_record.id),
                'original_text': transcription,
                'translated_text': final_text,
                'original_audio_url': original_audio_url,
                'language': translation_record.original_language,
                'confidence': translation_record.confidence_score
            }
            
        except Exception as e:
            logger.error(f"Orchestrator error in STT: {str(e)}")
            translation_record.status = TranslationStatus.FAILED
            translation_record.error_message = str(e)
            translation_record.save()
            return {'success': False, 'error': str(e)}

    @metered('TTS')
    def text_to_speech(self, user, text: str, source_language: str = 'en', 
                       target_language: Optional[str] = None, voice: Optional[str] = None,
                       mode: str = 'SHORT', session_id: Optional[str] = None,
                       translation_id: Optional[str] = None, title: Optional[str] = None,
                       channel: str = 'UI') -> Dict[str, Any]:
        """Standalone Text-to-Speech (TTS) with optional translation"""
        target_lang = target_language or source_language
        start_time = time.time()
        
        if translation_id:
            translation_record = SpeechTranslation.objects.get(id=translation_id)
            if translation_record.status != TranslationStatus.PROCESSING:
                translation_record.status = TranslationStatus.PROCESSING
                translation_record.save()
        else:
            # Generate default title if not provided
            if not title:
                title = self._generate_default_title(text=text, prefix="TTS")
                
            # Create record
            translation_record = SpeechTranslation.objects.create(
                user=user,
                title=title,
                original_language=source_language,
                target_language=target_lang,
                original_text=text,
                mode=mode,
                session_id=session_id,
                status=TranslationStatus.PROCESSING,
                speech_service=SpeechServiceType.TTS
            )
        
        try:
            # 1. Optional: Translate text if target language differs
            text_to_synthesize = text
            if target_lang != source_language and source_language != 'auto':
                trans_result = self.translator.translate(text, source_language, target_lang)
                self._log_usage(user, trans_result, 'Translation', translation_record)
                if trans_result['success']:
                    text_to_synthesize = trans_result['translated_text']
            
            translation_record.translated_text = text_to_synthesize
            
            # 2. Execute TTS with target language
            tts_result = self.tts.synthesize(text_to_synthesize, target_lang, voice)
            self._log_usage(user, tts_result, 'TTS', translation_record)
            
            if not tts_result['success'] or not tts_result['audio_data']:
                raise Exception(f"TTS failed: {tts_result.get('error')}")
            
            # Save translated audio (locally + cloud upload + local cleanup)
            self._save_audio(
                translation_record=translation_record,
                audio_data=tts_result['audio_data'],
                filename=f"tts_output_{translation_record.id}.wav",
                user_id=translation_record.user_id,
                language=translation_record.target_language
            )
            
            translation_record.status = TranslationStatus.COMPLETED
            translation_record.total_processing_time = time.time() - start_time

            # Text-to-speech is charged per request (or by tokens, per the TTS price setting).
            if user and not user.is_anonymous:
                from billing.services import BillingService
                from decimal import Decimal
                units = Decimal('1.0')
                billing_res = BillingService.calculate_and_deduct_cost(
                    user, channel, 'TTS', units, reference=translation_record.id)
                if billing_res['success']:
                    translation_record.billing_cost_deducted = billing_res['cost_deducted']
                    translation_record.billing_currency_used = billing_res['currency']
                    translation_record.units_processed = units
                    translation_record.channel = channel
            translation_record.save()
            
            # Prefer the cloud URL when available, fall back to local FileField URL
            translated_audio_url = (
                translation_record.translated_audio_url
                or (translation_record.translated_audio.url if translation_record.translated_audio else None)
            )
            return {
                'success': True,
                'translation_id': str(translation_record.id),
                'translated_audio_url': translated_audio_url,
                'original_text': translation_record.original_text,
                'translated_text': translation_record.translated_text
            }
            
        except Exception as e:
            logger.error(f"Orchestrator error in TTS: {str(e)}")
            translation_record.status = TranslationStatus.FAILED
            translation_record.error_message = str(e)
            translation_record.save()
            return {'success': False, 'error': str(e)}

    def translate_image(self, user, image_file, target_lang: str, source_lang: str = 'auto',
                        title: Optional[str] = None, channel: str = 'UI',
                        generate_image: bool = False) -> Dict[str, Any]:
        """Read and translate an image now (used by the realtime socket and synchronous API calls)."""
        record, image_data, error = self.start_image_translation(
            user, image_file, target_lang, source_lang, title=title, channel=channel,
            generate_image=generate_image)
        if error:
            return {'success': False, 'error': error, 'translation_id': str(record.id)}
        return self.run_image_translation(record, image_data, user=user)

    def start_image_translation(self, user, image_file, target_lang: str, source_lang: str = 'auto',
                                title: Optional[str] = None, channel: str = 'UI',
                                mode: str = TranslationMode.SHORT, generate_image: bool = False):
        """Create the record, store the upload and check the wallet.

        Returns (record, image_bytes, error). ``error`` is a user-facing message and the record
        is already marked FAILED when it is set.
        """
        if not title:
            title = self._generate_default_title(file_obj=image_file, prefix="Image")
        background = mode == TranslationMode.LARGE
        translation_record = ImageTranslation.objects.create(
            user=user if user and not user.is_anonymous else None,
            title=title,
            original_language=source_lang,
            target_language=target_lang,
            mode=mode,
            channel=channel,
            status=TranslationStatus.PENDING if background else TranslationStatus.PROCESSING,
        )
        image_file.seek(0)
        image_data = image_file.read()
        translation_record.metadata = {'mime_type': _image_mime_type(image_file, image_data)}
        if generate_image:
            translation_record.metadata['translated_image'] = {'status': 'pending'}
        translation_record.save(update_fields=['metadata'])
        # Save original image (cloud upload, falling back to local storage)
        self._save_input_image(
            translation_record=translation_record,
            image_file=image_file,
            filename=f"input_{translation_record.id}.png",
            user_id=translation_record.user_id,
            language=translation_record.original_language
        )

        from billing.services import BillingService
        from decimal import Decimal
        if user and not user.is_anonymous:
            quote = BillingService.quote(user, channel, 'IMG', Decimal('1'))
            if quote and not quote['affordable']:
                error = (f"Insufficient wallet balance: this image costs {quote['cost']} {quote['currency']}. "
                         "Please top up and try again.")
                translation_record.status = TranslationStatus.FAILED
                translation_record.error_message = error
                translation_record.save()
                return translation_record, image_data, error
        return translation_record, image_data, None

    @staticmethod
    def _translated_image_url(record) -> Optional[str]:
        """Viewable URL of the translated picture (signed when it is in the private bucket)."""
        url = record.translated_image_url or (record.translated_image.url if record.translated_image else None)
        if url and url.startswith('http'):
            url = cloud_storage.private_download_url(url) or url
        return url

    # Models tried in order: a brief outage or rate limit on the main model should not fail the image.
    IMAGE_MODELS = ("gemini-2.5-flash", "gemini-2.5-flash", "gemini-2.5-flash-lite")

    def _read_image_text(self, image_data: bytes, mime_type: str, prompt: str):
        """Call Gemini, retrying transient errors. Returns (response, model, latency)."""
        from google import genai
        from google.genai import errors, types
        from django.conf import settings

        # Same client settings as the providers; HTTP/2 disabled to prevent ProtocolError
        client = genai.Client(
            api_key=settings.GEMINI_API_KEY,
            http_options=types.HttpOptions(client_args={"http2": False})
        )
        last_error = None
        for attempt, model in enumerate(self.IMAGE_MODELS):
            if attempt:
                time.sleep(2 * attempt)
            start_ai = time.time()
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=[types.Part.from_bytes(data=image_data, mime_type=mime_type), prompt],
                    config=types.GenerateContentConfig(response_mime_type="application/json"),
                )
                return response, model, time.time() - start_ai
            except errors.ClientError as e:
                if getattr(e, 'code', None) != 429:
                    raise  # bad request (e.g. unreadable image): retrying will not help
                last_error = e
            except Exception as e:  # 5xx, timeouts, dropped connections
                last_error = e
            logger.warning(f"Image read attempt {attempt + 1} with {model} failed: {last_error}")
        raise last_error

    # Redraws the picture with the translated text. Pro renders long passages and diacritics
    # (e.g. Yoruba dots and tone marks) far more reliably; Flash is the cheaper fallback.
    IMAGE_RENDER_MODELS = ("gemini-3-pro-image", "gemini-3-pro-image", "gemini-3.1-flash-image")

    def _render_translated_image(self, image_data: bytes, mime_type: str, source_text: str,
                                 translated_text: str, target_name: str):
        """The picture with its text replaced by ``translated_text``. Returns (bytes, mime, model)."""
        from google import genai
        from google.genai import types
        from django.conf import settings

        models = getattr(settings, 'IMAGE_RENDER_MODELS', None) or self.IMAGE_RENDER_MODELS
        prompt = (
            f"Recreate this exact image with every piece of visible text replaced by its {target_name} "
            "translation. Keep everything else identical: layout, aspect ratio, background, colours, "
            "photos, decorations, logos, font styles, text sizes, alignment and emphasis (for example "
            "words in a different colour or weight keep that colour or weight). Every line of text must "
            f"be in {target_name}; do not leave any of the original language behind.\n"
            f"Use exactly the translated text below, spelled exactly as given, including every accent, "
            "tone mark, dot below and other diacritic.\n\n"
            f"ORIGINAL TEXT:\n{source_text}\n\nTRANSLATED TEXT ({target_name}):\n{translated_text}\n\n"
            "Leave logos, brand names and people's names unchanged. Do not add any text that is not in "
            "the translation."
        )
        client = genai.Client(
            api_key=settings.GEMINI_API_KEY,
            http_options=types.HttpOptions(client_args={"http2": False}, timeout=180_000)
        )
        last_error: Exception = RuntimeError("No image was generated")
        for attempt, model in enumerate(models):
            if attempt:
                time.sleep(2 * attempt)
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=[types.Part.from_bytes(data=image_data, mime_type=mime_type), prompt],
                    config=types.GenerateContentConfig(response_modalities=["IMAGE", "TEXT"]),
                )
                parts = []
                for candidate in response.candidates or []:
                    parts += list(getattr(candidate.content, 'parts', None) or [])
                images = [p for p in parts
                          if getattr(p, 'inline_data', None) and getattr(p.inline_data, 'data', None)
                          and not getattr(p, 'thought', False)]
                if images:
                    final = images[-1].inline_data
                    return final.data, final.mime_type or 'image/png', model
                last_error = RuntimeError(f"{model} returned no image")
            except Exception as e:
                last_error = e
            logger.warning(f"Translated image attempt {attempt + 1} with {model} failed: {last_error}")
        raise last_error

    def _add_translated_image(self, translation_record: ImageTranslation, image_data: bytes,
                              mime_type: str, target_name: str, user, channel: str) -> None:
        """Generate, store and charge for the translated picture. Never fails the text result."""
        from billing.metering import metering
        from billing.services import BillingService
        from decimal import Decimal

        info = {'status': 'generating'}
        translation_record.metadata = {**(translation_record.metadata or {}), 'translated_image': info}
        billable = bool(user and not user.is_anonymous)
        if billable:
            quote = BillingService.quote(user, channel, 'IMGT', Decimal('1'))
            if quote and not quote['affordable']:
                info.update(status='skipped', error=(
                    f"Not enough balance for the translated image ({quote['cost']} {quote['currency']}). "
                    "The text translation is below."))
                return
        translation_record.save(update_fields=['metadata'])  # pollers see the text and "generating"

        with metering() as meter:
            try:
                start = time.time()
                rendered, rendered_mime, model = self._render_translated_image(
                    image_data, mime_type, translation_record.ocr_text or '',
                    translation_record.translated_text or '', target_name)
            except Exception as e:
                logger.exception(f"Translated image for {translation_record.id} failed: {e}")
                info.update(status='failed', error="The translated image could not be created. "
                                                   "The text translation is below.",
                            detail=str(e)[:500])
                # Billable runs already closed the outer meter on the text charge, so record the
                # image's usage here; otherwise the outer meter records everything at the end.
                if billable and meter.total_tokens:
                    BillingService.record_usage(meter, user=user, channel=channel,
                                                translation_type='IMGT', reference=str(translation_record.id))
                return

        ext = {'image/jpeg': 'jpg', 'image/webp': 'webp'}.get(rendered_mime, 'png')
        url = None
        try:
            url = cloud_storage.upload_image_output_file(rendered, str(translation_record.user_id or 'anon'), ext)
        except Exception as e:
            logger.error(f"Translated image upload failed: {e}")
        if url:
            translation_record.translated_image_url = url
        else:
            translation_record.translated_image.save(
                f"translated_{translation_record.id}.{ext}", ContentFile(rendered), save=False)
        info.update(status='done', model=model, seconds=round(time.time() - start, 1))

        if billable:
            res = BillingService.calculate_and_deduct_cost(
                user, channel, 'IMGT', Decimal('1'), reference=translation_record.id, meter=meter)
            if res['success']:
                translation_record.billing_cost_deducted = (
                    (translation_record.billing_cost_deducted or Decimal('0')) + res['cost_deducted'])
                info['cost'] = str(res['cost_deducted'])
            else:
                logger.warning(f"Translated image {translation_record.id}: billing failed: {res.get('error')}")

    @metered('IMG')
    def run_image_translation(self, translation_record: ImageTranslation, image_data: bytes,
                              user=None) -> Dict[str, Any]:
        """Read the text in a stored image job, translate it and charge for it."""
        from billing.services import BillingService
        from decimal import Decimal

        start_time = time.time()
        channel = translation_record.channel or 'UI'
        target_lang = translation_record.target_language
        source_lang = translation_record.original_language
        billable = bool(user and not user.is_anonymous)
        if translation_record.status != TranslationStatus.PROCESSING:
            translation_record.status = TranslationStatus.PROCESSING
            translation_record.save(update_fields=['status'])

        try:
            mime_type = (translation_record.metadata or {}).get('mime_type') or _image_mime_type(None, image_data)

            from translation.providers.gemini.tts import language_name
            target_name = language_name(target_lang)
            source_hint = ("" if not source_lang or source_lang == 'auto'
                           else f" The text is written in {language_name(source_lang)}.")
            prompt = (
                "Read all the text in this image, in natural reading order, keeping line breaks "
                f"between separate lines or blocks.{source_hint} Then translate it into {target_name}. "
                f"Write {target_name} with its full standard orthography, including all tone marks and "
                "diacritics. Keep numbers, prices, dates, names and URLs unchanged.\n"
                'Reply with JSON only: {"source_text": "<text exactly as it appears>", '
                '"source_language": "<ISO 639-1 code of the text>", "translated_text": "<translation>"}. '
                'If the image contains no readable text, reply {"source_text": "", '
                '"source_language": "", "translated_text": ""}.'
            )

            response, model, ai_latency = self._read_image_text(image_data, mime_type, prompt)

            usage = None
            if getattr(response, 'usage_metadata', None):
                usage = {
                    'prompt_tokens': response.usage_metadata.prompt_token_count,
                    'candidates_tokens': response.usage_metadata.candidates_token_count,
                    'total_tokens': response.usage_metadata.total_token_count
                }
            self._log_usage(user, {
                'success': True,
                'usage': usage,
                'processing_time': ai_latency,
                'model': model,
                'provider': 'Google'
            }, 'Image', translation_record)

            ocr_text, detected, translated_text = _parse_image_reply(response.text or "")
            if not ocr_text.strip() and not translated_text.strip():
                raise ImageTranslationError("No readable text was found in this image.")

            translation_record.ocr_text = ocr_text
            translation_record.translated_text = translated_text
            if detected and (not source_lang or source_lang == 'auto'):
                translation_record.original_language = detected[:10]

            cost, currency = Decimal('0'), None
            if billable:
                billing_res = BillingService.calculate_and_deduct_cost(user, channel, 'IMG', Decimal('1'), reference=translation_record.id)
                if billing_res['success']:
                    cost, currency = billing_res['cost_deducted'], billing_res['currency']
                    translation_record.billing_cost_deducted = cost
                    translation_record.billing_currency_used = currency
                    translation_record.units_processed = Decimal('1')
                else:
                    logger.warning(f"Image translation {translation_record.id}: billing failed: {billing_res.get('error')}")

            if (translation_record.metadata or {}).get('translated_image'):
                translation_record.save()  # the text is ready: show it while the picture is drawn
                self._add_translated_image(translation_record, image_data, mime_type, target_name,
                                           user, channel)

            translation_record.status = TranslationStatus.COMPLETED
            translation_record.error_message = None
            translation_record.total_processing_time = time.time() - start_time
            translation_record.save()

            # Prefer the cloud URL when available, fall back to local FileField URL
            image_url = (
                translation_record.original_image_url
                or (translation_record.original_image.url if translation_record.original_image else None)
            )
            if image_url and image_url.startswith('http'):
                image_url = cloud_storage.private_download_url(image_url) or image_url

            return {
                'success': True,
                'translation_id': str(translation_record.id),
                'title': translation_record.title,
                'original_language': translation_record.original_language,
                'target_language': target_lang,
                'ocr_text': ocr_text,
                'translated_text': translated_text,
                'image_url': image_url,
                'translated_image_url': self._translated_image_url(translation_record),
                'translated_image': (translation_record.metadata or {}).get('translated_image'),
                'cost': str(translation_record.billing_cost_deducted or cost),
                'currency': currency,
                'total_processing_time': round(translation_record.total_processing_time, 2),
            }

        except ImageTranslationError as e:
            translation_record.status = TranslationStatus.FAILED
            translation_record.error_message = str(e)
            translation_record.save()
            return {'success': False, 'error': str(e), 'translation_id': str(translation_record.id)}
        except Exception as e:
            logger.exception(f"Orchestrator error in image translation {translation_record.id}: {e}")
            translation_record.status = TranslationStatus.FAILED
            translation_record.error_message = "Image translation failed. Please try again."
            translation_record.metadata = {**(translation_record.metadata or {}), 'error_detail': str(e)[:500]}
            translation_record.save()
            return {'success': False, 'error': "Image translation failed. Please try again.",
                    'translation_id': str(translation_record.id)}
