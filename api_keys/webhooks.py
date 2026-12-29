"""
Developer webhooks: tell a developer's server when an asynchronous job finishes.

Flow
  1. An API request (X-Client-Id / X-Client-Secret) starts a background job and may pass
     ``webhook_url``. The view calls ``register_job`` which stores a ``WebhookJob``.
  2. When the job's translation record reaches COMPLETED or FAILED, the post_save signal
     (``on_translation_saved``) queues ``deliver_webhook`` once per event.
  3. ``deliver_webhook`` POSTs the signed JSON to the per-request URL and to every active
     endpoint registered for the app, retrying with back-off until a 2xx.

Signature (as documented for developers)
  ``X-Echo-Signature`` = hex HMAC-SHA256 of the raw body, keyed with the app's Client Secret.
"""
import hashlib
import hmac
import ipaddress
import json
import logging
import socket
from typing import Optional
from urllib.parse import urlparse

import requests
from celery import shared_task
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10
MAX_ATTEMPTS = 6  # first try + 5 retries: ~10s, 40s, 160s, 640s, 2560s apart


class WebhookURLError(ValueError):
    pass


def validate_webhook_url(url: str) -> str:
    """Accept only public http(s) URLs, so the server can't be used to reach internal hosts
    (cloud metadata service, localhost, the VPC, ...). Plain http only in DEBUG."""
    url = (url or "").strip()
    parsed = urlparse(url)
    allowed = ("https", "http") if settings.DEBUG else ("https",)
    if parsed.scheme not in allowed:
        raise WebhookURLError("webhook_url must be an https:// URL")
    if not parsed.hostname:
        raise WebhookURLError("webhook_url has no host")
    if getattr(settings, "WEBHOOK_ALLOW_PRIVATE_HOSTS", False):
        return url
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise WebhookURLError("webhook_url host does not resolve")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise WebhookURLError("webhook_url must point to a public internet address")
    return url


def generate_signature(payload: str, secret: str) -> str:
    """Hex HMAC-SHA256 of the raw body, keyed with the Client Secret."""
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def request_developer_app(request):
    """The DeveloperApp behind an API-key request, or None for app/web users."""
    from .models import DeveloperApp

    auth = getattr(request, "auth", None)
    return auth if isinstance(auth, DeveloperApp) else None


def register_job(request, translation, kind: str) -> None:
    """Remember that this API job should notify the developer when it finishes.

    ``kind`` is 't2t' (document), 's2s' (speech), 's2t' (speech to text), 't2s' (text to speech)
    or 'img' (image).
    Raises WebhookURLError for an unsafe ``webhook_url`` so the view can answer 400.
    """
    from .models import WebhookJob

    app = request_developer_app(request)
    if app is None:
        return
    url = (request.data.get("webhook_url") or "").strip()
    if url:
        url = validate_webhook_url(url)
    if not url and not app.webhooks.filter(is_active=True).exists():
        return  # nowhere to send it
    WebhookJob.objects.create(
        developer_app=app, translation_id=str(translation.pk), kind=kind, webhook_url=url
    )


def _event_type(kind: str, ok: bool) -> str:
    family = {"t2t": "document", "img": "image"}.get(kind, "audio")
    return f"{family}.translation.{'completed' if ok else 'failed'}"


def _image_fields(translation) -> dict:
    from translation.orchestrator import TranslationOrchestrator

    info = (translation.metadata or {}).get("translated_image") or {}
    return {
        "source_text": translation.ocr_text or None,
        "translated_image_url": TranslationOrchestrator._translated_image_url(translation),
        "translated_image_status": info.get("status", "none"),
    }


def build_payload(job, translation, ok: bool) -> dict:
    cost = getattr(translation, "billing_cost_deducted", None)
    data = {
        "status": "success" if ok else "failed",
        "document_type": job.kind,
        "source_language": translation.original_language,
        "target_language": translation.target_language,
        "original_file_name": getattr(translation, "title", None),
        "translated_file_url": getattr(translation, "translated_file_url", None)
        or getattr(translation, "translated_audio_url", None),
        "translated_text": getattr(translation, "translated_text", None) or None,
        **(_image_fields(translation) if job.kind == "img" else {}),
        "cost_incurred": float(cost) if cost is not None else None,
    }
    if not ok:
        data["error"] = (translation.error_message or "Translation failed")[:500]
    return {
        "event_type": _event_type(job.kind, ok),
        "job_id": job.translation_id,
        "data": data,
        "created_at": timezone.now().isoformat().replace("+00:00", "Z"),
    }


def on_translation_saved(sender, instance, **kwargs) -> None:
    """post_save hook for TextTranslation / SpeechTranslation."""
    from translation.choices import TranslationStatus

    from .models import WebhookJob

    status = getattr(instance, "status", None)
    if status not in (TranslationStatus.COMPLETED, TranslationStatus.FAILED):
        return
    job = WebhookJob.objects.filter(translation_id=str(instance.pk)).first()
    if job is None:
        return
    ok = status == TranslationStatus.COMPLETED
    event = _event_type(job.kind, ok)
    if job.last_event == event:
        return  # already sent (records are saved more than once)
    WebhookJob.objects.filter(pk=job.pk).update(last_event=event)
    job.last_event = event
    payload = json.dumps(build_payload(job, instance, ok), ensure_ascii=False)
    from django.db import transaction

    transaction.on_commit(lambda: deliver_webhook.delay(job.pk, payload))


def _targets(job) -> list:
    urls = [job.webhook_url] if job.webhook_url else []
    urls += [w.url for w in job.developer_app.webhooks.filter(is_active=True)]
    return list(dict.fromkeys(urls))  # de-duplicate, keep order


@shared_task(bind=True, max_retries=MAX_ATTEMPTS - 1)
def deliver_webhook(self, job_id: int, payload: str, pending: Optional[list] = None) -> dict:
    """POST the signed payload to every target; retry only the ones that failed."""
    from .models import WebhookJob

    job = WebhookJob.objects.select_related("developer_app").get(pk=job_id)
    app = job.developer_app
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Echo-Webhooks/1.0",
        "X-Echo-Signature": generate_signature(payload, app.client_secret),
        "X-Echo-Event": json.loads(payload)["event_type"],
        "X-Echo-Delivery": f"{job.pk}-{self.request.retries}",
    }
    failed, results = [], {}
    for url in pending if pending is not None else _targets(job):
        try:
            validate_webhook_url(url)  # re-check: DNS can change after registration
            r = requests.post(url, data=payload.encode("utf-8"), headers=headers,
                              timeout=TIMEOUT_SECONDS, allow_redirects=False)
            results[url] = r.status_code
            if not 200 <= r.status_code < 300:
                failed.append(url)
        except Exception as e:  # network error, timeout, unsafe URL
            results[url] = f"error: {e}"[:200]
            if not isinstance(e, WebhookURLError):
                failed.append(url)
    WebhookJob.objects.filter(pk=job.pk).update(
        attempts=self.request.retries + 1, last_result=json.dumps(results)[:1000]
    )
    logger.info("Webhook job %s delivery %s: %s", job.pk, self.request.retries + 1, results)
    if failed and self.request.retries < self.max_retries:
        # Pass everything positionally: retry() re-uses the original args otherwise.
        raise self.retry(args=(job_id, payload, failed), kwargs={},
                         countdown=10 * (4 ** self.request.retries))
    return results

