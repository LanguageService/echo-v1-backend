from django.db import transaction
from decimal import Decimal
from wallet.models import Wallet
from .models import PricingConfig

BILLING_EXEMPT_USER_TYPES = frozenset({"super_admin", "operator"})


def is_billing_exempt(user) -> bool:
    """Staff accounts (super admins and operators) are never charged.

    user_type is stored lowercase (see users.models.User), so compare
    case-insensitively to stay correct for legacy or hand-edited rows.
    """
    return (getattr(user, "user_type", None) or "").lower() in BILLING_EXEMPT_USER_TYPES


class BillingService:
    @staticmethod
    def quote(user, channel, translation_type, units):
        """Price of `units` without charging. None when no price is configured.

        Returns {'cost': Decimal, 'currency': str, 'affordable': bool}.
        """
        if is_billing_exempt(user):
            return {'cost': Decimal('0'), 'currency': 'FREE', 'affordable': True}
        config = PricingConfig.objects.filter(channel=channel, translation_type=translation_type).first()
        if config is None:
            return None
        cost = config.cost_per_unit * Decimal(str(units))
        currency = "USD" if channel == "API" else "CREDITS"
        return {'cost': cost, 'currency': currency,
                'affordable': Wallet.fetch_for_user(user).balance >= cost}

    @staticmethod
    @transaction.atomic
    def calculate_and_deduct_cost(user, channel, translation_type, units) -> dict:
        """
        Calculates the cost of a translation and deducts it from the user's wallet.
        Returns a dict: {'success': bool, 'cost_deducted': Decimal, 'currency': str, 'error': str}
        """
        if is_billing_exempt(user):
            return {'success': True, 'cost_deducted': Decimal('0'), 'currency': 'FREE', 'error': None}

        try:
            config = PricingConfig.objects.get(channel=channel, translation_type=translation_type)
        except PricingConfig.DoesNotExist:
            # If no pricing config exists, default to failing to prevent free translations
            # Alternatively, could default to a hardcoded rate.
            return {'success': False, 'error': f"No pricing config found for {channel} - {translation_type}", 'cost_deducted': 0, 'currency': ''}

        cost = config.cost_per_unit * Decimal(str(units))
        currency = "USD" if channel == "API" else "CREDITS"

        wallet = Wallet.fetch_for_user(user)

        if wallet.balance < cost:
            return {'success': False, 'error': f"Insufficient wallet balance. Needed: {cost} {currency}", 'cost_deducted': 0, 'currency': currency}

        wallet.balance -= cost
        wallet.save()

        return {'success': True, 'cost_deducted': cost, 'currency': currency, 'error': None}
