"""Admin panel API: operations overview and user activity.

All endpoints accept `from` / `to` (YYYY-MM-DD, inclusive; default: last 30 days) and are
restricted to admin, super_admin and operator accounts.
"""
import heapq
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Count, Q, Sum
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from api_keys.models import DeveloperApp, WebhookJob
from translation.models import ImageTranslation, SpeechTranslation, TextTranslation
from wallet.models import Transaction, Wallet

from . import services as s
from .permissions import ASSIGNABLE_ROLES, SENIOR_ROLES, IsPanelUser, can_manage, role_of

User = get_user_model()

RANGE_PARAMS = [
    OpenApiParameter("from", str, description="First day, YYYY-MM-DD (default: 29 days before `to`)"),
    OpenApiParameter("to", str, description="Last day, YYYY-MM-DD (default: today)"),
]
PAGE_PARAMS = [OpenApiParameter("page", int), OpenApiParameter("page_size", int, description="Max 100")]


def bad_request(message):
    return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)


def page_info(params, total):
    try:
        page = max(1, int(params.get("page") or 1))
        size = min(100, max(1, int(params.get("page_size") or 25)))
    except ValueError:
        raise s.FilterError("'page' and 'page_size' must be numbers")
    return page, size, {"page": page, "page_size": size, "total": total,
                        "pages": max(1, -(-total // size))}


def flag(params, name):
    raw = (params.get(name) or "").strip().lower()
    if raw in ("", "all"):
        return None
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    raise s.FilterError(f"'{name}' must be true or false")


class PanelView(APIView):
    permission_classes = [IsPanelUser]

    def handle_exception(self, exc):
        if isinstance(exc, s.FilterError):
            return bad_request(str(exc))
        return super().handle_exception(exc)


# ── Overview ───────────────────────────────────────────────────────────────────

class OverviewView(PanelView):
    @extend_schema(tags=["Admin panel"], parameters=RANGE_PARAMS)
    def get(self, request):
        """Key numbers for users, requests, API keys, webhooks and billing, with daily trends."""
        rng = s.parse_range(request.query_params)
        prev = rng.previous()
        requests_now = s.request_summary(rng)
        users_now = s.user_summary(rng)
        billing_now = s.billing_summary(rng)
        prev_requests = sum(m["total"] for m in s.counts_by_mode(prev).values())
        prev_new_users = User.objects.filter(prev.q()).count()
        prev_active = len(s.active_user_ids(prev))
        prev_topups = s.topups().filter(prev.q("created")).aggregate(t=Sum("amount"))["t"] or Decimal("0")
        return Response({
            "range": rng.as_dict(),
            "users": users_now,
            "requests": requests_now,
            "api_keys": s.api_key_summary(rng),
            "webhooks": s.webhook_summary(rng),
            "billing": billing_now,
            "change": {  # % vs the previous period of the same length
                "requests": s.pct_change(requests_now["total"], prev_requests),
                "new_users": s.pct_change(users_now["new"], prev_new_users),
                "active_users": s.pct_change(users_now["active"], prev_active),
                "topups": s.pct_change(Decimal(billing_now["topups_total"]), prev_topups),
            },
            "series": s.daily_series(rng),
            "top_users": s.top_users(rng),
        })


# ── Users ──────────────────────────────────────────────────────────────────────

USER_ORDERING = {
    "newest": "-date_created", "oldest": "date_created",
    "last_login": "-last_login", "email": "email",
}


def user_row(user, requests, balance, api_keys):
    return {
        "id": user.id, "email": user.email, "name": user.get_full_name().strip(),
        "user_type": role_of(user) or "customer", "is_admin": user.is_admin, "is_active": user.is_active,
        "is_verified": user.is_verified, "has_password": user.has_usable_password(),
        "date_created": user.date_created, "last_login": user.last_login,
        "balance": s._money(balance), "requests": requests, "api_keys": api_keys,
    }


class UsersView(PanelView):
    @extend_schema(tags=["Admin panel"], parameters=RANGE_PARAMS + PAGE_PARAMS + [
        OpenApiParameter("search", str, description="Email or name"),
        OpenApiParameter("role", str, description="customer, admin, operator, super_admin, or 'staff' for all three"),
        OpenApiParameter("is_active", bool), OpenApiParameter("is_verified", bool), OpenApiParameter("is_admin", bool),
        OpenApiParameter("joined", str, description="'range' = only users who signed up in the date range"),
        OpenApiParameter("ordering", str, description="newest, oldest, last_login, email, most_requests"),
    ])
    def get(self, request):
        """Users with their request count in the date range, wallet balance and API keys."""
        p = request.query_params
        rng = s.parse_range(p)
        qs = User.objects.all()
        if p.get("search"):
            term = p["search"].strip()
            qs = qs.filter(Q(email__icontains=term) | Q(first_name__icontains=term) | Q(last_name__icontains=term))
        role = (p.get("role") or "").lower()
        if role == "staff":
            qs = qs.filter(Q(is_admin=True) | Q(user_type__in=["admin", "super_admin", "operator"]))
        elif role:
            if role not in ASSIGNABLE_ROLES:
                raise s.FilterError(f"Unknown role '{role}'")
            qs = qs.filter(user_type__iexact=role)
        for name in ("is_active", "is_verified", "is_admin"):
            value = flag(p, name)
            if value is not None:
                qs = qs.filter(**{name: value})
        if p.get("joined") == "range":
            qs = qs.filter(rng.q())

        ordering = p.get("ordering") or "newest"
        if ordering != "most_requests" and ordering not in USER_ORDERING:
            raise s.FilterError(f"Unknown ordering '{ordering}'")
        total = qs.count()
        page, size, meta = page_info(p, total)
        if ordering == "most_requests":
            ids = list(qs.values_list("id", flat=True))
            counts = s.request_totals_for(ids, rng)
            ids.sort(key=lambda i: counts.get(i, 0), reverse=True)
            page_ids = ids[(page - 1) * size: page * size]
            people = qs.in_bulk(page_ids)
            users = [people[i] for i in page_ids]
        else:
            order = USER_ORDERING[ordering]
            users = list(qs.order_by(order if "last_login" not in order else "-last_login", "-date_created")
                         [(page - 1) * size: page * size])
            counts = s.request_totals_for([u.id for u in users], rng)
        ids = [u.id for u in users]
        balances = dict(Wallet.objects.filter(user_id__in=ids).values_list("user_id", "balance"))
        keys = dict(DeveloperApp.objects.filter(user_id__in=ids).values("user_id")
                    .annotate(n=Count("id")).values_list("user_id", "n"))
        return Response({
            "range": rng.as_dict(), **meta,
            "results": [user_row(u, counts.get(u.id, 0), balances.get(u.id), keys.get(u.id, 0)) for u in users],
        })


class UserDetailView(PanelView):
    def get_user(self, user_id):
        return User.objects.filter(pk=user_id).first()

    @extend_schema(tags=["Admin panel"], parameters=RANGE_PARAMS)
    def get(self, request, user_id):
        """One user's profile, requests per mode (in range and all time), billing and API keys."""
        rng = s.parse_range(request.query_params)
        user = self.get_user(user_id)
        if not user:
            return Response({"detail": "User not found"}, status=status.HTTP_404_NOT_FOUND)
        in_range = s.counts_by_mode(rng, user)
        all_time = s.counts_by_mode(None, user)
        wallet = Wallet.objects.filter(user=user).first()
        user_topups = s.topups().filter(wallet__user=user)
        apps = DeveloperApp.objects.filter(user=user).order_by("-created_at")
        recent = RequestsView.rows(list(s.MODES), None, user=user, limit=10)
        last_activity = recent[0]["date_created"] if recent else None
        return Response({
            "range": rng.as_dict(),
            "user": {**user_row(user, sum(m["total"] for m in in_range.values()),
                               wallet.balance if wallet else 0, apps.count()),
                     "phone": getattr(user, "phone", None), "last_activity": last_activity},
            "requests_by_mode": {
                mode: {"label": s.MODE_LABELS[mode], "range": in_range[mode], "all_time": all_time[mode]["total"]}
                for mode in s.MODES
            },
            "requests_total": {"range": sum(m["total"] for m in in_range.values()),
                               "all_time": sum(m["total"] for m in all_time.values())},
            "billing": {
                "balance": s._money(wallet.balance if wallet else 0),
                "usage_charged_range": s.usage_charged(rng, user),
                "usage_charged_all_time": s.usage_charged(None, user),
                "topups_range": s._money(user_topups.filter(rng.q("created")).aggregate(t=Sum("amount"))["t"]),
                "topups_all_time": s._money(user_topups.aggregate(t=Sum("amount"))["t"]),
            },
            "api_keys": [{"id": a.id, "name": a.name, "client_id": a.client_id, "is_active": a.is_active,
                          "created_at": a.created_at, "webhooks": a.webhooks.count()} for a in apps],
            "recent_requests": recent,
        })

    @extend_schema(tags=["Admin panel"], request={"application/json": {"type": "object", "properties": {
        "user_type": {"type": "string", "enum": sorted(ASSIGNABLE_ROLES)}, "is_admin": {"type": "boolean"},
        "is_active": {"type": "boolean"}}}})
    def patch(self, request, user_id):
        """Grant/remove admin panel access (is_admin), change role, or (de)activate the account."""
        actor, target = request.user, self.get_user(user_id)
        if not target:
            return Response({"detail": "User not found"}, status=status.HTTP_404_NOT_FOUND)
        actor_role, target_role = role_of(actor), role_of(target) or "customer"
        if not can_manage(actor):
            return Response({"detail": "Only admins can change users."}, status=status.HTTP_403_FORBIDDEN)
        if target.pk == actor.pk:
            return bad_request("You can't change your own role or status.")
        if target_role == "super_admin" and actor_role != "super_admin":
            return Response({"detail": "Only a super admin can change another super admin."},
                            status=status.HTTP_403_FORBIDDEN)

        changed = []
        if "user_type" in request.data:
            new_role = str(request.data["user_type"]).lower()
            if new_role not in ASSIGNABLE_ROLES:
                return bad_request(f"Role must be one of: {', '.join(sorted(ASSIGNABLE_ROLES))}")
            if (new_role in SENIOR_ROLES or target_role in SENIOR_ROLES) and actor_role != "super_admin":
                return Response({"detail": "Only a super admin can grant or remove the operator or super admin role."},
                                status=status.HTTP_403_FORBIDDEN)
            if new_role != target_role:
                target.user_type = new_role
                changed.append("user_type")
        if "is_admin" in request.data:
            grant = request.data["is_admin"]
            if not isinstance(grant, bool):
                return bad_request("'is_admin' must be true or false")
            if grant != target.is_admin:
                target.is_admin = grant
                changed.append("is_admin")
        if "is_active" in request.data:
            active = request.data["is_active"]
            if not isinstance(active, bool):
                return bad_request("'is_active' must be true or false")
            if active != target.is_active:
                target.is_active = active
                changed.append("is_active")
        if changed:
            target.save(update_fields=changed)
        return Response({"id": target.id, "user_type": role_of(target), "is_admin": target.is_admin,
                         "is_active": target.is_active, "changed": changed})


# ── Requests (all translation activity) ────────────────────────────────────────

def _preview(obj) -> str:
    text = (getattr(obj, "title", None) or getattr(obj, "original_text", None)
            or getattr(obj, "ocr_text", None) or "")
    text = " ".join(str(text).split())
    return text[:90] + ("…" if len(text) > 90 else "")


class RequestsView(PanelView):
    @staticmethod
    def querysets(modes, rng, user=None, status="", channel="", search=""):
        for mode in modes:
            qs = s.mode_queryset(mode, rng, user, status, channel).select_related("user")
            if search:
                qs = qs.filter(Q(user__email__icontains=search) | Q(id__icontains=search))
            yield mode, qs

    @classmethod
    def rows(cls, modes, rng, user=None, status="", channel="", search="", limit=25, offset=0):
        """Newest first across all selected modes (each table is already sorted by date)."""
        def stream(mode, qs):  # binds `mode` now (a bare generator expression would not)
            for obj in qs.order_by("-date_created")[: offset + limit]:
                yield (-obj.date_created.timestamp(), mode, obj)

        streams = [stream(mode, qs) for mode, qs in cls.querysets(modes, rng, user, status, channel, search)]
        merged = heapq.merge(*streams, key=lambda item: item[0])
        out = []
        for i, (_, mode, obj) in enumerate(merged):
            if i < offset:
                continue
            if len(out) >= limit:
                break
            out.append({
                "id": str(obj.id), "mode": mode, "mode_label": s.MODE_LABELS[mode],
                "user_id": obj.user_id, "user_email": obj.user.email if obj.user else None,
                "status": obj.status, "channel": obj.channel or "UI",
                "original_language": obj.original_language, "target_language": obj.target_language,
                "preview": _preview(obj),
                "cost": s._money(obj.billing_cost_deducted), "currency": obj.billing_currency_used,
                "processing_seconds": round(obj.total_processing_time or 0, 2),
                "error_message": obj.error_message, "date_created": obj.date_created,
            })
        return out

    @extend_schema(tags=["Admin panel"], parameters=RANGE_PARAMS + PAGE_PARAMS + [
        OpenApiParameter("mode", str, description="Comma list of: " + ", ".join(s.MODES)),
        OpenApiParameter("status", str, description="PENDING, PROCESSING, COMPLETED, FAILED"),
        OpenApiParameter("channel", str, description="UI or API"),
        OpenApiParameter("search", str, description="User email or request id"),
        OpenApiParameter("user_id", int),
    ])
    def get(self, request):
        """Every translation request across modes, newest first, with counts per mode."""
        p = request.query_params
        rng = s.parse_range(p)
        modes = s.selected_modes(p.get("mode", ""))
        req_status = (p.get("status") or "").upper()
        if req_status and req_status not in s.STATUSES:
            raise s.FilterError(f"Unknown status '{req_status}'")
        channel = (p.get("channel") or "").upper()
        if channel and channel not in ("UI", "API"):
            raise s.FilterError("'channel' must be UI or API")
        user = None
        if p.get("user_id"):
            user = User.objects.filter(pk=p["user_id"]).first()
            if not user:
                raise s.FilterError("Unknown user_id")
        search = (p.get("search") or "").strip()
        counts = {mode: qs.count() for mode, qs in self.querysets(modes, rng, user, req_status, channel, search)}
        total = sum(counts.values())
        page, size, meta = page_info(p, total)
        return Response({
            "range": rng.as_dict(), **meta, "counts_by_mode": counts,
            "results": self.rows(modes, rng, user, req_status, channel, search, limit=size, offset=(page - 1) * size),
        })


# ── API keys ───────────────────────────────────────────────────────────────────

class ApiKeysView(PanelView):
    @extend_schema(tags=["Admin panel"], parameters=RANGE_PARAMS + PAGE_PARAMS + [
        OpenApiParameter("search", str, description="Key name, owner email or client id"),
        OpenApiParameter("is_active", bool),
        OpenApiParameter("created", str, description="'range' = only keys created in the date range"),
    ])
    def get(self, request):
        """Developer API keys with their owner's API requests in the date range."""
        p = request.query_params
        rng = s.parse_range(p)
        qs = DeveloperApp.objects.select_related("user").annotate(webhook_count=Count("webhooks"))
        if p.get("search"):
            term = p["search"].strip()
            qs = qs.filter(Q(name__icontains=term) | Q(user__email__icontains=term) | Q(client_id__icontains=term))
        active = flag(p, "is_active")
        if active is not None:
            qs = qs.filter(is_active=active)
        if p.get("created") == "range":
            qs = qs.filter(rng.q("created_at"))
        total = qs.count()
        page, size, meta = page_info(p, total)
        apps = list(qs.order_by("-created_at")[(page - 1) * size: page * size])
        owner_ids = {a.user_id for a in apps}
        api_counts: dict = {}
        for mode in s.MODES:
            for row in (s.mode_queryset(mode, rng, channel="API").filter(user_id__in=owner_ids)
                        .values("user_id").annotate(n=Count("id"))):
                api_counts[row["user_id"]] = api_counts.get(row["user_id"], 0) + row["n"]
        return Response({
            "range": rng.as_dict(), **meta, "summary": s.api_key_summary(rng),
            "results": [{
                "id": a.id, "name": a.name, "client_id": a.client_id, "is_active": a.is_active,
                "created_at": a.created_at, "owner_id": a.user_id, "owner_email": a.user.email,
                "webhooks": a.webhook_count, "owner_api_requests": api_counts.get(a.user_id, 0),
            } for a in apps],
        })


class ApiKeyDetailView(PanelView):
    @extend_schema(tags=["Admin panel"], request={"application/json": {"type": "object", "properties": {
        "is_active": {"type": "boolean"}}}})
    def patch(self, request, key_id):
        """Revoke (is_active=false) or restore a developer API key."""
        if not can_manage(request.user):
            return Response({"detail": "Only admins can change API keys."}, status=status.HTTP_403_FORBIDDEN)
        app = DeveloperApp.objects.filter(pk=key_id).first()
        if not app:
            return Response({"detail": "API key not found"}, status=status.HTTP_404_NOT_FOUND)
        active = request.data.get("is_active")
        if not isinstance(active, bool):
            return bad_request("'is_active' must be true or false")
        app.is_active = active
        app.save(update_fields=["is_active"])
        return Response({"id": app.id, "is_active": app.is_active})


# ── Webhooks ───────────────────────────────────────────────────────────────────

class WebhooksView(PanelView):
    @extend_schema(tags=["Admin panel"], parameters=RANGE_PARAMS + PAGE_PARAMS + [
        OpenApiParameter("status", str, description="delivered, failed or pending"),
        OpenApiParameter("search", str, description="Key name, owner email, URL or translation id"),
    ])
    def get(self, request):
        """Webhook deliveries (one per finished API job) and their last result."""
        p = request.query_params
        rng = s.parse_range(p)
        wanted = (p.get("status") or "").lower()
        if wanted and wanted not in ("delivered", "failed", "pending"):
            raise s.FilterError("'status' must be delivered, failed or pending")
        qs = WebhookJob.objects.filter(rng.q("created_at")).select_related("developer_app__user")
        if p.get("search"):
            term = p["search"].strip()
            qs = qs.filter(Q(developer_app__name__icontains=term) | Q(developer_app__user__email__icontains=term)
                           | Q(webhook_url__icontains=term) | Q(translation_id__icontains=term))
        jobs = list(qs.order_by("-created_at"))  # status lives in JSON, so filter in Python
        rows = []
        for job in jobs:
            st = s.webhook_status(job)
            if wanted and st != wanted:
                continue
            try:
                import json
                results = json.loads(job.last_result) if job.last_result else {}
            except ValueError:
                results = {"raw": job.last_result}
            rows.append({
                "id": job.id, "status": st, "kind": job.kind, "event": job.last_event,
                "translation_id": job.translation_id, "attempts": job.attempts, "results": results,
                "key_name": job.developer_app.name, "owner_email": job.developer_app.user.email,
                "created_at": job.created_at,
            })
        page, size, meta = page_info(p, len(rows))
        return Response({
            "range": rng.as_dict(), **meta, "summary": s.webhook_summary(rng),
            "results": rows[(page - 1) * size: page * size],
        })


# ── Billing ────────────────────────────────────────────────────────────────────

class BillingView(PanelView):
    @extend_schema(tags=["Admin panel"], parameters=RANGE_PARAMS + PAGE_PARAMS + [
        OpenApiParameter("type", str, description="TOPUP or WITHDRAWAL"),
        OpenApiParameter("flow", str, description="CREDIT or DEBIT"),
        OpenApiParameter("search", str, description="User email"),
        OpenApiParameter("admin_only", bool, description="Only credits added by an admin"),
        OpenApiParameter("source", str, description="paid, signup_bonus or admin"),
    ])
    def get(self, request):
        """Wallet transactions, top-up totals and usage charged per mode."""
        p = request.query_params
        rng = s.parse_range(p)
        qs = Transaction.objects.filter(rng.q("created")).select_related("wallet__user", "created_by")
        if p.get("type"):
            qs = qs.filter(type=p["type"].upper())
        if p.get("flow"):
            qs = qs.filter(flow=p["flow"].upper())
        if p.get("search"):
            qs = qs.filter(wallet__user__email__icontains=p["search"].strip())
        if flag(p, "admin_only"):
            qs = qs.filter(initiated_by_admin=True)
        source = (p.get("source") or "").lower()
        if source == "paid":
            qs = qs.filter(pk__in=s.topups().values("pk"))
        elif source == "signup_bonus":
            qs = qs.filter(notes=s.SIGNUP_BONUS_NOTE, initiated_by_admin=False)
        elif source == "admin":
            qs = qs.filter(initiated_by_admin=True)
        elif source:
            raise s.FilterError("'source' must be paid, signup_bonus or admin")
        total = qs.count()
        page, size, meta = page_info(p, total)
        usage_by_mode = {}
        for mode in s.MODES:
            for row in (s.mode_queryset(mode, rng).filter(billing_cost_deducted__gt=0)
                        .values("billing_currency_used").annotate(total=Sum("billing_cost_deducted"), n=Count("id"))):
                usage_by_mode.setdefault(mode, {})[row["billing_currency_used"] or "CREDITS"] = {
                    "amount": s._money(row["total"]), "requests": row["n"]}
        return Response({
            "range": rng.as_dict(), **meta, "summary": s.billing_summary(rng), "usage_by_mode": usage_by_mode,
            "results": [{
                "id": t.id, "user_id": t.wallet.user_id, "user_email": t.wallet.user.email,
                "type": t.type, "flow": t.flow, "source": s.credit_source(t),
                "amount": s._money(t.amount), "notes": t.notes,
                "initiated_by_admin": t.initiated_by_admin,
                "created_by": t.created_by.email if t.created_by else None, "created": t.created,
            } for t in qs.order_by("-created")[(page - 1) * size: page * size]],
        })
