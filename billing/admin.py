from django.contrib import admin
from .models import (BillingSettings, CreditConversion, CurrencyRate, ModelRate, PricingConfig,
                     UsageRecord)

@admin.register(PricingConfig)
class PricingConfigAdmin(admin.ModelAdmin):
    list_display = ('channel', 'translation_type', 'billing_method', 'cost_per_unit', 'unit_name', 'markup', 'minimum_charge')
    list_filter = ('channel', 'translation_type', 'billing_method')
    search_fields = ('translation_type', 'channel')

@admin.register(CurrencyRate)
class CurrencyRateAdmin(admin.ModelAdmin):
    list_display = ('currency_code', 'rate_to_usd', 'is_active', 'updated_at')
    list_filter = ('is_active',)
    search_fields = ('currency_code',)

@admin.register(CreditConversion)
class CreditConversionAdmin(admin.ModelAdmin):
    list_display = ('usd_amount', 'credit_amount')


@admin.register(BillingSettings)
class BillingSettingsAdmin(admin.ModelAdmin):
    list_display = ('credits_per_usd', 'updated_at')


@admin.register(ModelRate)
class ModelRateAdmin(admin.ModelAdmin):
    list_display = ('model_name', 'label', 'input_per_million', 'input_audio_per_million',
                    'output_per_million', 'output_audio_per_million', 'is_active')
    list_filter = ('is_active',)
    search_fields = ('model_name', 'label')


@admin.register(UsageRecord)
class UsageRecordAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'translation_type', 'channel', 'user', 'models_used', 'total_tokens',
                    'provider_cost_usd', 'billing_method', 'charged', 'currency')
    list_filter = ('translation_type', 'channel', 'billing_method', 'priced')
    search_fields = ('user__email', 'reference', 'models_used')
    raw_id_fields = ('user',)
    readonly_fields = [f.name for f in UsageRecord._meta.fields]

    def has_add_permission(self, request):
        return False
