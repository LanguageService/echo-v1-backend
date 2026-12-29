"""Admin panel: pricing per mode (fixed or token-based), AI model rates and token usage."""
from decimal import Decimal, InvalidOperation

from django.db.models import Count, Q, Sum
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.response import Response

from billing.models import BillingSettings, ModelRate, PricingConfig, UsageRecord

from . import services as s
from .permissions import can_manage
from .views import PAGE_PARAMS, RANGE_PARAMS, PanelView, bad_request, page_info

TYPES = PricingConfig.TranslationType
CHANNELS = PricingConfig.ChannelChoices
METHODS = PricingConfig.BillingMethod
RATE_FIELDS = ("input_per_million", "input_audio_per_million", "output_per_million", "output_audio_per_million")
ZERO = Decimal("0")


def forbidden():
    return Response({"detail": "Only admins can change pricing."}, status=status.HTTP_403_FORBIDDEN)


def money(value, places=6):
    return str((value or ZERO).quantize(Decimal(1).scaleb(-places)))


def parse_decimal(data, name, *, minimum=ZERO, maximum=None, errors):
    """Read a non-negative decimal from the request body into `errors` on failure."""
    if name not in data:
        return None
    try:
        value = Decimal(str(data[name]).strip())
    except (InvalidOperation, ValueError):
        errors[name] = "Must be a number."
        return None
    if not value.is_finite() or value < minimum:
        errors[name] = f"Must be {minimum} or more."
        return None
    if maximum is not None and value > maximum:
        errors[name] = f"Must be {maximum} or less."
        return None
    return value


def config_row(config):
    return {
        "id": config.id,
        "channel": config.channel,
        "currency": "USD" if config.channel == CHANNELS.API else "CREDITS",
        "billing_method": config.billing_method,
        "unit_name": config.unit_name,
        "cost_per_unit": str(config.cost_per_unit),
        "markup": str(config.markup),
        "minimum_charge": str(config.minimum_charge),
        "updated_at": config.updated_at,
    }


def rate_row(rate):
    return {"id": rate.id, "model_name": rate.model_name, "label": rate.label, "is_active": rate.is_active,
            **{f: str(getattr(rate, f)) for f in RATE_FIELDS}, "updated_at": rate.updated_at}


def usage_stats(rng, credits_per_usd):
    """Per mode and channel: requests, tokens, what the AI cost us and what we charged."""
    rows = (UsageRecord.objects.filter(rng.q("created_at"))
            .values("translation_type", "channel")
            .annotate(requests=Count("id"), sum_tokens=Sum("total_tokens"),
                      sum_input=Sum("input_tokens"), sum_input_audio=Sum("input_audio_tokens"),
                      sum_output=Sum("output_tokens"), sum_output_audio=Sum("output_audio_tokens"),
                      sum_cost=Sum("provider_cost_usd"), sum_charged=Sum("charged"),
                      charged_requests=Count("id", filter=Q(charged__gt=0)),
                      unpriced=Count("id", filter=Q(priced=False))))
    out = {}
    for r in rows:
        cost = r["sum_cost"] or ZERO
        charged = r["sum_charged"] or ZERO
        revenue_usd = charged if r["channel"] == CHANNELS.API else (
            charged / credits_per_usd if credits_per_usd else ZERO)
        out[(r["translation_type"], r["channel"])] = {
            "requests": r["requests"], "charged_requests": r["charged_requests"],
            "tokens": r["sum_tokens"] or 0,
            "input_tokens": r["sum_input"] or 0, "input_audio_tokens": r["sum_input_audio"] or 0,
            "output_tokens": r["sum_output"] or 0, "output_audio_tokens": r["sum_output_audio"] or 0,
            "provider_cost_usd": money(cost), "charged": money(charged), "revenue_usd": money(revenue_usd),
            "margin_usd": money(revenue_usd - cost),
            "avg_cost_per_request_usd": money(cost / r["requests"]) if r["requests"] else "0",
            "unpriced_requests": r["unpriced"],
        }
    return out


def unpriced_models(rng):
    """Models seen in usage that have no rate, so token billing falls back to the unit price."""
    rates = list(ModelRate.objects.filter(is_active=True))
    seen = set()
    for names in (UsageRecord.objects.filter(rng.q("created_at"), total_tokens__gt=0)
                  .values_list("models_used", flat=True).distinct()):
        seen.update(n.strip() for n in (names or "").split(",") if n.strip())
    return sorted(n for n in seen if ModelRate.match(n, rates) is None)


class PricingView(PanelView):
    @extend_schema(tags=["Admin panel"], parameters=RANGE_PARAMS)
    def get(self, request):
        """Prices for every mode and channel, model rates, and token usage / cost / margin for the range."""
        rng = s.parse_range(request.query_params)
        settings_row = BillingSettings.get()
        configs = {(c.translation_type, c.channel): c for c in PricingConfig.objects.all()}
        stats = usage_stats(rng, settings_row.credits_per_usd)
        modes = []
        for value, label in TYPES.choices:
            entry = {"type": value, "label": label, "channels": {}}
            for channel in (CHANNELS.UI, CHANNELS.API):
                config = configs.get((value, channel))
                entry["channels"][channel] = {
                    "config": config_row(config) if config else None,
                    "usage": stats.get((value, channel)),
                }
            modes.append(entry)
        return Response({
            "range": rng.as_dict(),
            "can_edit": can_manage(request.user),
            "settings": {"credits_per_usd": str(settings_row.credits_per_usd)},
            "methods": [{"value": v, "label": l} for v, l in METHODS.choices],
            "modes": modes,
            "model_rates": [rate_row(r) for r in ModelRate.objects.all()],
            "unpriced_models": unpriced_models(rng),
        })


class PricingSettingsView(PanelView):
    @extend_schema(tags=["Admin panel"], request={"application/json": {"type": "object", "properties": {
        "credits_per_usd": {"type": "string"}}}})
    def patch(self, request):
        """Change how many credits 1 USD is worth (turns token costs into credits)."""
        if not can_manage(request.user):
            return forbidden()
        errors = {}
        value = parse_decimal(request.data, "credits_per_usd", minimum=Decimal("0.0001"), errors=errors)
        if errors or value is None:
            return Response(errors or {"credits_per_usd": "Required."}, status=status.HTTP_400_BAD_REQUEST)
        row = BillingSettings.get()
        row.credits_per_usd = value
        row.save()
        return Response({"credits_per_usd": str(row.credits_per_usd)})


class PricingConfigView(PanelView):
    @extend_schema(tags=["Admin panel"], request={"application/json": {"type": "object", "properties": {
        "channel": {"type": "string"}, "translation_type": {"type": "string"},
        "billing_method": {"type": "string", "enum": ["UNIT", "TOKEN"]},
        "unit_name": {"type": "string"}, "cost_per_unit": {"type": "string"},
        "markup": {"type": "string"}, "minimum_charge": {"type": "string"}}}})
    def put(self, request):
        """Create or update the price of one mode on one channel (UI credits or API USD)."""
        if not can_manage(request.user):
            return forbidden()
        data = request.data
        channel, kind = data.get("channel"), data.get("translation_type")
        if channel not in CHANNELS.values or kind not in TYPES.values:
            return bad_request("'channel' must be UI or API and 'translation_type' one of "
                               + ", ".join(TYPES.values))
        errors = {}
        method = data.get("billing_method")
        if method is not None and method not in METHODS.values:
            errors["billing_method"] = "Must be UNIT or TOKEN."
        cost = parse_decimal(data, "cost_per_unit", errors=errors)
        markup = parse_decimal(data, "markup", minimum=Decimal("0"), maximum=Decimal("1000"), errors=errors)
        minimum = parse_decimal(data, "minimum_charge", errors=errors)
        unit_name = data.get("unit_name")
        if unit_name is not None and not str(unit_name).strip():
            errors["unit_name"] = "Required."

        config = PricingConfig.objects.filter(channel=channel, translation_type=kind).first()
        if config is None and cost is None:
            errors.setdefault("cost_per_unit", "Required for a new price.")
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        config = config or PricingConfig(channel=channel, translation_type=kind, unit_name="request")
        for field, value in (("billing_method", method), ("cost_per_unit", cost), ("markup", markup),
                             ("minimum_charge", minimum)):
            if value is not None:
                setattr(config, field, value)
        if unit_name is not None:
            config.unit_name = str(unit_name).strip()[:50]
        config.save()
        config.refresh_from_db()
        return Response(config_row(config))


class ModelRatesView(PanelView):
    @extend_schema(tags=["Admin panel"], request={"application/json": {"type": "object"}})
    def post(self, request):
        """Add the token prices of an AI model (USD per 1M tokens)."""
        if not can_manage(request.user):
            return forbidden()
        name = str(request.data.get("model_name") or "").strip()
        if not name:
            return Response({"model_name": "Required."}, status=status.HTTP_400_BAD_REQUEST)
        if ModelRate.objects.filter(model_name__iexact=name).exists():
            return Response({"model_name": "This model already has a rate."}, status=status.HTTP_400_BAD_REQUEST)
        rate = ModelRate(model_name=name[:100])
        return _save_rate(rate, request.data, status.HTTP_201_CREATED)


class ModelRateDetailView(PanelView):
    @extend_schema(tags=["Admin panel"], request={"application/json": {"type": "object"}})
    def patch(self, request, rate_id):
        """Change a model's token prices, label or active flag."""
        if not can_manage(request.user):
            return forbidden()
        rate = ModelRate.objects.filter(pk=rate_id).first()
        if not rate:
            return Response({"detail": "Model rate not found"}, status=status.HTTP_404_NOT_FOUND)
        return _save_rate(rate, request.data, status.HTTP_200_OK)

    @extend_schema(tags=["Admin panel"])
    def delete(self, request, rate_id):
        """Remove a model's rate (token billing for it falls back to the unit price)."""
        if not can_manage(request.user):
            return forbidden()
        deleted, _ = ModelRate.objects.filter(pk=rate_id).delete()
        if not deleted:
            return Response({"detail": "Model rate not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


def _save_rate(rate, data, ok_status):
    errors = {}
    for field in RATE_FIELDS:
        value = parse_decimal(data, field, maximum=Decimal("100000"), errors=errors)
        if value is not None:
            setattr(rate, field, value)
    if "label" in data:
        rate.label = str(data.get("label") or "").strip()[:100]
    if "is_active" in data:
        if not isinstance(data["is_active"], bool):
            errors["is_active"] = "Must be true or false."
        else:
            rate.is_active = data["is_active"]
    if errors:
        return Response(errors, status=status.HTTP_400_BAD_REQUEST)
    rate.save()
    rate.refresh_from_db()
    return Response(rate_row(rate), status=ok_status)


class UsageView(PanelView):
    @extend_schema(tags=["Admin panel"], parameters=RANGE_PARAMS + PAGE_PARAMS + [
        OpenApiParameter("type", str, description="STS, STT, TTT, TTS, DOC or IMG"),
        OpenApiParameter("channel", str, description="UI or API"),
        OpenApiParameter("method", str, description="UNIT, TOKEN or none (not charged)"),
        OpenApiParameter("search", str, description="User email, translation id or model"),
        OpenApiParameter("user_id", int),
    ])
    def get(self, request):
        """Each request's token usage, AI cost and the amount charged."""
        p = request.query_params
        rng = s.parse_range(p)
        qs = UsageRecord.objects.filter(rng.q("created_at")).select_related("user")
        kind = (p.get("type") or "").upper()
        if kind:
            if kind not in TYPES.values:
                return bad_request("Unknown 'type'")
            qs = qs.filter(translation_type=kind)
        channel = (p.get("channel") or "").upper()
        if channel:
            if channel not in CHANNELS.values:
                return bad_request("'channel' must be UI or API")
            qs = qs.filter(channel=channel)
        method = (p.get("method") or "").upper()
        if method:
            if method == "NONE":
                qs = qs.filter(billing_method="")
            elif method in METHODS.values:
                qs = qs.filter(billing_method=method)
            else:
                return bad_request("'method' must be UNIT, TOKEN or none")
        if p.get("user_id"):
            if not str(p["user_id"]).isdigit():
                return bad_request("'user_id' must be a number")
            qs = qs.filter(user_id=int(p["user_id"]))
        search = (p.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(user__email__icontains=search) | Q(reference__icontains=search)
                           | Q(models_used__icontains=search))

        totals = qs.aggregate(requests=Count("id"), tokens=Sum("total_tokens"),
                              cost=Sum("provider_cost_usd"))
        page, size, info = page_info(p, totals["requests"])
        rows = qs.order_by("-created_at")[(page - 1) * size: page * size]
        return Response({
            "range": rng.as_dict(),
            "totals": {"requests": totals["requests"], "tokens": totals["tokens"] or 0,
                       "provider_cost_usd": money(totals["cost"])},
            **info,
            "results": [{
                "id": r.id, "date": r.created_at, "type": r.translation_type, "channel": r.channel,
                "user": ({"id": r.user_id, "email": r.user.email} if r.user else None),
                "reference": r.reference, "models": r.models_used, "billing_method": r.billing_method,
                "input_tokens": r.input_tokens, "input_audio_tokens": r.input_audio_tokens,
                "output_tokens": r.output_tokens, "output_audio_tokens": r.output_audio_tokens,
                "total_tokens": r.total_tokens, "provider_cost_usd": money(r.provider_cost_usd, 8),
                "priced": r.priced, "units": str(r.units), "charged": str(r.charged), "currency": r.currency,
            } for r in rows],
        })
