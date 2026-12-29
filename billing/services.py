from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction

from wallet.models import Wallet
from .metering import current_meter
from .models import BillingSettings, PricingConfig, UsageRecord

BILLING_EXEMPT_USER_TYPES = frozenset({"super_admin", "operator"})
SIX_PLACES = Decimal("0.000001")


def is_billing_exempt(user) -> bool:
    """Staff accounts (super admins and operators) are never charged.

    user_type is stored lowercase (see users.models.User), so compare
    case-insensitively to stay correct for legacy or hand-edited rows.
    """
    return (getattr(user, "user_type", None) or "").lower() in BILLING_EXEMPT_USER_TYPES


def channel_currency(channel) -> str:
    return "USD" if channel == "API" else "CREDITS"


def usd_to_channel(amount_usd: Decimal, channel) -> Decimal:
    """USD -> what the channel is billed in (USD for the API, credits for the app)."""
    if channel == "API":
        return amount_usd
    return amount_usd * BillingSettings.get().credits_per_usd


def price_request(config: PricingConfig, units, meter=None) -> dict:
    """What one request costs under `config`.

    Token billing needs real usage with a rate for every model used; otherwise
    (no AI call metered, or a model without a rate) the unit price applies.
    """
    units = Decimal(str(units or 0))
    provider_cost, priced, unpriced = (Decimal("0"), True, [])
    has_usage = bool(meter and meter.total_tokens)
    if has_usage:
        provider_cost, priced, unpriced = meter.cost_usd()

    if config.billing_method == PricingConfig.BillingMethod.TOKEN and has_usage and priced:
        cost = usd_to_channel(provider_cost * config.markup, config.channel)
        method = PricingConfig.BillingMethod.TOKEN
    else:
        cost = config.cost_per_unit * units
        method = PricingConfig.BillingMethod.UNIT
    if config.minimum_charge and cost < config.minimum_charge:
        cost = config.minimum_charge
    return {
        "cost": cost.quantize(SIX_PLACES, rounding=ROUND_HALF_UP),
        "currency": channel_currency(config.channel),
        "method": method,
        "provider_cost_usd": provider_cost,
        "priced": priced,
        "unpriced_models": unpriced,
    }


class BillingService:
    @staticmethod
    def quote(user, channel, translation_type, units):
        """Up-front price of `units` without charging. None when no price is configured.

        With token billing the real price is only known afterwards; the unit
        price (and the minimum charge) serve as the estimate for the balance check.
        Returns {'cost': Decimal, 'currency': str, 'affordable': bool}.
        """
        if is_billing_exempt(user):
            return {'cost': Decimal('0'), 'currency': 'FREE', 'affordable': True}
        config = PricingConfig.objects.filter(channel=channel, translation_type=translation_type).first()
        if config is None:
            return None
        cost = price_request(config, units)["cost"]
        return {'cost': cost, 'currency': channel_currency(channel),
                'affordable': Wallet.fetch_for_user(user).balance >= cost}

    @staticmethod
    def record_usage(meter, *, user, channel, translation_type, reference="", units=0,
                     charged=Decimal("0"), currency="", method="", priced=None, provider_cost=None):
        """Store what a request used and cost. Marks the meter as recorded."""
        totals = meter.totals() if meter else {}
        if provider_cost is None or priced is None:
            cost, all_priced, _ = meter.cost_usd() if meter and meter.total_tokens else (Decimal("0"), True, [])
            provider_cost = cost if provider_cost is None else provider_cost
            priced = all_priced if priced is None else priced
        record = UsageRecord.objects.create(
            user=user if getattr(user, "is_authenticated", False) else None,
            channel=channel or "UI",
            translation_type=translation_type,
            reference=str(reference or "")[:64],
            billing_method=method,
            models_used=", ".join(meter.models)[:255] if meter else "",
            input_tokens=totals.get("input_tokens", 0),
            input_audio_tokens=totals.get("input_audio_tokens", 0),
            output_tokens=totals.get("output_tokens", 0),
            output_audio_tokens=totals.get("output_audio_tokens", 0),
            total_tokens=totals.get("total_tokens", 0),
            provider_cost_usd=provider_cost,
            priced=priced,
            units=Decimal(str(units or 0)),
            charged=charged,
            currency=currency,
        )
        if meter:
            meter.consumed = True
        return record

    @staticmethod
    def calculate_and_deduct_cost(user, channel, translation_type, units, reference="", meter=None) -> dict:
        """
        Prices a finished translation (by unit or by tokens used, per the mode's
        PricingConfig), deducts it from the wallet and records the usage.
        Returns a dict: {'success': bool, 'cost_deducted': Decimal, 'currency': str, 'error': str}
        """
        meter = meter if meter is not None else current_meter()

        if is_billing_exempt(user):
            BillingService.record_usage(meter, user=user, channel=channel, translation_type=translation_type,
                                        reference=reference, units=units, currency="FREE")
            return {'success': True, 'cost_deducted': Decimal('0'), 'currency': 'FREE', 'error': None}

        config = PricingConfig.objects.filter(channel=channel, translation_type=translation_type).first()
        if config is None:
            BillingService.record_usage(meter, user=user, channel=channel, translation_type=translation_type,
                                        reference=reference, units=units)
            return {'success': False, 'error': f"No pricing config found for {channel} - {translation_type}",
                    'cost_deducted': 0, 'currency': ''}

        price = price_request(config, units, meter)
        cost, currency = price["cost"], price["currency"]

        with transaction.atomic():
            wallet = Wallet.objects.select_for_update().get(pk=Wallet.fetch_for_user(user).pk)
            # A unit price is known up front, so a short balance is refused. A token
            # price is only known after the work is done: it is charged in full even
            # if that takes the balance below zero (the next request is then blocked
            # until a top-up).
            if price["method"] == PricingConfig.BillingMethod.UNIT and wallet.balance < cost:
                BillingService.record_usage(
                    meter, user=user, channel=channel, translation_type=translation_type, reference=reference,
                    units=units, currency=currency, priced=price["priced"], provider_cost=price["provider_cost_usd"])
                return {'success': False, 'error': f"Insufficient wallet balance. Needed: {cost} {currency}",
                        'cost_deducted': 0, 'currency': currency}
            wallet.balance -= cost
            wallet.save(update_fields=["balance"])
            BillingService.record_usage(
                meter, user=user, channel=channel, translation_type=translation_type, reference=reference,
                units=units, charged=cost, currency=currency, method=price["method"],
                priced=price["priced"], provider_cost=price["provider_cost_usd"])

        return {'success': True, 'cost_deducted': cost, 'currency': currency, 'error': None,
                'method': price["method"]}
