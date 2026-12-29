from rest_framework import serializers
from .models import (
    TextTranslation, SpeechTranslation, ImageTranslation,
    UserSettings, LanguageSupport
)

from .choices import SpeechServiceType

class LanguageSupportSerializer(serializers.ModelSerializer):
    class Meta:
        model = LanguageSupport
        fields = '__all__'


class UserSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserSettings
        fields = [
            'model', 'voice', 'autoplay', 'auto_detect_language',
            'super_fast_mode', 'source_language', 'target_language',
            'theme', 'audio_quality', 'date_created', 'last_modified',
        ]
        read_only_fields = ['user', 'date_created', 'last_modified']


class TextTranslationSerializer(serializers.ModelSerializer):
    class Meta:
        model = TextTranslation
        fields = [
            'id', 'title', 'mode', 'is_sms', 'is_favorite', 'original_language', 'target_language',
            'status', 'original_text', 'translated_text', 'original_file_url', 
            'translated_file_url', 'error_message', 'total_processing_time', 'date_created'
        ]
        read_only_fields = ['id', 'date_created', 'total_processing_time']

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        # Filter fields based on mode for LIST/GET if needed, 
        # but keep text results as requested for consistency.
        if instance.mode == 'SHORT':
            ret.pop('original_file_url', None)
            ret.pop('translated_file_url', None)
        else:
            from translation.cloud_storage import CloudStorageService
            storage = CloudStorageService()
            if ret.get('original_file_url'):
                ret['original_file_url'] = storage.private_download_url(ret['original_file_url']) or ret['original_file_url']
            if ret.get('translated_file_url'):
                ret['translated_file_url'] = storage.private_download_url(ret['translated_file_url']) or ret['translated_file_url']
        return ret

class SpeechTranslationSerializer(serializers.ModelSerializer):
    class Meta:
        model = SpeechTranslation
        fields = [
            'id', 'title', 'mode', 'speech_service', 'is_favorite', 'audio_format', 'duration',
            'original_audio_url', 'translated_audio_url', 'original_text', 
            'translated_text', 'status', 'original_language', 'target_language',
            'confidence_score', 'error_message', 'total_processing_time', 'date_created'
        ]
        read_only_fields = ['id', 'date_created', 'total_processing_time']

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        # Ensure URLs are correctly populated from FileFields if URLFields are empty
        if not ret.get('original_audio_url') and instance.original_audio:
            try:
                ret['original_audio_url'] = instance.original_audio.url
            except ValueError:
                pass
        
        if not ret.get('translated_audio_url') and instance.translated_audio:
            try:
                ret['translated_audio_url'] = instance.translated_audio.url
            except ValueError:
                pass
                
        from translation.cloud_storage import CloudStorageService
        storage = CloudStorageService()
        if ret.get('original_audio_url'):
            ret['original_audio_url'] = storage.private_download_url(ret['original_audio_url']) or ret['original_audio_url']
        if ret.get('translated_audio_url'):
            ret['translated_audio_url'] = storage.private_download_url(ret['translated_audio_url']) or ret['translated_audio_url']

        # The user wants original_text and translated_text to be present 
        # for STT and TTS regardless of mode.
        return ret

class ImageTranslationSerializer(serializers.ModelSerializer):
    translated_image_status = serializers.SerializerMethodField(
        help_text="none, pending, generating, done, failed or skipped (not enough balance)")
    translated_image_error = serializers.SerializerMethodField()

    class Meta:
        model = ImageTranslation
        fields = [
            'id', 'title', 'mode', 'original_image', 'is_favorite', 'original_image_url', 'ocr_text', 'translated_text',
            'translated_image_url', 'translated_image_status', 'translated_image_error',
            'status', 'original_language', 'target_language', 'error_message', 'billing_cost_deducted',
            'billing_currency_used', 'total_processing_time', 'date_created'
        ]
        read_only_fields = ['id', 'date_created', 'total_processing_time']

    @staticmethod
    def _image_info(obj):
        return (obj.metadata or {}).get('translated_image') or {}

    def get_translated_image_status(self, obj):
        return self._image_info(obj).get('status', 'none')

    def get_translated_image_error(self, obj):
        return self._image_info(obj).get('error')

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        from translation.orchestrator import TranslationOrchestrator
        ret['translated_image_url'] = TranslationOrchestrator._translated_image_url(instance)
        # The media bucket is private: hand out a short-lived signed URL for display.
        if ret.get('original_image_url'):
            from translation.cloud_storage import CloudStorageService
            ret['original_image_url'] = (CloudStorageService().private_download_url(ret['original_image_url'])
                                         or ret['original_image_url'])
        return ret

# Patch Serializers (Only title allowed)
class TextTranslationTitleSerializer(serializers.ModelSerializer):
    class Meta:
        model = TextTranslation
        fields = ['title']

class SpeechTranslationTitleSerializer(serializers.ModelSerializer):
    class Meta:
        model = SpeechTranslation
        fields = ['title']

class ImageTranslationTitleSerializer(serializers.ModelSerializer):
    class Meta:
        model = ImageTranslation
        fields = ['title']

# Request Serializers
# Text Request Serializers
class TextShortRequestSerializer(serializers.Serializer):
    text = serializers.CharField(required=True)
    target_language = serializers.CharField(max_length=10, default='en')
    source_language = serializers.CharField(max_length=10, default='auto')
    is_sms = serializers.BooleanField(default=False)

class TextLargeRequestSerializer(serializers.Serializer):
    """Upload a document: .pdf, .docx, .epub, .txt, .md, .csv or .xlsx."""
    webhook_url = serializers.URLField(
        required=False, allow_blank=True,
        help_text="API keys only: public https:// URL that receives a signed POST when the job "
                  "completes or fails (in addition to webhooks registered for the key).")
    file = serializers.FileField(required=False, allow_null=True)
    original_file_url = serializers.URLField(required=False, allow_null=True, allow_blank=True, default='')
    target_language = serializers.CharField(max_length=10, default='en')
    source_language = serializers.CharField(max_length=10, default='auto')
    title = serializers.CharField(max_length=255, required=False, allow_blank=True)

    SUPPORTED_DOCUMENT_EXTENSIONS = ('pdf', 'docx', 'epub', 'txt', 'md', 'csv', 'xlsx')

    def validate_file(self, file):
        if file is not None:
            ext = file.name.rsplit('.', 1)[-1].lower() if '.' in (file.name or '') else ''
            if ext not in self.SUPPORTED_DOCUMENT_EXTENSIONS:
                raise serializers.ValidationError(
                    f"Unsupported file type '.{ext}'. Supported: "
                    + ", ".join(f".{e}" for e in self.SUPPORTED_DOCUMENT_EXTENSIONS))
        return file

    def validate(self, data):
        file = data.get('file')
        url = data.get('original_file_url') or None  # treat "" same as None
        if not file and not url:
            raise serializers.ValidationError("Either file or original_file_url is required for document translation")
        if not url:
            data.pop('original_file_url', None)
        return data

# Speech Request Serializers
class SpeechShortRequestSerializer(serializers.Serializer):
    audio_file = serializers.FileField(required=False, allow_null=True)
    original_file_url = serializers.URLField(required=False, allow_null=True, allow_blank=True, default='')
    target_language = serializers.CharField(max_length=10, default='en')
    source_language = serializers.CharField(max_length=10, default='auto')
    speech_service = serializers.ChoiceField(choices=SpeechServiceType.choices, default=SpeechServiceType.STS)

    def validate(self, data):
        audio_file = data.get('audio_file')
        url = data.get('original_file_url') or None
        if not audio_file and not url:
            raise serializers.ValidationError("Either audio_file or original_file_url is required")
        if not url:
            data.pop('original_file_url', None)
        return data

class SpeechLargeRequestSerializer(serializers.Serializer):
    webhook_url = serializers.URLField(
        required=False, allow_blank=True,
        help_text="API keys only: public https:// URL that receives a signed POST when the job "
                  "completes or fails (in addition to webhooks registered for the key).")
    audio_file = serializers.FileField(required=False, allow_null=True)
    original_file_url = serializers.URLField(required=False, allow_null=True, allow_blank=True, default='')
    target_language = serializers.CharField(max_length=10, default='en')
    source_language = serializers.CharField(max_length=10, default='auto')
    speech_service = serializers.ChoiceField(choices=SpeechServiceType.choices, default=SpeechServiceType.STS)
    title = serializers.CharField(max_length=255, required=False, allow_blank=True)

    def validate(self, data):
        audio_file = data.get('audio_file')
        url = data.get('original_file_url') or None
        if not audio_file and not url:
            raise serializers.ValidationError("Either audio_file or original_file_url is required")
        if not url:
            data.pop('original_file_url', None)
        return data

class ImageTranslationRequestSerializer(serializers.Serializer):
    """Read the text in a photo, screenshot or scan and translate it (one image per request)."""
    MAX_IMAGE_MB = 10
    SUPPORTED_IMAGE_EXTENSIONS = ('jpg', 'jpeg', 'png', 'webp', 'gif', 'bmp', 'heic', 'heif')

    image = serializers.FileField(
        required=True,
        help_text="JPG, PNG, WEBP, GIF, BMP or HEIC, up to 10 MB.")
    target_language = serializers.CharField(max_length=10, default='en')
    source_language = serializers.CharField(max_length=10, default='auto')
    title = serializers.CharField(max_length=255, required=False, allow_blank=True)
    mode = serializers.ChoiceField(
        choices=['SHORT', 'LARGE'], required=False,
        help_text="SHORT waits and returns the translation. LARGE returns at once with a "
                  "translation_id; poll GET /translations/image/{id}/ or use webhook_url. "
                  "Default: SHORT for API keys, LARGE in the Echo app.")
    generate_image = serializers.BooleanField(
        required=False, allow_null=True, default=None,
        help_text="Also return the picture redrawn with the translated text (billed separately per "
                  "image). Default: on in the Echo app, off for API keys.")
    webhook_url = serializers.URLField(required=False, allow_blank=True,
                                       help_text="LARGE mode, API keys only: notified when the image is done.")

    def validate_image(self, image):
        ext = (image.name.rsplit('.', 1)[-1] if '.' in (image.name or '') else '').lower()
        if ext not in self.SUPPORTED_IMAGE_EXTENSIONS:
            raise serializers.ValidationError(
                "Unsupported image type. Use JPG, PNG, WEBP, GIF, BMP or HEIC.")
        if image.size > self.MAX_IMAGE_MB * 1024 * 1024:
            raise serializers.ValidationError(f"Image is too large (max {self.MAX_IMAGE_MB} MB).")
        if image.size == 0:
            raise serializers.ValidationError("The image file is empty.")
        return image

class STTRequestSerializer(serializers.Serializer):
    webhook_url = serializers.URLField(
        required=False, allow_blank=True,
        help_text="API keys only: public https:// URL that receives a signed POST when the job "
                  "completes or fails (in addition to webhooks registered for the key).")
    audio_file = serializers.FileField(required=False, allow_null=True)
    source_language = serializers.CharField(max_length=10, default='auto')
    target_language = serializers.CharField(max_length=10, default='auto')
    session_id = serializers.CharField(required=False, allow_blank=True)
    original_file_url = serializers.URLField(required=False, allow_null=True, allow_blank=True, default='')
    mode = serializers.ChoiceField(choices=['SHORT', 'LARGE'], default='SHORT')

    def validate(self, data):
        audio_file = data.get('audio_file')
        url = data.get('original_file_url') or None
        if not audio_file and not url:
            raise serializers.ValidationError("Either audio_file or original_file_url is required")
        if not url:
            data.pop('original_file_url', None)
        return data

class TTSRequestSerializer(serializers.Serializer):
    webhook_url = serializers.URLField(
        required=False, allow_blank=True,
        help_text="API keys only: public https:// URL that receives a signed POST when the job "
                  "completes or fails (in addition to webhooks registered for the key).")
    text = serializers.CharField(required=True)
    source_language = serializers.CharField(max_length=10, default='en')
    target_language = serializers.CharField(max_length=10, default='en')
    voice = serializers.CharField(max_length=50, required=False, allow_null=True)
    session_id = serializers.CharField(required=False, allow_blank=True)
    mode = serializers.ChoiceField(choices=['SHORT', 'LARGE'], default='SHORT')


class UnifiedTranslationSerializer(serializers.Serializer):
    """Serializer that can handle any translation type"""
    def to_representation(self, instance):
        if isinstance(instance, TextTranslation):
            data = TextTranslationSerializer(instance, context=self.context).data
            data['type'] = 'text'
            return data
        elif isinstance(instance, SpeechTranslation):
            data = SpeechTranslationSerializer(instance, context=self.context).data
            data['type'] = 'speech'
            return data
        elif isinstance(instance, ImageTranslation):
            data = ImageTranslationSerializer(instance, context=self.context).data
            data['type'] = 'image'
            return data
        return {}
