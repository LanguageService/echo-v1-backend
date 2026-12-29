"""Token metering and admin-configurable billing per mode."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from google import genai
from google.genai import types
from rest_framework.test import APITestCase

from billing.metering import UsageMeter, metered, metering, record, split_usage
from billing.models import BillingSettings, ModelRate, PricingConfig, UsageRecord
from billing.services import BillingService
from wallet.models import Wallet

User = get_user_model()
BASE = "/api/v1/admin-panel"


def usage(prompt=0, out=0, audio_in=0, audio_out=0, thoughts=None):
    """A Gemini usage_metadata as the real SDK returns it."""
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt,
        candidates_token_count=out,
        thoughts_token_count=thoughts,
        total_token_count=prompt + out + (thoughts or 0),
        prompt_tokens_details=[
            types.ModalityTokenCount(modality=types.MediaModality.TEXT, token_count=prompt - audio_in),
            types.ModalityTokenCount(modality=types.MediaModality.AUDIO, token_count=audio_in),
        ],
        candidates_tokens_details=[
            types.ModalityTokenCount(modality=types.MediaModality.AUDIO, token_count=audio_out),
        ] if audio_out else None,
    )


def customer(email, balance="10"):
    user = User.objects.create_user(email=email, password="pw-12345")
    wallet = Wallet.fetch_for_user(user)
    wallet.balance = Decimal(balance)
    wallet.save()
    return user


def flash_rate():
    rate, _ = ModelRate.objects.update_or_create(model_name="gemini-2.5-flash", defaults={
        "input_per_million": Decimal("0.30"), "input_audio_per_million": Decimal("1.00"),
        "output_per_million": Decimal("2.50"), "output_audio_per_million": Decimal("0")})
    return rate


class SplitUsageTests(TestCase):
    def test_tokens_are_split_by_kind(self):
        got = split_usage(usage(prompt=1000, audio_in=400, out=300, thoughts=50))
        self.assertEqual(got, {"input_tokens": 600, "input_audio_tokens": 400,
                               "output_tokens": 350, "output_audio_tokens": 0})

    def test_audio_output(self):
        got = split_usage(usage(prompt=20, out=900, audio_out=900))
        self.assertEqual((got["output_tokens"], got["output_audio_tokens"]), (0, 900))

    def test_mocked_responses_count_as_nothing(self):
        from unittest.mock import MagicMock
        self.assertEqual(sum(split_usage(MagicMock()).values()), 0)
        self.assertEqual(sum(split_usage(None).values()), 0)


class MeterTests(TestCase):
    def test_cost_uses_the_longest_matching_model_rate(self):
        flash_rate()
        ModelRate.objects.update_or_create(model_name="gemini-2.5-flash-lite", defaults={
            "input_per_million": Decimal("0.10"), "output_per_million": Decimal("0.40")})
        meter = UsageMeter()
        meter.add("models/gemini-2.5-flash-preview-09-2025", usage(prompt=1_000_000, out=1_000_000))
        meter.add("gemini-2.5-flash-lite", usage(prompt=1_000_000, out=0))
        cost, priced, unpriced = meter.cost_usd()
        self.assertEqual(cost, Decimal("0.30") + Decimal("2.50") + Decimal("0.10"))
        self.assertTrue(priced)
        self.assertEqual(unpriced, [])

    def test_unknown_model_is_reported(self):
        meter = UsageMeter()
        meter.add("some-new-model", usage(prompt=10, out=10))
        cost, priced, unpriced = meter.cost_usd(rates=[])
        self.assertEqual((cost, priced, unpriced), (Decimal("0"), False, ["some-new-model"]))

    def test_nested_meters_and_thread_pools_all_receive_usage(self):
        with metering() as outer:
            with metering() as inner:
                with ThreadPoolExecutor(max_workers=3) as pool:
                    list(pool.map(lambda _: record("gemini-2.5-flash", usage(prompt=10, out=5)), range(3)))
            record("gemini-2.5-flash", usage(prompt=1, out=1))
        self.assertEqual(inner.total_tokens, 45)
        self.assertEqual(outer.total_tokens, 47)
        record("gemini-2.5-flash", usage(prompt=1, out=1))  # no meter open: ignored
        self.assertEqual(outer.total_tokens, 47)

    def test_real_genai_client_calls_are_metered(self):
        reply = types.GenerateContentResponse(
            candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text="Bawo")]))],
            usage_metadata=usage(prompt=120, out=30),
        )
        client = genai.Client(api_key="test-key")
        with patch("google.genai.models.Models._generate_content", return_value=reply):
            with metering() as meter:
                client.models.generate_content(model="gemini-2.5-flash", contents="Hello")
        self.assertEqual(meter.totals()["input_tokens"], 120)
        self.assertEqual(meter.totals()["output_tokens"], 30)
        self.assertEqual(meter.models, ["gemini-2.5-flash"])


class TokenBillingTests(TestCase):
    def setUp(self):
        flash_rate()
        BillingSettings.objects.all().delete()
        BillingSettings.objects.create(credits_per_usd=Decimal("10"))
        self.ui = PricingConfig.objects.update_or_create(channel="UI", translation_type="TTT", defaults={
            "unit_name": "request", "cost_per_unit": Decimal("0.5"), "billing_method": "TOKEN",
            "markup": Decimal("2"), "minimum_charge": Decimal("0")})[0]
        self.user = customer("ada@example.com", "10")

    def meter(self, prompt=100_000, out=100_000, model="gemini-2.5-flash"):
        meter = UsageMeter()
        meter.add(model, usage(prompt=prompt, out=out))
        return meter

    def test_token_price_is_cost_times_markup_in_credits(self):
        # cost = 0.1M x $0.30 + 0.1M x $2.50 = $0.28; x2 markup = $0.56; x10 credits/$ = 5.6 credits
        res = BillingService.calculate_and_deduct_cost(self.user, "UI", "TTT", 1, reference="t-1", meter=self.meter())
        self.assertEqual((res["success"], res["cost_deducted"], res["method"]), (True, Decimal("5.6"), "TOKEN"))
        self.assertEqual(Wallet.fetch_for_user(self.user).balance, Decimal("4.4"))
        rec = UsageRecord.objects.get(reference="t-1")
        self.assertEqual((rec.total_tokens, rec.provider_cost_usd, rec.charged, rec.billing_method),
                         (200_000, Decimal("0.28"), Decimal("5.6"), "TOKEN"))

    def test_api_channel_is_charged_in_usd(self):
        PricingConfig.objects.update_or_create(channel="API", translation_type="TTT", defaults={
            "unit_name": "request", "cost_per_unit": Decimal("0.01"), "billing_method": "TOKEN",
            "markup": Decimal("1.5")})
        res = BillingService.calculate_and_deduct_cost(self.user, "API", "TTT", 1, meter=self.meter())
        self.assertEqual((res["cost_deducted"], res["currency"]), (Decimal("0.42"), "USD"))

    def test_minimum_charge(self):
        self.ui.minimum_charge = Decimal("0.05")
        self.ui.save()
        res = BillingService.calculate_and_deduct_cost(self.user, "UI", "TTT", 1, meter=self.meter(prompt=10, out=10))
        self.assertEqual(res["cost_deducted"], Decimal("0.05"))

    def test_falls_back_to_unit_price_without_usage_or_rate(self):
        res = BillingService.calculate_and_deduct_cost(self.user, "UI", "TTT", 2, meter=UsageMeter())
        self.assertEqual((res["cost_deducted"], res["method"]), (Decimal("1.0"), "UNIT"))
        res = BillingService.calculate_and_deduct_cost(self.user, "UI", "TTT", 1, meter=self.meter(model="gemini-9-ultra"))
        self.assertEqual((res["cost_deducted"], res["method"]), (Decimal("0.5"), "UNIT"))
        self.assertFalse(UsageRecord.objects.latest("id").priced)

    def test_unit_method_ignores_tokens_but_records_them(self):
        self.ui.billing_method = "UNIT"
        self.ui.save()
        res = BillingService.calculate_and_deduct_cost(self.user, "UI", "TTT", 1, meter=self.meter())
        self.assertEqual(res["cost_deducted"], Decimal("0.5"))
        rec = UsageRecord.objects.latest("id")
        self.assertEqual((rec.total_tokens, rec.provider_cost_usd), (200_000, Decimal("0.28")))

    def test_token_price_above_balance_is_charged_unit_price_is_refused(self):
        poor = customer("poor@example.com", "1")
        res = BillingService.calculate_and_deduct_cost(poor, "UI", "TTT", 1, meter=self.meter())
        self.assertTrue(res["success"])
        self.assertEqual(Wallet.fetch_for_user(poor).balance, Decimal("-4.6"))
        self.ui.billing_method = "UNIT"
        self.ui.cost_per_unit = Decimal("3")
        self.ui.save()
        res = BillingService.calculate_and_deduct_cost(poor, "UI", "TTT", 1, meter=self.meter())
        self.assertFalse(res["success"])

    def test_exempt_staff_usage_is_recorded_free(self):
        boss = customer("boss@example.com")
        boss.user_type = "super_admin"
        boss.save()
        res = BillingService.calculate_and_deduct_cost(boss, "UI", "TTT", 1, meter=self.meter())
        self.assertEqual(res["currency"], "FREE")
        rec = UsageRecord.objects.latest("id")
        self.assertEqual((rec.charged, rec.currency, rec.total_tokens), (Decimal("0"), "FREE", 200_000))

    def test_metered_call_without_billing_still_records_usage(self):
        @metered("TTT")
        def anonymous_demo(user, text, channel="UI"):
            record("gemini-2.5-flash", usage(prompt=50, out=20))

        anonymous_demo(SimpleNamespace(is_authenticated=False), "hi")
        rec = UsageRecord.objects.latest("id")
        self.assertEqual((rec.user, rec.total_tokens, rec.charged, rec.billing_method), (None, 70, Decimal("0"), ""))

    def test_text_translation_end_to_end(self):
        """A real translate_text call is priced by the tokens Gemini reported."""
        from translation.orchestrator import TranslationOrchestrator
        reply = types.GenerateContentResponse(
            candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text="Bawo ni")]))],
            usage_metadata=usage(prompt=1_000_000, out=200_000),
        )
        with patch("google.genai.models.Models._generate_content", return_value=reply):
            result = TranslationOrchestrator().translate_text(self.user, "How are you", "yo", "en")
        self.assertTrue(result["success"], result)
        # $0.30 + 0.2 x $2.50 = $0.80; x2 = $1.60; x10 = 16 credits (balance 10 -> -6)
        rec = UsageRecord.objects.get(reference=result["translation_id"])
        self.assertEqual((rec.translation_type, rec.charged, rec.models_used), ("TTT", Decimal("16"), "gemini-2.5-flash"))
        self.assertEqual(Wallet.fetch_for_user(self.user).balance, Decimal("-6"))


class PricingAdminApiTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="admin@example.com", password="pw-12345")
        self.admin.is_admin = True
        self.admin.save()
        self.operator = User.objects.create_user(email="op@example.com", password="pw-12345")
        self.operator.user_type = "operator"
        self.operator.save()
        self.client.force_authenticate(self.admin)

    def test_overview_lists_every_mode_and_channel(self):
        flash_rate()
        UsageRecord.objects.create(translation_type="IMG", channel="UI", total_tokens=500,
                                   provider_cost_usd=Decimal("0.002"), charged=Decimal("0.05"),
                                   currency="CREDITS", models_used="gemini-2.5-flash, mystery-model")
        r = self.client.get(f"{BASE}/pricing/")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual(len(body["modes"]), 7)  # incl. IMGT (translated image)
        img = next(m for m in body["modes"] if m["type"] == "IMG")
        self.assertEqual(img["channels"]["UI"]["usage"]["tokens"], 500)
        self.assertEqual(body["unpriced_models"], ["mystery-model"])
        self.assertTrue(body["can_edit"])

    def test_admin_switches_a_mode_to_token_billing(self):
        r = self.client.put(f"{BASE}/pricing/modes/", {"channel": "UI", "translation_type": "TTS",
                            "billing_method": "TOKEN", "markup": "3", "minimum_charge": "0.01",
                            "cost_per_unit": "0.02"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        cfg = PricingConfig.objects.get(channel="UI", translation_type="TTS")
        self.assertEqual((cfg.billing_method, cfg.markup, cfg.minimum_charge), ("TOKEN", Decimal("3"), Decimal("0.01")))
        bad = self.client.put(f"{BASE}/pricing/modes/", {"channel": "UI", "translation_type": "TTS",
                              "billing_method": "FREE", "markup": "-1"}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(set(bad.json()), {"billing_method", "markup"})

    def test_settings_and_model_rates(self):
        r = self.client.patch(f"{BASE}/pricing/settings/", {"credits_per_usd": "20"}, format="json")
        self.assertEqual((r.status_code, BillingSettings.get().credits_per_usd), (200, Decimal("20")))
        self.assertEqual(self.client.patch(f"{BASE}/pricing/settings/", {"credits_per_usd": "0"},
                                           format="json").status_code, 400)
        r = self.client.post(f"{BASE}/pricing/models/", {"model_name": "gemini-3.8-flash-tts",
                             "input_per_million": "0.5", "output_audio_per_million": "10"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        rate_id = r.json()["id"]
        self.assertEqual(self.client.post(f"{BASE}/pricing/models/", {"model_name": "GEMINI-3.8-flash-tts"},
                                          format="json").status_code, 400)
        r = self.client.patch(f"{BASE}/pricing/models/{rate_id}/", {"output_audio_per_million": "12"}, format="json")
        self.assertEqual(r.json()["output_audio_per_million"], "12.0000")
        self.assertEqual(self.client.delete(f"{BASE}/pricing/models/{rate_id}/").status_code, 204)

    def test_operators_can_view_but_not_change_pricing(self):
        self.client.force_authenticate(self.operator)
        self.assertEqual(self.client.get(f"{BASE}/pricing/").status_code, 200)
        self.assertFalse(self.client.get(f"{BASE}/pricing/").json()["can_edit"])
        self.assertEqual(self.client.put(f"{BASE}/pricing/modes/", {"channel": "UI", "translation_type": "TTS",
                         "billing_method": "TOKEN"}, format="json").status_code, 403)
        self.assertEqual(self.client.patch(f"{BASE}/pricing/settings/", {"credits_per_usd": "5"},
                                           format="json").status_code, 403)
        self.client.force_authenticate(customer("c@example.com"))
        self.assertEqual(self.client.get(f"{BASE}/pricing/").status_code, 403)

    def test_usage_list_filters(self):
        user = customer("ada@example.com")
        UsageRecord.objects.create(user=user, translation_type="TTT", channel="UI", total_tokens=100,
                                   billing_method="TOKEN", charged=Decimal("1"), currency="CREDITS", reference="abc")
        UsageRecord.objects.create(translation_type="IMG", channel="API", total_tokens=7)
        r = self.client.get(f"{BASE}/usage/", {"type": "TTT"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([row["reference"] for row in r.json()["results"]], ["abc"])
        self.assertEqual(self.client.get(f"{BASE}/usage/", {"method": "none"}).json()["totals"]["tokens"], 7)
        self.assertEqual(self.client.get(f"{BASE}/usage/", {"search": "ada@"}).json()["total"], 1)
        self.assertEqual(self.client.get(f"{BASE}/usage/", {"channel": "XX"}).status_code, 400)
