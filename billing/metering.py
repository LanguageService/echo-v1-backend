"""Token metering for AI calls.

Every `generate_content` call made through the google-genai client is
recorded (see `install`) into the meters that are open at that moment.
A meter is opened around one translation request with `metering()` or the
`metered(...)` decorator, so the billing step can price what that request
really used.

Meters live in a context variable. Work handed to a thread pool while a
meter is open runs in a copy of the caller's context, so tokens used by
parallel document chunks still reach the request's meter.
"""
import contextvars
import functools
import logging
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal

logger = logging.getLogger(__name__)

TOKEN_FIELDS = ("input_tokens", "input_audio_tokens", "output_tokens", "output_audio_tokens")
MILLION = Decimal("1000000")

_open_meters = contextvars.ContextVar("billing_open_meters", default=())


def _count(value) -> int:
    # Mocked responses in tests carry MagicMocks: only real ints are usage.
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _audio_tokens(details) -> int:
    total = 0
    for item in details or []:
        modality = getattr(item, "modality", None)
        name = str(getattr(modality, "value", modality) or "").upper()
        if name.endswith("AUDIO"):
            total += _count(getattr(item, "token_count", 0))
    return total


def split_usage(usage) -> dict:
    """Gemini `usage_metadata` -> token counts by kind (each kind has its own price)."""
    if usage is None:
        return dict.fromkeys(TOKEN_FIELDS, 0)
    prompt = _count(getattr(usage, "prompt_token_count", 0)) + _count(getattr(usage, "tool_use_prompt_token_count", 0))
    audio_in = min(_audio_tokens(getattr(usage, "prompt_tokens_details", None)), prompt)
    candidates = _count(getattr(usage, "candidates_token_count", 0))
    audio_out = min(_audio_tokens(getattr(usage, "candidates_tokens_details", None)), candidates)
    return {
        "input_tokens": prompt - audio_in,
        "input_audio_tokens": audio_in,
        # Thinking tokens are billed as output.
        "output_tokens": candidates - audio_out + _count(getattr(usage, "thoughts_token_count", 0)),
        "output_audio_tokens": audio_out,
    }


def _model_name(model) -> str:
    name = str(model or "").strip()
    return name[len("models/"):] if name.startswith("models/") else name


class UsageMeter:
    """Token totals for one request, per model. Safe to add to from several threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self.by_model = defaultdict(lambda: dict.fromkeys(TOKEN_FIELDS, 0))
        self.calls = 0
        self.consumed = False  # set once billing has recorded this meter
        # Optional details the billing step or the decorator fills in.
        self.user = None
        self.channel = None
        self.reference = ""

    def add(self, model, usage) -> None:
        counts = split_usage(usage)
        if not any(counts.values()):
            return
        with self._lock:
            row = self.by_model[_model_name(model)]
            for key, value in counts.items():
                row[key] += value
            self.calls += 1

    def totals(self) -> dict:
        with self._lock:
            out = dict.fromkeys(TOKEN_FIELDS, 0)
            for row in self.by_model.values():
                for key in TOKEN_FIELDS:
                    out[key] += row[key]
        out["total_tokens"] = sum(out[k] for k in TOKEN_FIELDS)
        return out

    @property
    def total_tokens(self) -> int:
        return self.totals()["total_tokens"]

    @property
    def models(self) -> list:
        with self._lock:
            return sorted(self.by_model)

    def cost_usd(self, rates=None):
        """(provider cost in USD, every model had a rate, models without a rate)."""
        if rates is None:
            from .models import ModelRate
            rates = list(ModelRate.objects.filter(is_active=True))
        from .models import ModelRate

        total = Decimal("0")
        unpriced = []
        with self._lock:
            items = [(name, dict(row)) for name, row in self.by_model.items()]
        for name, row in items:
            rate = ModelRate.match(name, rates)
            if rate is None:
                unpriced.append(name)
                continue
            total += (
                Decimal(row["input_tokens"]) * rate.input_per_million
                + Decimal(row["input_audio_tokens"]) * rate.input_audio_per_million
                + Decimal(row["output_tokens"]) * rate.output_per_million
                + Decimal(row["output_audio_tokens"]) * rate.output_audio_per_million
            ) / MILLION
        return total, not unpriced, unpriced


def record(model, usage) -> None:
    """Add one AI response's usage to every open meter."""
    meters = _open_meters.get()
    if not meters or usage is None:
        return
    for meter in meters:
        meter.add(model, usage)


def current_meter():
    meters = _open_meters.get()
    return meters[-1] if meters else None


@contextmanager
def metering():
    """Open a meter for the duration of the block. Nested meters also feed the outer ones."""
    meter = UsageMeter()
    token = _open_meters.set(_open_meters.get() + (meter,))
    try:
        yield meter
    finally:
        _open_meters.reset(token)


def _first_user(args, kwargs):
    user = kwargs.get("user")
    if user is None:
        user = next((a for a in args if hasattr(a, "is_authenticated")), None)
    return user if getattr(user, "is_authenticated", False) else None


def metered(translation_type):
    """Meter a whole translation call. Usage not billed inside it is still recorded (charged 0)."""
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with metering() as meter:
                try:
                    return fn(*args, **kwargs)
                finally:
                    if not meter.consumed and meter.total_tokens:
                        try:
                            from .services import BillingService
                            BillingService.record_usage(
                                meter,
                                user=meter.user or _first_user(args[1:], kwargs),
                                channel=meter.channel or kwargs.get("channel") or "UI",
                                translation_type=translation_type,
                                reference=meter.reference,
                            )
                        except Exception:  # never let bookkeeping break a translation
                            logger.exception("Could not record AI usage for %s", translation_type)
        return wrapper
    return decorator


_installed = False
_install_lock = threading.Lock()


def install() -> None:
    """Hook the google-genai client and thread pools. Safe to call more than once."""
    global _installed
    with _install_lock:
        if _installed:
            return
        _installed = True

    try:
        from google.genai import models as genai_models
    except ImportError:  # pragma: no cover - library missing
        logger.warning("google-genai not installed; AI token usage will not be metered")
    else:
        def wrap_sync(original):
            @functools.wraps(original)
            def generate_content(self, *args, **kwargs):
                response = original(self, *args, **kwargs)
                try:
                    record(kwargs.get("model") or (args[0] if args else ""), getattr(response, "usage_metadata", None))
                except Exception:
                    logger.exception("Could not meter AI usage")
                return response
            return generate_content

        def wrap_async(original):
            @functools.wraps(original)
            async def generate_content(self, *args, **kwargs):
                response = await original(self, *args, **kwargs)
                try:
                    record(kwargs.get("model") or (args[0] if args else ""), getattr(response, "usage_metadata", None))
                except Exception:
                    logger.exception("Could not meter AI usage")
                return response
            return generate_content

        genai_models.Models.generate_content = wrap_sync(genai_models.Models.generate_content)
        genai_models.AsyncModels.generate_content = wrap_async(genai_models.AsyncModels.generate_content)

    original_submit = ThreadPoolExecutor.submit

    @functools.wraps(original_submit)
    def submit(self, fn, /, *args, **kwargs):
        # Only when a meter is open: run the task in a copy of this context so
        # its AI calls are counted (asyncio's run_in_executor uses submit too).
        if _open_meters.get():
            ctx = contextvars.copy_context()
            return original_submit(self, ctx.run, fn, *args, **kwargs)
        return original_submit(self, fn, *args, **kwargs)

    ThreadPoolExecutor.submit = submit
