"""Documents and e-books are charged per 1,000 source characters (DOC price)."""
import os
import tempfile
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from billing.models import PricingConfig
from translation.choices import TranslationMode, TranslationStatus
from translation.models import TextTranslation
from translation.services import DocumentTranslationService
from wallet.models import Wallet

User = get_user_model()
TEXT = "Hello world. " * 400  # 5,200 characters -> 5.2 units


def fake_translate(self, blocks, target, source_lang="auto"):
    for b in blocks:
        b["translated_text"] = b["text"].upper()
    return blocks


@patch.object(DocumentTranslationService, "_translate_blocks", fake_translate)
@patch("translation.cloud_storage.cloud_storage.upload_document_output_file", return_value="https://cdn.test/out.txt")
@patch("translation.cloud_storage.cloud_storage.upload_document_input_file", return_value="https://cdn.test/in.txt")
@patch("performance.celery_tasks.send_websocket_update")
class DocumentBillingTests(TestCase):
    def setUp(self):
        PricingConfig.objects.update_or_create(channel="UI", translation_type="DOC",
                                               defaults={"cost_per_unit": Decimal("0.5"), "unit_name": "1k_chars"})
        PricingConfig.objects.update_or_create(channel="API", translation_type="DOC",
                                               defaults={"cost_per_unit": Decimal("1"), "unit_name": "1k_chars"})
        self.user = User.objects.create_user(email="reader@example.com", password="pw-12345")
        self.user.user_type = "customer"
        self.user.save()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def set_balance(self, amount):
        w = Wallet.fetch_for_user(self.user)
        w.balance = Decimal(amount)
        w.save()

    def run_job(self, channel="UI", user=None):
        path = os.path.join(self.dir.name, "book.txt")
        with open(path, "w") as f:
            f.write(TEXT)
        rec = TextTranslation.objects.create(user=user or self.user, original_language="en", target_language="yo",
                                             mode=TranslationMode.LARGE, status=TranslationStatus.PENDING,
                                             channel=channel)
        DocumentTranslationService().process_document_translation(str(rec.id), path)
        rec.refresh_from_db()
        return rec

    def test_charges_per_thousand_characters_on_success(self, *_):
        self.set_balance("10")
        rec = self.run_job()
        self.assertEqual(rec.status, TranslationStatus.COMPLETED)
        self.assertEqual(rec.units_processed, Decimal("5.20"))
        self.assertEqual(rec.billing_cost_deducted, Decimal("2.6"))       # 5.2 x 0.5
        self.assertEqual(rec.billing_currency_used, "CREDITS")
        self.assertEqual(Wallet.fetch_for_user(self.user).balance, Decimal("7.4"))

    def test_api_documents_use_api_price(self, *_):
        self.set_balance("10")
        rec = self.run_job(channel="API")
        self.assertEqual(rec.billing_cost_deducted, Decimal("5.2"))        # 5.2 x 1
        self.assertEqual(rec.billing_currency_used, "USD")

    def test_refused_before_translating_when_balance_too_low(self, *_):
        self.set_balance("1")
        with patch.object(DocumentTranslationService, "_translate_blocks") as translate:
            rec = self.run_job()
        translate.assert_not_called()
        self.assertEqual(rec.status, TranslationStatus.FAILED)
        self.assertIn("Insufficient wallet balance", rec.error_message)
        self.assertEqual(Wallet.fetch_for_user(self.user).balance, Decimal("1"))

    def test_staff_are_not_charged(self, *_):
        self.user.user_type = "super_admin"
        self.user.save()
        self.set_balance("0")
        rec = self.run_job()
        self.assertEqual(rec.status, TranslationStatus.COMPLETED)
        self.assertEqual(rec.billing_cost_deducted, Decimal("0"))
