from decimal import Decimal
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIRequestFactory

from billing.models import PricingConfig
from billing.permissions import HasTranslationQuota
from billing.services import BillingService, is_billing_exempt
from wallet.models import Wallet

User = get_user_model()


class IsBillingExemptTests(TestCase):
    def test_staff_types_are_exempt_in_any_case(self):
        for value in ("super_admin", "operator", "SUPER_ADMIN", "Operator"):
            self.assertTrue(is_billing_exempt(SimpleNamespace(user_type=value)), value)

    def test_other_types_are_not_exempt(self):
        for value in ("customer", "admin", "", None):
            self.assertFalse(is_billing_exempt(SimpleNamespace(user_type=value)), value)


class BillingBypassTests(TestCase):
    def setUp(self):
        PricingConfig.objects.create(
            channel="UI", translation_type="STS", cost_per_unit=Decimal("2")
        )

    def _user(self, user_type, email):
        user = User.objects.create_user(email=email, password="pw-12345")
        user.user_type = user_type
        user.save()
        return user

    def test_super_admin_and_operator_are_not_charged(self):
        for user_type in (User.SUPER_ADMIN, User.OPERATOR):
            user = self._user(user_type, f"{user_type}@example.com")
            before = Wallet.fetch_for_user(user).balance
            result = BillingService.calculate_and_deduct_cost(user, "UI", "STS", 3)
            self.assertTrue(result["success"])
            self.assertEqual(result["cost_deducted"], Decimal("0"))
            self.assertEqual(result["currency"], "FREE")
            self.assertEqual(Wallet.fetch_for_user(user).balance, before)

    def test_customer_is_still_charged(self):
        user = self._user(User.CUSTOMER, "customer@example.com")
        wallet = Wallet.fetch_for_user(user)
        wallet.balance = Decimal("10")
        wallet.save()
        result = BillingService.calculate_and_deduct_cost(user, "UI", "STS", 3)
        self.assertTrue(result["success"])
        self.assertEqual(result["cost_deducted"], Decimal("6"))
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, Decimal("4"))

    def test_quota_permission_lets_staff_through_with_empty_wallet(self):
        factory = APIRequestFactory()
        perm = HasTranslationQuota()
        for user_type, allowed in (
            (User.SUPER_ADMIN, True),
            (User.OPERATOR, True),
            (User.CUSTOMER, False),
        ):
            request = factory.post("/x")
            request.user = self._user(user_type, f"q-{user_type}@example.com")
            Wallet.fetch_for_user(request.user)  # create it, then empty it
            Wallet.objects.filter(user=request.user).update(balance=Decimal("0"))
            self.assertEqual(perm.has_permission(request, None), allowed, user_type)
