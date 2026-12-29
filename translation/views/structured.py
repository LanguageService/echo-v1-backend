import logging
import os
import time
from django.db import transaction
from api_keys.webhooks import request_developer_app
from rest_framework import viewsets, status, permissions, mixins, serializers
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.decorators import action
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiResponse, inline_serializer
from ..models import TextTranslation, SpeechTranslation, ImageTranslation
from ..serializers import (
    TextTranslationSerializer, SpeechTranslationSerializer, ImageTranslationSerializer,
    TextShortRequestSerializer, TextLargeRequestSerializer,
    SpeechShortRequestSerializer, SpeechLargeRequestSerializer,
    ImageTranslationRequestSerializer,
    TextTranslationTitleSerializer, SpeechTranslationTitleSerializer, ImageTranslationTitleSerializer,
    STTRequestSerializer, TTSRequestSerializer
)
from ..orchestrator import TranslationOrchestrator
from ..choices import TranslationMode, TranslationStatus, SpeechServiceType
from ..tasks import (async_ebook_translation_task, async_voice_translation_task, async_stt_task, async_tts_task,
                     async_image_translation_task)
from ..models import AnonymousTrial

def get_client_ip(request):
    """The visitor's IP, as added by our nginx (the only proxy in front of the app).

    nginx appends the address it saw to X-Forwarded-For, so the *last* entry is the
    trustworthy one; anything before it was sent by the client and can be forged
    (the first entry would let anyone reset their free-trial count at will).
    """
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        return x_forwarded_for.split(',')[-1].strip()
    return request.META.get('REMOTE_ADDR')

logger = logging.getLogger(__name__)



def stash_document_upload(translation, uploaded_file):
    """Copy an uploaded document to cloud storage and record its URL.

    The web and Celery containers do not necessarily share a filesystem, so the
    worker falls back to downloading ``original_file_url`` when the local copy is
    missing. Best effort: without cloud storage the local path is still used.
    """
    from ..cloud_storage import cloud_storage
    if translation.original_file_url or not cloud_storage.is_available():
        return
    try:
        url = cloud_storage.upload_document_input_file(
            file=uploaded_file,
            language=translation.original_language or 'en',
            user_id=str(translation.user_id or 'anonymous'),
        )
        if url:
            translation.original_file_url = url
            translation.save(update_fields=['original_file_url'])
    except Exception as e:  # noqa: BLE001 - never block job submission on this
        logger.warning(f"Could not copy document upload to cloud storage: {e}")

def webhook_url_error(request):
    """400 response if the request carries an unsafe webhook_url, else None."""
    from api_keys.webhooks import WebhookURLError, validate_webhook_url

    url = (request.data.get('webhook_url') or '').strip() if hasattr(request, 'data') else ''
    if not url:
        return None
    try:
        validate_webhook_url(url)
    except WebhookURLError as e:
        return Response({"error": "INVALID_WEBHOOK_URL", "message": str(e)}, status=status.HTTP_400_BAD_REQUEST)
    return None


def register_webhook(request, translation, kind):
    """Remember to notify the API caller's webhook(s) when this background job finishes."""
    from api_keys.webhooks import WebhookURLError, register_job

    try:
        register_job(request, translation, kind)
    except WebhookURLError as e:  # validated already; DNS changed in between
        logger.warning(f"Webhook not registered for {translation.pk}: {e}")


def check_and_increment_trial(request):
    if getattr(request.user, 'is_authenticated', False):
        return None  # Authenticated users have no trial limit here
    
    ip_address = get_client_ip(request)
    trial, created = AnonymousTrial.objects.get_or_create(ip_address=ip_address)
    
    if trial.attempts >= 3:
        return Response({"error": "TRIAL_LIMIT_REACHED", "message": "You have reached the maximum number of free trials. Please sign up to continue."}, status=status.HTTP_403_FORBIDDEN)
    
    trial.attempts += 1
    trial.save()
    return None



from billing.permissions import HasTranslationQuota

class BaseTranslationViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet
):
    permission_classes = [permissions.AllowAny, HasTranslationQuota]
    filter_backends = [DjangoFilterBackend]

    @action(detail=False, methods=['post'], url_path='presigned-url')
    def presigned_url(self, request):
        """Generate a presigned URL for direct S3 uploads"""
        if not getattr(request.user, 'is_authenticated', False):
            return Response({"error": "Authentication required"}, status=status.HTTP_401_UNAUTHORIZED)
            
        file_name = request.data.get('file_name')
        file_type = request.data.get('file_type') # e.g., 'audio', 'document'
        content_type = request.data.get('content_type')
        
        if not file_name or not file_type:
            return Response({"error": "file_name and file_type are required"}, status=status.HTTP_400_BAD_REQUEST)
            
        from ..cloud_storage import cloud_storage
        url_data = cloud_storage.generate_presigned_url(
            file_name=file_name,
            file_type=file_type,
            user_id=str(request.user.id),
            content_type=content_type
        )
        
        if not url_data:
            return Response({"error": "Cloud storage not configured or failed to generate URL"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            
        return Response(url_data)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user if getattr(self.request.user, 'is_authenticated', False) else None)

    def get_queryset(self):
        if getattr(self.request.user, 'is_authenticated', False):
            return self.queryset.filter(user=self.request.user)
        return self.queryset.none()

    def get_serializer_class(self):
        if self.action in ['partial_update', 'update']:
            return self.patch_serializer_class
        return self.serializer_class

    def update(self, request, *args, **kwargs):
        # PATCH is allowed, but PUT is not recommended if it's not restricted
        # However, for simplicity and to follow user request "PATCH should only be title",
        # let's restrict updates to title only.
        if self.action == 'update':
            return Response(
                {"error": "Full updates (PUT) are not allowed. Use PATCH to update the title."}, 
                status=status.HTTP_405_METHOD_NOT_ALLOWED
            )
        return super().update(request, *args, **kwargs)


@extend_schema(tags=["Text Translation"])
class TextTranslationViewSet(BaseTranslationViewSet):
    queryset = TextTranslation.objects.all()
    serializer_class = TextTranslationSerializer
    patch_serializer_class = TextTranslationTitleSerializer
    filterset_fields = ['is_sms', 'mode', 'date_created', 'target_language', 'original_language', 'title', 'status']

    @extend_schema(
        request=TextShortRequestSerializer,
        responses={201: TextTranslationSerializer}
    )
    @action(detail=False, methods=['post'], url_path='base')
    def base(self, request):
        """Short sentence translation"""
        trial_response = check_and_increment_trial(request)
        if trial_response: return trial_response

        serializer = TextShortRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        orchestrator = TranslationOrchestrator()
        result = orchestrator.translate_text(
            user=request.user,
            text=serializer.validated_data['text'],
            target_lang=serializer.validated_data['target_language'],
            source_lang=serializer.validated_data.get('source_language', 'auto'),
            is_sms=serializer.validated_data.get('is_sms', False),
            mode=TranslationMode.SHORT,
            title=request.data.get('title'),
            channel='API' if request_developer_app(request) else 'UI',
        )
        return Response(result, status=status.HTTP_201_CREATED if result.get('success') else status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        request=TextLargeRequestSerializer,
        responses={202: inline_serializer("TextLargeResponse", fields={
            "success": serializers.BooleanField(),
            "translation_id": serializers.UUIDField(),
            "status": serializers.CharField()
        })}
    )
    @action(detail=False, methods=['post'], url_path='document', parser_classes=(MultiPartParser, FormParser, JSONParser))
    def document(self, request):
        """Document/Large text translation"""
        trial_response = check_and_increment_trial(request)
        if trial_response: return trial_response
        webhook_error = webhook_url_error(request)
        if webhook_error: return webhook_error

        import os
        import tempfile

        serializer = TextLargeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        uploaded_file = serializer.validated_data.get('file')
        original_file_url = serializer.validated_data.get('original_file_url')
        
        if uploaded_file and hasattr(uploaded_file, 'name') and uploaded_file.name:
            default_title = uploaded_file.name
        elif original_file_url:
            default_title = original_file_url.split('/')[-1].split('?')[0] or f"Text Document {int(time.time())}"
        else:
            default_title = f"Text Document {int(time.time())}"
        
        translation = TextTranslation.objects.create(
            user=request.user,
            title=serializer.validated_data.get('title') or default_title,
            original_language=serializer.validated_data.get('source_language', 'auto'),
            target_language=serializer.validated_data['target_language'],
            original_file_url=original_file_url or None,
            mode=TranslationMode.LARGE,
            status=TranslationStatus.PENDING,
            channel='API' if request_developer_app(request) else 'UI',
        )
        
        local_file_path = None
        if uploaded_file:
            from django.conf import settings
            # Write to a shared media directory so celery worker can access it
            tmp_dir = os.path.join(settings.MEDIA_ROOT, 'tmp_docs')
            os.makedirs(tmp_dir, exist_ok=True)
            
            suffix = os.path.splitext(uploaded_file.name)[-1] if uploaded_file.name else ''
            local_file_path = os.path.join(tmp_dir, f"doc_{translation.id}{suffix}")
            
            with open(local_file_path, 'wb+') as f:
                for chunk in uploaded_file.chunks():
                    f.write(chunk)
            stash_document_upload(translation, uploaded_file)
        
        _tid = str(translation.id)
        _path = local_file_path
        register_webhook(request, translation, 't2t')
        transaction.on_commit(lambda: async_ebook_translation_task.delay(_tid, _path))
        
        # Return 200 with the inserted row details
        translation.refresh_from_db()
        serializer_response = TextTranslationSerializer(translation, context={'request': request})
        
        return Response({
            "success": True,
            "message": "document processing initiated",
            "translation_id": str(translation.id),
            "translation": serializer_response.data
        }, status=status.HTTP_200_OK)

    @extend_schema(
        request=TextLargeRequestSerializer,
        responses={200: TextTranslationSerializer}
    )
    @action(detail=False, methods=['post'], url_path='document-direct', parser_classes=(MultiPartParser, FormParser))
    def document_direct(self, request):
        """Direct/Synchronous Document translation (blocks until finished)"""
        trial_response = check_and_increment_trial(request)
        if trial_response: return trial_response

        import os
        import tempfile

        serializer = TextLargeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        uploaded_file = serializer.validated_data.get('file')
        original_file_url = serializer.validated_data.get('original_file_url')
        
        if uploaded_file and hasattr(uploaded_file, 'name') and uploaded_file.name:
            default_title = uploaded_file.name
        elif original_file_url:
            default_title = original_file_url.split('/')[-1].split('?')[0] or f"Text Document {int(time.time())}"
        else:
            default_title = f"Text Document {int(time.time())}"
        
        translation = TextTranslation.objects.create(
            user=request.user,
            title=serializer.validated_data.get('title') or default_title,
            original_language=serializer.validated_data.get('source_language', 'auto'),
            target_language=serializer.validated_data['target_language'],
            original_file_url=original_file_url or None,
            mode=TranslationMode.LARGE,
            status=TranslationStatus.PENDING,
            channel='API' if request_developer_app(request) else 'UI',
        )
        
        local_file_path = None
        tmp_file = None
        if uploaded_file:
            # InMemoryUploadedFile has no .path — write to a named temp file first
            # TextTranslation has no FileField, so we only need the temp path for the service
            suffix = os.path.splitext(uploaded_file.name)[-1] if uploaded_file.name else ''
            tmp_file = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
            for chunk in uploaded_file.chunks():
                tmp_file.write(chunk)
            tmp_file.flush()
            tmp_file.close()
            local_file_path = tmp_file.name
        
        try:
            from ..services import DocumentTranslationService
            service = DocumentTranslationService()
            result = service.process_document_translation(str(translation.id), local_file_path)
        finally:
            # Always clean up the temp file
            if tmp_file and os.path.exists(tmp_file.name):
                os.unlink(tmp_file.name)
        
        translation.refresh_from_db()
        serializer_response = TextTranslationSerializer(translation, context={'request': request})
        
        if result.get('success'):
            return Response(serializer_response.data, status=status.HTTP_200_OK)
        else:
            return Response({
                "success": False,
                "error": result.get('error', 'Translation failed'),
                "translation": serializer_response.data
            }, status=status.HTTP_400_BAD_REQUEST)



@extend_schema(tags=["Speech Translation"])
class SpeechTranslationViewSet(BaseTranslationViewSet):
    queryset = SpeechTranslation.objects.all()
    serializer_class = SpeechTranslationSerializer
    patch_serializer_class = SpeechTranslationTitleSerializer
    parser_classes = (MultiPartParser, FormParser)
    filterset_fields = ['speech_service', 'target_language', 'original_language', 'mode', 'date_created', 'title', 'status']

    @extend_schema(
        request=SpeechShortRequestSerializer,
        responses={201: SpeechTranslationSerializer}
    )
    @action(detail=False, methods=['post'], url_path='base')
    def base(self, request):
        """Short speech translation (STS)"""
        trial_response = check_and_increment_trial(request)
        if trial_response: return trial_response

        serializer = SpeechShortRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        orchestrator = TranslationOrchestrator()
        result = orchestrator.translate_speech(
            user=request.user,
            audio_file=serializer.validated_data.get('audio_file'),
            target_lang=serializer.validated_data['target_language'],
            source_lang=serializer.validated_data.get('source_language', 'auto'),
            mode=TranslationMode.SHORT,
            original_file_url=serializer.validated_data.get('original_file_url'),
            title=request.data.get('title'),
            channel='API' if request_developer_app(request) else 'UI',
        )
        return Response(result, status=status.HTTP_201_CREATED if result.get('success') else status.HTTP_400_BAD_REQUEST)

    # ------------------------------------------------------------------
    # Demo endpoint — unauthenticated, IP-based 3-attempt trial limit
    # ------------------------------------------------------------------
    DEMO_TRIAL_LIMIT = 3

    @extend_schema(
        tags=["Demo"],
        summary="Demo Speech Translation (unauthenticated)",
        description=(
            "Public speech-to-speech translation endpoint for the landing-page demo. "
            "No authentication required. Limited to 3 attempts per IP address, tracked "
            "in the AnonymousTrial table. Returns trial progress in every response."
        ),
        request=SpeechShortRequestSerializer,
        responses={
            200: SpeechTranslationSerializer,
            403: OpenApiResponse(description="Trial limit reached"),
            400: OpenApiResponse(description="Validation error"),
        },
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="demo",
        permission_classes=[],           # AllowAny — no auth required
        parser_classes=(MultiPartParser, FormParser),
    )
    def demo(self, request):
        """
        Dedicated demo endpoint for unauthenticated visitors.

        - Accepts an audio file and language pair.
        - Enforces a hard limit of 3 attempts per IP address.
        - Returns trial_attempts_used and trial_attempts_remaining in the response
          so the frontend can keep its counter in sync.
        - Uses the full TranslationOrchestrator pipeline (same quality as paid).
        """
        LIMIT = self.DEMO_TRIAL_LIMIT
        ip_address = get_client_ip(request)

        # Fetch or create the trial record for this IP
        trial, _ = AnonymousTrial.objects.get_or_create(ip_address=ip_address)

        # Enforce limit BEFORE running translation (don't waste AI credits)
        if trial.attempts >= LIMIT:
            return Response(
                {
                    "error": "TRIAL_LIMIT_REACHED",
                    "message": (
                        "You have used all 3 free demo attempts. "
                        "Create a free account to continue translating."
                    ),
                    "trial_attempts_used": trial.attempts,
                    "trial_attempts_remaining": 0,
                    "trial_limit": LIMIT,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # Validate request data
        serializer = SpeechShortRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": "Invalid request", "details": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Run the full STS pipeline (same as /speech/base/)
        orchestrator = TranslationOrchestrator()
        result = orchestrator.translate_speech(
            user=None,              # anonymous — no user object
            audio_file=serializer.validated_data.get("audio_file"),
            target_lang=serializer.validated_data["target_language"],
            source_lang=serializer.validated_data.get("source_language", "auto"),
            mode=TranslationMode.SHORT,
            original_file_url=serializer.validated_data.get("original_file_url"),
            title="Demo Translation",
        )

        if not result.get("success"):
            # Translation failed — do NOT consume a trial attempt
            return Response(
                {
                    "error": result.get("error", "Translation failed"),
                    "trial_attempts_used": trial.attempts,
                    "trial_attempts_remaining": LIMIT - trial.attempts,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Success — increment the attempt counter
        trial.attempts += 1
        trial.save(update_fields=["attempts", "last_used"])

        attempts_used = trial.attempts
        attempts_remaining = max(0, LIMIT - attempts_used)

        return Response(
            {
                **result,
                "trial_attempts_used": attempts_used,
                "trial_attempts_remaining": attempts_remaining,
                "trial_limit": LIMIT,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        request=SpeechLargeRequestSerializer,
        responses={202: OpenApiResponse(description="Accepted for background processing")}
    )
    @action(detail=False, methods=['post'], url_path='document', parser_classes=(MultiPartParser, FormParser))
    def document(self, request):
        """Large speech translation (STS)"""
        trial_response = check_and_increment_trial(request)
        if trial_response: return trial_response
        webhook_error = webhook_url_error(request)
        if webhook_error: return webhook_error

        serializer = SpeechLargeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        from ..choices import SpeechServiceType
        translation = SpeechTranslation.objects.create(
            user=request.user,
            title=serializer.validated_data.get('title') or f"Speech Document {int(time.time())}",
            original_language=serializer.validated_data.get('source_language', 'auto'),
            target_language=serializer.validated_data['target_language'],
            mode=TranslationMode.LARGE,
            original_audio_url=serializer.validated_data.get('original_file_url'),
            status=TranslationStatus.PENDING,
            speech_service=serializer.validated_data.get('speech_service', SpeechServiceType.STS)
        )
        
        if serializer.validated_data.get('audio_file'):
            from ..cloud_storage import cloud_storage
            if cloud_storage.is_available():
                url = cloud_storage.upload_voice_input_file(
                    file=serializer.validated_data['audio_file'],
                    language=serializer.validated_data.get('source_language', 'auto'),
                    user_id=str(request.user.id if request.user.is_authenticated else 'anonymous')
                )
                if url:
                    translation.original_audio_url = url
                    translation.original_audio.name = None
                    translation.save()
            else:
                translation.original_audio.save(
                    f"large_input_{translation.id}.wav", 
                    serializer.validated_data['audio_file']
                )
        
        _tid = str(translation.id)
        register_webhook(request, translation, 's2s')
        transaction.on_commit(lambda: async_voice_translation_task.delay(_tid))
        
        translation.refresh_from_db()
        serializer_response = SpeechTranslationSerializer(translation, context={'request': request})
        
        return Response({
            "success": True,
            "message": "document processing initiated",
            "translation_id": str(translation.id),
            "translation": serializer_response.data
        }, status=status.HTTP_200_OK)


    @extend_schema(
        request=STTRequestSerializer,
        responses={201: SpeechTranslationSerializer, 202: OpenApiResponse(description="Accepted for background processing")}
    )
    @action(detail=False, methods=['post'], parser_classes=(MultiPartParser, FormParser))
    def stt(self, request):
        """
        Speech to Text Translation
        """
        trial_response = check_and_increment_trial(request)
        if trial_response: return trial_response
        webhook_error = webhook_url_error(request)
        if webhook_error: return webhook_error

        serializer = STTRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        mode = serializer.validated_data.get('mode', TranslationMode.SHORT)
        
        if mode == TranslationMode.SHORT:
            orchestrator = TranslationOrchestrator()
            
            # Use source/target or fall back to legacy 'language'
            source_lang = serializer.validated_data.get('source_language') or serializer.validated_data.get('language', 'auto')
            target_lang = serializer.validated_data.get('target_language') or serializer.validated_data.get('language', 'auto')
            
            result = orchestrator.speech_to_text(
                user=request.user,
                audio_file=serializer.validated_data.get('audio_file'),
                source_language=source_lang,
                target_language=target_lang,
                mode=TranslationMode.SHORT,
                session_id=serializer.validated_data.get('session_id'),
                original_file_url=serializer.validated_data.get('original_file_url'),
                title=request.data.get('title'),
                channel='API' if request_developer_app(request) else 'UI',
            )
            return Response(result, status=status.HTTP_201_CREATED if result.get('success') else status.HTTP_400_BAD_REQUEST)
        else:
            # LARGE mode - Async
            source_lang = serializer.validated_data.get('source_language') or serializer.validated_data.get('language', 'auto')
            target_lang = serializer.validated_data.get('target_language') or serializer.validated_data.get('language', 'auto')
            
            translation = SpeechTranslation.objects.create(
                user=request.user,
                title=request.data.get('title') or f"STT Large {int(time.time())}",
                original_language=source_lang,
                target_language=target_lang,
                mode=TranslationMode.LARGE,
                session_id=serializer.validated_data.get('session_id'),
                original_audio_url=serializer.validated_data.get('original_file_url'),
                status=TranslationStatus.PENDING,
                speech_service=SpeechServiceType.STT
            )
            
            if serializer.validated_data.get('audio_file'):
                from ..cloud_storage import cloud_storage
                if cloud_storage.is_available():
                    url = cloud_storage.upload_voice_input_file(
                        file=serializer.validated_data['audio_file'],
                        language=serializer.validated_data.get('source_language', 'auto'),
                        user_id=str(request.user.id if request.user.is_authenticated else 'anonymous')
                    )
                    if url:
                        translation.original_audio_url = url
                        translation.original_audio.name = None
                        translation.save()
                else:
                    translation.original_audio.save(
                        f"stt_large_input_{translation.id}.wav", 
                        serializer.validated_data['audio_file']
                    )
            
            _stt_kwargs = dict(
                user_id=request.user.id,
                audio_file_path=None,  # It's in the translation record
                translation_id=str(translation.id),
                source_language=translation.original_language,
                target_language=translation.target_language,
                mode=TranslationMode.LARGE,
                session_id=translation.session_id,
                original_file_url=translation.original_audio_url
            )
            register_webhook(request, translation, 's2t')
            transaction.on_commit(lambda: async_stt_task.delay(**_stt_kwargs))
            
            translation.refresh_from_db()
            serializer_response = SpeechTranslationSerializer(translation, context={'request': request})
            
            return Response({
                "success": True,
                "message": "document processing initiated",
                "translation_id": str(translation.id),
                "translation": serializer_response.data
            }, status=status.HTTP_200_OK)

    @extend_schema(
        request=TTSRequestSerializer,
        responses={201: SpeechTranslationSerializer, 202: OpenApiResponse(description="Accepted for background processing")}
    )
    @action(detail=False, methods=['post'], parser_classes=(JSONParser, MultiPartParser, FormParser))
    def tts(self, request):
        """
        Text to Speech Translation
        """
        trial_response = check_and_increment_trial(request)
        if trial_response: return trial_response
        webhook_error = webhook_url_error(request)
        if webhook_error: return webhook_error

        serializer = TTSRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        mode = serializer.validated_data.get('mode', TranslationMode.SHORT)
        
        if mode == TranslationMode.SHORT:
            orchestrator = TranslationOrchestrator()
            
            source_lang = serializer.validated_data.get('source_language') or serializer.validated_data.get('language', 'en')
            target_lang = serializer.validated_data.get('target_language') or serializer.validated_data.get('language', 'en')
            
            result = orchestrator.text_to_speech(
                user=request.user,
                text=serializer.validated_data['text'],
                source_language=source_lang,
                target_language=target_lang,
                voice=serializer.validated_data.get('voice'),
                mode=TranslationMode.SHORT,
                session_id=serializer.validated_data.get('session_id'),
                title=request.data.get('title'),
                channel='API' if request_developer_app(request) else 'UI',
            )
            return Response(result, status=status.HTTP_201_CREATED if result.get('success') else status.HTTP_400_BAD_REQUEST)
        else:
            # LARGE mode - Async
            source_lang = serializer.validated_data.get('source_language') or serializer.validated_data.get('language', 'en')
            target_lang = serializer.validated_data.get('target_language') or serializer.validated_data.get('language', 'en')
            
            translation = SpeechTranslation.objects.create(
                user=request.user,
                title=request.data.get('title') or f"TTS Large {int(time.time())}",
                original_text=serializer.validated_data['text'],
                original_language=source_lang,
                target_language=target_lang,
                mode=TranslationMode.LARGE,
                session_id=serializer.validated_data.get('session_id'),
                status=TranslationStatus.PENDING,
                speech_service=SpeechServiceType.TTS
            )
            
            _tts_kwargs = dict(
                user_id=request.user.id,
                text=translation.original_text,
                source_language=translation.original_language,
                target_language=translation.target_language,
                translation_id=str(translation.id),
                voice=serializer.validated_data.get('voice'),
                mode=TranslationMode.LARGE,
                session_id=translation.session_id
            )
            register_webhook(request, translation, 't2s')
            transaction.on_commit(lambda: async_tts_task.delay(**_tts_kwargs))
            
            translation.refresh_from_db()
            serializer_response = SpeechTranslationSerializer(translation, context={'request': request})
            
            return Response({
                "success": True,
                "message": "document processing initiated",
                "translation_id": str(translation.id),
                "translation": serializer_response.data
            }, status=status.HTTP_200_OK)



@extend_schema(tags=["Image Translation"])
class ImageTranslationViewSet(mixins.CreateModelMixin, BaseTranslationViewSet):
    # BaseTranslationViewSet scopes list/retrieve/update/delete to the caller's own records.
    # Unlike text, image translation has no anonymous trial: an account is required.
    permission_classes = [permissions.IsAuthenticated, HasTranslationQuota]
    queryset = ImageTranslation.objects.all()
    serializer_class = ImageTranslationSerializer
    patch_serializer_class = ImageTranslationTitleSerializer
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    @extend_schema(
        request=ImageTranslationRequestSerializer,
        responses={201: OpenApiResponse(description="SHORT: translated text read from the image"),
                   202: OpenApiResponse(description="LARGE: started in the background; poll the translation_id"),
                   400: OpenApiResponse(description="Validation or translation error")},
    )
    def create(self, request, *args, **kwargs):
        """Image OCR & Translation. LARGE mode runs in the background and returns 202 at once."""
        serializer = ImageTranslationRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        is_api = request_developer_app(request) is not None
        channel = 'API' if is_api else 'UI'
        mode = data.get('mode') or (TranslationMode.SHORT if is_api else TranslationMode.LARGE)
        generate_image = data.get('generate_image')
        if generate_image is None:
            generate_image = not is_api

        orchestrator = TranslationOrchestrator()
        if mode != TranslationMode.LARGE:
            result = orchestrator.translate_image(
                user=request.user,
                image_file=data['image'],
                target_lang=data['target_language'],
                source_lang=data.get('source_language', 'auto'),
                title=data.get('title') or None,
                channel=channel,
                generate_image=generate_image,
            )
            return Response(result, status=status.HTTP_201_CREATED if result.get('success') else status.HTTP_400_BAD_REQUEST)

        if is_api and (data.get('webhook_url') or '').strip():
            from api_keys.webhooks import WebhookURLError, validate_webhook_url
            try:
                validate_webhook_url(data['webhook_url'].strip())
            except WebhookURLError as e:
                return Response({'success': False, 'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        record, image_data, error = orchestrator.start_image_translation(
            request.user, data['image'],
            target_lang=data['target_language'],
            source_lang=data.get('source_language', 'auto'),
            title=data.get('title') or None,
            channel=channel,
            mode=TranslationMode.LARGE,
            generate_image=generate_image,
        )
        if error:
            return Response({'success': False, 'error': error, 'translation_id': str(record.id)},
                            status=status.HTTP_400_BAD_REQUEST)

        # Hand the bytes to the worker through the shared media volume (as documents do).
        from django.conf import settings
        tmp_dir = os.path.join(settings.MEDIA_ROOT, 'tmp_uploads')
        os.makedirs(tmp_dir, exist_ok=True)
        local_file_path = os.path.join(tmp_dir, f"img_{record.id}")
        with open(local_file_path, 'wb') as f:
            f.write(image_data)

        register_webhook(request, record, 'img')
        _tid, _path = str(record.id), local_file_path
        transaction.on_commit(lambda: async_image_translation_task.delay(_tid, _path))

        record.refresh_from_db()
        return Response({
            'success': True,
            'message': 'image translation started',
            'translation_id': _tid,
            'status': record.status,
            'translation': ImageTranslationSerializer(record, context={'request': request}).data,
        }, status=status.HTTP_202_ACCEPTED)

