from decimal import Decimal

from django.db import migrations

# Documents and e-books are billed per 1,000 characters of source text, at the same
# rate as text translation (TTT is priced per million characters). Existing rows are
# left alone so prices already set in the admin are never overwritten.
DOC_PRICES = [("UI", Decimal("0.001")), ("API", Decimal("0.0015"))]


def add_doc_prices(apps, schema_editor):
    PricingConfig = apps.get_model("billing", "PricingConfig")
    for channel, cost in DOC_PRICES:
        PricingConfig.objects.get_or_create(
            channel=channel, translation_type="DOC",
            defaults={"cost_per_unit": cost, "unit_name": "1k_chars"},
        )


def remove_doc_prices(apps, schema_editor):
    PricingConfig = apps.get_model("billing", "PricingConfig")
    PricingConfig.objects.filter(translation_type="DOC", unit_name="1k_chars").delete()


class Migration(migrations.Migration):
    dependencies = [("billing", "0001_initial")]
    operations = [migrations.RunPython(add_doc_prices, remove_doc_prices)]
