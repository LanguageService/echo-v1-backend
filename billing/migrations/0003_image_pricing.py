from decimal import Decimal

from django.db import migrations, models

# Image translation (read the text in a picture and translate it) is billed per image.
# Existing rows are left alone so prices already set in the admin are never overwritten.
IMG_PRICES = [("UI", Decimal("0.01")), ("API", Decimal("0.015"))]


def add_image_prices(apps, schema_editor):
    PricingConfig = apps.get_model("billing", "PricingConfig")
    for channel, cost in IMG_PRICES:
        PricingConfig.objects.get_or_create(
            channel=channel, translation_type="IMG",
            defaults={"cost_per_unit": cost, "unit_name": "image"},
        )


def remove_image_prices(apps, schema_editor):
    PricingConfig = apps.get_model("billing", "PricingConfig")
    PricingConfig.objects.filter(translation_type="IMG").delete()


class Migration(migrations.Migration):
    dependencies = [("billing", "0002_document_pricing")]
    operations = [
        migrations.AlterField(
            model_name="pricingconfig",
            name="translation_type",
            field=models.CharField(
                max_length=10,
                choices=[
                    ("STS", "Speech to Speech"),
                    ("STT", "Speech to Text"),
                    ("TTT", "Text to Text"),
                    ("TTS", "Text to Speech"),
                    ("DOC", "Document Translation"),
                    ("IMG", "Image Translation"),
                ],
            ),
        ),
        migrations.RunPython(add_image_prices, remove_image_prices),
    ]
