from django.apps import AppConfig


class ApiKeysConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'api_keys'

    def ready(self):
        from . import schema  # noqa: F401  registers the OpenAPI auth scheme

        from django.db.models.signals import post_save

        from translation.models import ImageTranslation, SpeechTranslation, TextTranslation

        from .webhooks import on_translation_saved

        for model in (TextTranslation, SpeechTranslation, ImageTranslation):
            post_save.connect(on_translation_saved, sender=model, dispatch_uid=f"webhook-{model.__name__}")
