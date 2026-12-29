from decimal import Decimal

from django.conf import settings
from django.db import models

class CurrencyRate(models.Model):
    currency_code = models.CharField(max_length=10, unique=True, help_text="e.g., NGN, RWF, EUR")
    rate_to_usd = models.DecimalField(max_digits=14, decimal_places=6, help_text="Amount of this currency that equals 1 USD")
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.currency_code} - {self.rate_to_usd}"

class PricingConfig(models.Model):
    class ChannelChoices(models.TextChoices):
        UI = 'UI', 'User Interface (Credits)'
        API = 'API', 'Developer API (Metered USD)'

    class TranslationType(models.TextChoices):
        SPEECH_TO_SPEECH = 'STS', 'Speech to Speech'
        SPEECH_TO_TEXT = 'STT', 'Speech to Text'
        TEXT_TO_TEXT = 'TTT', 'Text to Text'
        TEXT_TO_SPEECH = 'TTS', 'Text to Speech'
        DOCUMENT = 'DOC', 'Document Translation'
        IMAGE = 'IMG', 'Image Translation'
        IMAGE_RENDER = 'IMGT', 'Translated Image'

    class BillingMethod(models.TextChoices):
        UNIT = 'UNIT', 'Fixed price per unit'
        TOKEN = 'TOKEN', 'Token usage x markup'

    channel = models.CharField(max_length=10, choices=ChannelChoices.choices)
    translation_type = models.CharField(max_length=10, choices=TranslationType.choices)

    # Billing logic
    unit_name = models.CharField(max_length=50, help_text="e.g., minute, million_chars, page")
    cost_per_unit = models.DecimalField(max_digits=14, decimal_places=6, help_text=(
        "If channel is UI, this is in Credits. If API, this is in USD. With token billing this is "
        "the up-front estimate used to check the balance, and the fallback when usage is unknown."))
    billing_method = models.CharField(max_length=10, choices=BillingMethod.choices, default=BillingMethod.UNIT)
    markup = models.DecimalField(max_digits=8, decimal_places=3, default=Decimal('2.000'), help_text=(
        "Token billing: price = AI provider cost (USD) x markup, converted to credits for the UI channel."))
    minimum_charge = models.DecimalField(max_digits=14, decimal_places=6, default=Decimal('0'), help_text=(
        "Smallest amount charged per request (credits for UI, USD for API). 0 = no minimum."))
    updated_at = models.DateTimeField(auto_now=True, null=True)

    class Meta:
        unique_together = ('channel', 'translation_type')

    def __str__(self):
        return f"{self.get_channel_display()} - {self.get_translation_type_display()} - {self.cost_per_unit}/{self.unit_name}"

class CreditConversion(models.Model):
    usd_amount = models.DecimalField(max_digits=10, decimal_places=2, default=1.00)
    credit_amount = models.IntegerField(default=10, help_text="Number of credits given per usd_amount")

    def __str__(self):
        return f"${self.usd_amount} = {self.credit_amount} Credits"


class BillingSettings(models.Model):
    """Single row of global billing values."""
    credits_per_usd = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal('1'), help_text=(
        "Credits a user gets for 1 USD. Wallet top-ups add 1 credit per 1 USD paid, so keep this at 1 "
        "unless top-ups change too. Used to turn token costs (USD) into credits."))
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Billing settings"
        verbose_name_plural = "Billing settings"

    @classmethod
    def get(cls):
        obj = cls.objects.order_by('pk').first()
        return obj or cls.objects.create()

    def __str__(self):
        return f"1 USD = {self.credits_per_usd} credits"


class ModelRate(models.Model):
    """What an AI model costs us, in USD per 1 million tokens."""
    model_name = models.CharField(max_length=100, unique=True, help_text=(
        "Model id, e.g. gemini-2.5-flash. Also matches longer ids that start with it "
        "(gemini-2.5-flash-preview-09-2025); the longest match wins."))
    label = models.CharField(max_length=100, blank=True)
    input_per_million = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal('0'),
                                            help_text="Text, image and video input")
    input_audio_per_million = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal('0'))
    output_per_million = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal('0'),
                                             help_text="Text output, thinking tokens included")
    output_audio_per_million = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal('0'))
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['model_name']

    def __str__(self):
        return self.model_name

    @staticmethod
    def match(model_name, rates):
        """The rate whose model_name is the longest prefix of `model_name`, or None."""
        name = (model_name or '').lower()
        best = None
        for rate in rates:
            key = rate.model_name.lower()
            if name.startswith(key) and (best is None or len(key) > len(best.model_name)):
                best = rate
        return best


class UsageRecord(models.Model):
    """One billed (or tracked) request: the tokens it used, what it cost us and what we charged."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name='usage_records')
    channel = models.CharField(max_length=10, choices=PricingConfig.ChannelChoices.choices, default='UI')
    translation_type = models.CharField(max_length=10, choices=PricingConfig.TranslationType.choices)
    reference = models.CharField(max_length=64, blank=True, db_index=True, help_text="Translation id")
    billing_method = models.CharField(max_length=10, blank=True, help_text="Method actually used: UNIT, TOKEN or blank if not charged")
    models_used = models.CharField(max_length=255, blank=True)
    input_tokens = models.BigIntegerField(default=0)
    input_audio_tokens = models.BigIntegerField(default=0)
    output_tokens = models.BigIntegerField(default=0)
    output_audio_tokens = models.BigIntegerField(default=0)
    total_tokens = models.BigIntegerField(default=0)
    provider_cost_usd = models.DecimalField(max_digits=16, decimal_places=8, default=Decimal('0'))
    priced = models.BooleanField(default=True, help_text="False when a model used has no rate configured")
    units = models.DecimalField(max_digits=14, decimal_places=6, default=Decimal('0'))
    charged = models.DecimalField(max_digits=14, decimal_places=6, default=Decimal('0'))
    currency = models.CharField(max_length=10, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['translation_type', 'created_at'])]

    def __str__(self):
        return f"{self.translation_type} {self.total_tokens} tokens -> {self.charged} {self.currency}"
