"""Queries behind the admin panel: stats, activity and per-user usage.

Every "request" is one translation record. Modes map onto the three translation tables:

    text            TextTranslation   mode=SHORT
    document        TextTranslation   mode=LARGE (PDF, DOCX, EPUB, ...)
    speech          SpeechTranslation speech_service=STS (voice to voice)
    speech_to_text  SpeechTranslation speech_service=STT
    text_to_speech  SpeechTranslation speech_service=TTS
    image           ImageTranslation
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Iterable, Optional

from django.contrib.auth import get_user_model
from django.db.models import Avg, Count, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from api_keys.models import DeveloperApp, WebhookEndpoint, WebhookJob
from translation.choices import SpeechServiceType, TranslationMode, TranslationStatus
from translation.models import ImageTranslation, SpeechTranslation, TextTranslation
from wallet.choices import TransactionFlow, TransactionType
from wallet.models import Transaction, Wallet

User = get_user_model()

MODES = {
    "text": (TextTranslation, Q(mode=TranslationMode.SHORT)),
    "document": (TextTranslation, Q(mode=TranslationMode.LARGE)),
    "speech": (SpeechTranslation, Q(speech_service=SpeechServiceType.STS)),
    "speech_to_text": (SpeechTranslation, Q(speech_service=SpeechServiceType.STT)),
    "text_to_speech": (SpeechTranslation, Q(speech_service=SpeechServiceType.TTS)),
    "image": (ImageTranslation, Q()),
}
MODE_LABELS = {
    "text": "Text", "document": "Document", "speech": "Voice", "speech_to_text": "Speech to text",
    "text_to_speech": "Text to speech", "image": "Image",
}
STATUSES = [s.value for s in TranslationStatus]
MAX_RANGE_DAYS = 731


class FilterError(ValueError):
    """Bad query parameters (shown to the admin as a 400)."""


# ── Date ranges ────────────────────────────────────────────────────────────────

@dataclass
class DateRange:
    start: datetime  # inclusive
    end: datetime    # exclusive
    first_day: date
    last_day: date

    @property
    def days(self) -> int:
        return (self.last_day - self.first_day).days + 1

    def previous(self) -> "DateRange":
        """The range of the same length just before this one (for % change)."""
        return make_range(self.first_day - timedelta(days=self.days), self.first_day - timedelta(days=1))

    def q(self, field: str = "date_created") -> Q:
        return Q(**{f"{field}__gte": self.start, f"{field}__lt": self.end})

    def as_dict(self) -> dict:
        return {"from": self.first_day.isoformat(), "to": self.last_day.isoformat(), "days": self.days}


def make_range(first: date, last: date) -> DateRange:
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(first, time.min), tz)
    end = timezone.make_aware(datetime.combine(last + timedelta(days=1), time.min), tz)
    return DateRange(start, end, first, last)


def parse_range(params, default_days: int = 30) -> DateRange:
    """`from`/`to` as YYYY-MM-DD (both inclusive). Defaults to the last `default_days` days."""
    today = timezone.localdate()

    def parse(name):
        raw = (params.get(name) or "").strip()
        if not raw:
            return None
        try:
            return date.fromisoformat(raw)
        except ValueError:
            raise FilterError(f"'{name}' must be a date like 2026-01-31")

    last = parse("to") or today
    first = parse("from") or (last - timedelta(days=default_days - 1))
    if first > last:
        raise FilterError("'from' must be on or before 'to'")
    if (last - first).days >= MAX_RANGE_DAYS:
        raise FilterError("Date range is limited to 2 years")
    return make_range(first, last)


# ── Translation requests ───────────────────────────────────────────────────────

def mode_queryset(mode: str, rng: Optional[DateRange] = None, user=None, status: str = "",
                  channel: str = ""):
    model, condition = MODES[mode]
    qs = model.objects.filter(condition)
    if rng:
        qs = qs.filter(rng.q())
    if user is not None:
        qs = qs.filter(user=user)
    if status:
        qs = qs.filter(status=status)
    if channel:
        qs = qs.filter(channel=channel)
    return qs


def selected_modes(raw: str) -> list[str]:
    if not raw:
        return list(MODES)
    modes = [m.strip() for m in raw.split(",") if m.strip()]
    unknown = [m for m in modes if m not in MODES]
    if unknown:
        raise FilterError(f"Unknown mode: {', '.join(unknown)}. Use one of {', '.join(MODES)}")
    return modes


def counts_by_mode(rng: Optional[DateRange] = None, user=None) -> dict:
    """{mode: {"total", "completed", "failed", "pending"}} for every mode."""
    out = {}
    for mode in MODES:
        agg = mode_queryset(mode, rng, user).aggregate(
            total=Count("id"),
            completed=Count("id", filter=Q(status=TranslationStatus.COMPLETED)),
            failed=Count("id", filter=Q(status=TranslationStatus.FAILED)),
        )
        agg["pending"] = agg["total"] - agg["completed"] - agg["failed"]
        out[mode] = agg
    return out


def _money(value) -> str:
    return str((value or Decimal("0")).quantize(Decimal("0.0001")))


def usage_charged(rng: Optional[DateRange] = None, user=None) -> dict:
    """Wallet deductions for translations, per currency (CREDITS for the app, USD for the API)."""
    totals: dict[str, Decimal] = {}
    for model in (TextTranslation, SpeechTranslation, ImageTranslation):
        qs = model.objects.filter(billing_cost_deducted__gt=0)
        if rng:
            qs = qs.filter(rng.q())
        if user is not None:
            qs = qs.filter(user=user)
        for row in qs.values("billing_currency_used").annotate(total=Sum("billing_cost_deducted")):
            cur = row["billing_currency_used"] or "CREDITS"
            totals[cur] = totals.get(cur, Decimal("0")) + (row["total"] or 0)
    return {cur: _money(v) for cur, v in sorted(totals.items())}


def request_summary(rng: DateRange) -> dict:
    by_mode = counts_by_mode(rng)
    total = sum(m["total"] for m in by_mode.values())
    completed = sum(m["completed"] for m in by_mode.values())
    failed = sum(m["failed"] for m in by_mode.values())
    by_channel = {"UI": 0, "API": 0}
    avg_times = {}
    for mode in MODES:
        qs = mode_queryset(mode, rng)
        for row in qs.values("channel").annotate(n=Count("id")):
            key = "API" if row["channel"] == "API" else "UI"
            by_channel[key] += row["n"]
        avg = qs.filter(status=TranslationStatus.COMPLETED, total_processing_time__gt=0).aggregate(
            a=Avg("total_processing_time"))["a"]
        avg_times[mode] = round(avg, 2) if avg else None
    finished = completed + failed
    return {
        "total": total,
        "completed": completed,
        "failed": failed,
        "pending": total - finished,
        "success_rate": round(100 * completed / finished, 1) if finished else None,
        "by_mode": by_mode,
        "by_channel": by_channel,
        "avg_processing_seconds": avg_times,
    }


def daily_series(rng: DateRange) -> list[dict]:
    """One row per day: requests (all modes), API requests, failures, signups, top-ups."""
    days = {rng.first_day + timedelta(days=i): {"requests": 0, "api_requests": 0, "failed": 0,
                                                 "signups": 0, "topups": Decimal("0")}
            for i in range(rng.days)}
    for model in (TextTranslation, SpeechTranslation, ImageTranslation):
        rows = (model.objects.filter(rng.q()).annotate(day=TruncDate("date_created"))
                .values("day").annotate(n=Count("id"),
                                        api=Count("id", filter=Q(channel="API")),
                                        failed=Count("id", filter=Q(status=TranslationStatus.FAILED))))
        for row in rows:
            if row["day"] in days:
                days[row["day"]]["requests"] += row["n"]
                days[row["day"]]["api_requests"] += row["api"]
                days[row["day"]]["failed"] += row["failed"]
    for row in (User.objects.filter(rng.q()).annotate(day=TruncDate("date_created"))
                .values("day").annotate(n=Count("id"))):
        if row["day"] in days:
            days[row["day"]]["signups"] += row["n"]
    for row in (topups().filter(rng.q("created")).annotate(day=TruncDate("created"))
                .values("day").annotate(total=Sum("amount"))):
        if row["day"] in days:
            days[row["day"]]["topups"] += row["total"] or 0
    return [{"date": d.isoformat(), **{k: (_money(v) if k == "topups" else v) for k, v in vals.items()}}
            for d, vals in days.items()]


# ── Users ──────────────────────────────────────────────────────────────────────

def active_user_ids(rng: DateRange) -> set:
    ids = set()
    for model in (TextTranslation, SpeechTranslation, ImageTranslation):
        ids.update(model.objects.filter(rng.q(), user__isnull=False).values_list("user_id", flat=True).distinct())
    return ids


def request_totals_for(user_ids: Iterable, rng: Optional[DateRange] = None) -> dict:
    """{user_id: total requests} across all modes."""
    totals: dict = {}
    ids = list(user_ids)
    for model in (TextTranslation, SpeechTranslation, ImageTranslation):
        qs = model.objects.filter(user_id__in=ids)
        if rng:
            qs = qs.filter(rng.q())
        for row in qs.values("user_id").annotate(n=Count("id")):
            totals[row["user_id"]] = totals.get(row["user_id"], 0) + row["n"]
    return totals


def user_summary(rng: DateRange) -> dict:
    users = User.objects.all()
    by_role = {(row["user_type"] or "customer"): row["n"]
               for row in users.values("user_type").annotate(n=Count("id"))}
    return {
        "total": users.count(),
        "new": users.filter(rng.q()).count(),
        "active": len(active_user_ids(rng)),
        "verified": users.filter(is_verified=True).count(),
        "inactive": users.filter(is_active=False).count(),
        "by_role": by_role,
        "admins": users.filter(Q(is_admin=True) | Q(user_type__in=["admin", "super_admin", "operator"])).count(),
    }


def top_users(rng: DateRange, limit: int = 5) -> list[dict]:
    totals = {}
    for model in (TextTranslation, SpeechTranslation, ImageTranslation):
        for row in (model.objects.filter(rng.q(), user__isnull=False)
                    .values("user_id").annotate(n=Count("id"))):
            totals[row["user_id"]] = totals.get(row["user_id"], 0) + row["n"]
    best = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    people = User.objects.in_bulk([uid for uid, _ in best])
    return [{"id": uid, "email": people[uid].email, "name": people[uid].get_full_name(), "requests": n}
            for uid, n in best if uid in people]


# ── API keys, webhooks, billing ────────────────────────────────────────────────

def api_key_summary(rng: DateRange) -> dict:
    apps = DeveloperApp.objects.all()
    api_requests = sum(mode_queryset(m, rng, channel="API").count() for m in MODES)
    return {
        "total": apps.count(),
        "active": apps.filter(is_active=True).count(),
        "new": apps.filter(rng.q("created_at")).count(),
        "developers": apps.values("user_id").distinct().count(),
        "api_requests": api_requests,
    }


def webhook_status(job: WebhookJob) -> str:
    """delivered / failed / pending from the last delivery attempt."""
    if not job.last_result:
        return "pending"
    try:
        results = json.loads(job.last_result)
    except ValueError:
        return "failed"
    ok = [isinstance(code, int) and 200 <= code < 300 for code in results.values()]
    if not ok:
        return "pending"
    return "delivered" if all(ok) else "failed"


def webhook_summary(rng: DateRange) -> dict:
    jobs = list(WebhookJob.objects.filter(rng.q("created_at")).only("last_result"))
    counts = {"delivered": 0, "failed": 0, "pending": 0}
    for job in jobs:
        counts[webhook_status(job)] += 1
    done = counts["delivered"] + counts["failed"]
    endpoints = WebhookEndpoint.objects.all()
    return {
        "endpoints": endpoints.count(),
        "active_endpoints": endpoints.filter(is_active=True).count(),
        "jobs": len(jobs),
        **counts,
        "delivery_rate": round(100 * counts["delivered"] / done, 1) if done else None,
    }


SIGNUP_BONUS_NOTE = "Signup bonus"  # see wallet.models (free credits for new users)


def credits():
    return Transaction.objects.filter(type=TransactionType.TOPUP, flow=TransactionFlow.CREDIT)


def topups():
    """Paid top-ups only: not the free signup bonus and not credits added by an admin."""
    return credits().filter(initiated_by_admin=False).exclude(notes=SIGNUP_BONUS_NOTE)


def credit_source(t: Transaction) -> str:
    if t.type != TransactionType.TOPUP:
        return t.type.lower()
    if t.initiated_by_admin:
        return "admin"
    if t.notes == SIGNUP_BONUS_NOTE:
        return "signup_bonus"
    return "paid"


def billing_summary(rng: DateRange) -> dict:
    paid = topups().filter(rng.q("created"))
    agg = paid.aggregate(total=Sum("amount"), count=Count("id"), payers=Count("wallet__user", distinct=True))
    in_range = credits().filter(rng.q("created"))
    return {
        "topups_total": _money(agg["total"]),
        "topups_count": agg["count"],
        "paying_users": agg["payers"],
        "signup_credits": _money(in_range.filter(notes=SIGNUP_BONUS_NOTE, initiated_by_admin=False)
                                 .aggregate(s=Sum("amount"))["s"]),
        "admin_credits": _money(in_range.filter(initiated_by_admin=True).aggregate(s=Sum("amount"))["s"]),
        "usage_charged": usage_charged(rng),
        "wallet_balance_outstanding": _money(Wallet.objects.aggregate(s=Sum("balance"))["s"]),
    }


def pct_change(current, previous) -> Optional[float]:
    if not previous:
        return None
    return round(100 * (current - previous) / previous, 1)
