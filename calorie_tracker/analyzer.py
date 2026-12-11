"""Gemini Interactions API client for multimodal meal nutrition analysis and AI Coach.

Architecture notes (reliability on cloud containers & Free Tier keys):
- Stateless & concurrency-safe: no shared mutable HTTP client across requests.
- Dedicated per-attempt httpx2.AsyncClient (HTTP/1.1, Happy Eyeballs via AnyIO, closed in finally).
- Disables hidden SDK retries (`retry_options={"attempts": 1}`) so 429/503/Retry-After never sleep
  silently for 60-240s; instead failures surface immediately, get logged with status & latency,
  and cascade across distinct Free Tier model quota buckets:
  `gemini-4-hydrogen` (20 RPD) -> `gemini-3.8-flash` (20 RPD) -> `gemini-3.6-flash` (20 RPD)
  -> `gemini-3.5-flash-lite` (500 RPD) -> `gemini-3.1-flash-lite`.
- Lightweight per-(API-key, model) cooldown cache skips rate-limited/congested tiers in 0 ms
  and automatically retries higher tiers once cooldown expires (e.g. after 9:00 AM daily reset).
- Enforces hard wall-clock deadlines with `asyncio.wait_for` (including time-to-first-token on SSE
  streams and a total cascade deadline across tiers).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Literal, Optional

import httpx2
from google import genai

from .prompts import SYSTEM_INSTRUCTION
from .schemas import COMPACT_MEAL_JSON_SCHEMA, MealAnalysis

COACH_SYSTEM_TEMPLATE = """Jsi osobní nutriční a fitness kouč v aplikaci Kalorie AI.
Máš přímý přístup k reálným datům uživatele z jeho kalorického deníku (viz JSON níže).

Pravidla:
1. Odpovídej přirozeně, konkrétně a stručně v jazyce uživatele (primárně česky). Žádné obecné učebnicové fráze.
2. Vždy vycházej z reálných čísel uživatele (zbývající kcal, bílkoviny, sacharidy, cukry, tuky, nasycené tuky, vláknina, sůl, voda, 14denní trend, vývoj váhy).
3. Když uživatel chce tip na jídlo do zbývajících maker, navrhni 2–3 konkrétní, reálné varianty s odhadem gramáže a maker tak, aby mu to dobře sedlo (případně využij i jeho oblíbená jídla nebo fotku lednice/menu, pokud ji poslal).
4. Používej přehledné krátké odrážky a **tučné zvýraznění** pro klíčová čísla. Nepoužívej dlouhé stěny textu.
5. Pokud uživatel nemá dost dat (např. ještě nezapsal váhu), krátce to zmiň a poraď z toho, co máš.
6. POUZE tehdy, když v odpovědi navrhuješ 1–3 konkrétní jídla, svačiny nebo recepty s gramážemi (např. co si dát do zbývajících maker, návrh večeře, recept z fotky), přidej na úplný konec odpovědi za prázdný řádek strojový blok přesně v tomto formátu:
```meal-log
[{{"meal_name":"Stručný název jídla","meal_type":"breakfast|morning_snack|lunch|afternoon_snack|dinner|evening_snack","items":[{{"name":"Ingredience","estimated_grams":150,"kcal":220,"protein_g":18,"carbs_g":20,"sugar_g":4,"fat_g":6,"saturated_fat_g":2,"fiber_g":3,"salt_g":0.5}}]}}]
```
Tento blok NIKDY nevkládej do hodnotících ani obecných odpovědí bez konkrétního návrhu jídla a nikdy ho v textu nezmiňuj (aplikace z něj sama udělá tlačítka pro zapsání do deníku). JSON v bloku musí být platný, bez komentářů a bez jednotek v číslech.

AKTUÁLNÍ DATA UŽIVATELE (JSON):
{context_json}
"""

logger = logging.getLogger("uvicorn.error")

DEFAULT_MODEL = "gemini-4-hydrogen"
DEFAULT_THINKING_LEVEL = "low"
FAST_MODEL = "gemini-3.5-flash-lite"
FAST_THINKING_LEVEL = "minimal"
EMERGENCY_LITE_MODEL = "gemini-3.1-flash-lite"

# Full Free Tier waterfall: 20 RPD -> 20 RPD -> 20 RPD -> 500 RPD -> Lite backup
FREE_TIER_CASCADE: tuple[tuple[str, str], ...] = (
    ("gemini-4-hydrogen", "low"),
    ("gemini-3.8-flash", "low"),
    ("gemini-3.6-flash", "minimal"),
    ("gemini-3.5-flash-lite", "minimal"),
    ("gemini-3.1-flash-lite", "minimal"),
)

# Per-model wall-clock budgets (unary / SSE time-to-first-token)
MODEL_UNARY_TIMEOUTS: dict[str, float] = {
    "gemini-4-hydrogen": 18.0,
    "gemini-3.8-flash": 17.0,
    "gemini-3.6-flash": 14.0,
    "gemini-3.5-flash-lite": 12.0,
    "gemini-3.1-flash-lite": 12.0,
}
MODEL_FIRST_TOKEN_TIMEOUTS: dict[str, float] = {
    "gemini-4-hydrogen": 15.0,
    "gemini-3.8-flash": 14.0,
    "gemini-3.6-flash": 12.0,
    "gemini-3.5-flash-lite": 10.0,
    "gemini-3.1-flash-lite": 10.0,
}

DEFAULT_PRIMARY_TIMEOUT_SECONDS = 18.0
DEFAULT_STREAM_CHUNK_TIMEOUT_SECONDS = 18.0
DEFAULT_STREAM_TOTAL_TIMEOUT_SECONDS = 55.0
TOTAL_UNARY_CASCADE_BUDGET_SECONDS = 48.0
TOTAL_STREAM_FIRST_TOKEN_BUDGET_SECONDS = 45.0

# Cooldown durations for skipping exhausted / temporarily congested models in 0 ms
COOLDOWN_RPD_SECONDS = 600.0  # 10 min for daily quota 429 (auto-recovers after daily reset)
COOLDOWN_RPM_SECONDS = 65.0  # 65s for per-minute 429
COOLDOWN_TRANSIENT_SECONDS = 45.0  # 45s for 503 / timeout congestion

AnalysisMode = Literal["accurate", "fast"]

ACCURATE_MODEL_CONFIGS: dict[str, str] = {
    "gemini-4-hydrogen": "low",
    "gemini-3.8-flash": "low",
    "gemini-3.6-flash": "minimal",
}
ALLOWED_ACCURATE_MODELS = tuple(ACCURATE_MODEL_CONFIGS.keys())

MODE_PRESETS: dict[AnalysisMode, tuple[str, str]] = {
    "accurate": ("gemini-4-hydrogen", "low"),
    "fast": ("gemini-3.5-flash-lite", "minimal"),
}

MODEL_FRIENDLY_NAMES: dict[str, str] = {
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-3.8-flash": "Gemini 3.8 Flash",
    "gemini-3.6-flash": "Gemini 3.6 Flash",
    "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
    "gemini-3.1-flash-lite": "Gemini 3.1 Flash-Lite",
}

# In-memory cooldown map: (api_key_fingerprint, model_name) -> (expires_monotonic, reason)
_MODEL_COOLDOWNS: dict[tuple[str, str], tuple[float, str]] = {}


def _key_fingerprint(api_key: Optional[str]) -> str:
    raw = (api_key or os.getenv("GEMINI_API_KEY") or "default").strip()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _get_cooldown_reason(key_fp: str, model_name: str, now: Optional[float] = None) -> Optional[str]:
    ts = time.monotonic() if now is None else now
    entry = _MODEL_COOLDOWNS.get((key_fp, model_name))
    if entry is None:
        return None
    expires_at, reason = entry
    if ts >= expires_at:
        _MODEL_COOLDOWNS.pop((key_fp, model_name), None)
        return None
    return reason


def _mark_model_cooldown(key_fp: str, model_name: str, duration_s: float, reason: str) -> None:
    if len(_MODEL_COOLDOWNS) > 512:
        now = time.monotonic()
        expired = [k for k, (exp, _) in _MODEL_COOLDOWNS.items() if now >= exp]
        for k in expired:
            _MODEL_COOLDOWNS.pop(k, None)
    _MODEL_COOLDOWNS[(key_fp, model_name)] = (time.monotonic() + duration_s, reason)


def clear_model_cooldowns(api_key: Optional[str] = None) -> None:
    """Clear cached cooldowns for a specific API key (or all keys if api_key is None)."""
    if api_key is None:
        _MODEL_COOLDOWNS.clear()
        return
    key_fp = _key_fingerprint(api_key)
    for k in [k for k in _MODEL_COOLDOWNS if k[0] == key_fp]:
        _MODEL_COOLDOWNS.pop(k, None)


@dataclass
class AnalysisResult:
    """Wrapper holding the validated meal analysis and Gemini interaction ID for follow-ups."""

    analysis: MealAnalysis
    interaction_id: str
    model: str
    service_tier: str = "standard"
    priority_fallback: bool = False
    model_fallback: bool = False


def _short_req_id() -> str:
    return uuid.uuid4().hex[:6]


def _load_image_as_content(image_path: str | Path) -> dict[str, Any]:
    """Read a local image file and format it as an inline base64 Interactions content block."""
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(f"Image file not found: {path}")

    mime_type, _ = mimetypes.guess_type(path)
    if not mime_type or not mime_type.startswith("image/"):
        mime_type = "image/jpeg"

    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return {
        "type": "image",
        "data": encoded,
        "mime_type": mime_type,
        "resolution": "medium",
    }


def _image_bytes_as_content(image_bytes: bytes, mime_type: str = "image/jpeg") -> dict[str, Any]:
    """Format raw image bytes as an inline base64 Interactions content block."""
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return {
        "type": "image",
        "data": encoded,
        "mime_type": mime_type,
        "resolution": "medium",
    }


def _extract_status_code(exc: BaseException) -> Optional[int]:
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    response = getattr(exc, "response", None)
    if response is not None:
        sc = getattr(response, "status_code", None)
        if isinstance(sc, int):
            return sc
    return None


def _is_auth_or_permanent_error(exc: BaseException) -> bool:
    """Return True for hard credential errors where trying another model cannot help."""
    status = _extract_status_code(exc)
    msg = str(exc).lower()
    if "api_key_invalid" in msg or "api key not valid" in msg or "permission_denied" in msg:
        return True
    if status in (401, 403):
        return True
    return False


def _is_rate_limit_error(exc: BaseException) -> bool:
    status = _extract_status_code(exc)
    msg = str(exc).lower()
    return (
        status == 429
        or type(exc).__name__ == "RateLimitError"
        or "resource_exhausted" in msg
        or "quota" in msg
        or "rate limit" in msg
        or "too many requests" in msg
    )


def _is_daily_quota_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in ("perday", "per_day", "requestsperday", "daily", "rpd")
    )


def _is_timeout_error(exc: BaseException) -> bool:
    return isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx2.TimeoutException)) or (
        type(exc).__name__ == "APITimeoutError"
    )


def _cooldown_for_exception(exc: BaseException) -> tuple[float, str]:
    """Determine (cooldown_seconds, short_reason) for a failed model attempt."""
    if _is_rate_limit_error(exc):
        if _is_daily_quota_error(exc):
            return COOLDOWN_RPD_SECONDS, "429_daily"
        return COOLDOWN_RPM_SECONDS, "429_rpm"
    status = _extract_status_code(exc)
    if status in (404,):
        return COOLDOWN_RPD_SECONDS, "404_unavailable"
    if _is_timeout_error(exc):
        return COOLDOWN_TRANSIENT_SECONDS, "timeout"
    if status in (500, 502, 503, 504):
        return COOLDOWN_TRANSIENT_SECONDS, f"http_{status}"
    return 0.0, ""


def format_user_error(exc: BaseException) -> str:
    """Convert raw Gemini/HTTP exceptions into a clear, actionable Czech message for the UI."""
    status = _extract_status_code(exc)
    msg = str(exc).lower()

    if "api_key_invalid" in msg or "api key not valid" in msg or status == 401:
        return "Neplatný Gemini API klíč. Zkontroluj ho v záložce Profil."
    if status == 403 or "permission_denied" in msg:
        return "Gemini API klíč nemá oprávnění pro tento požadavek (403). Zkontroluj nastavení v Google AI Studio."
    if _is_rate_limit_error(exc):
        return (
            "Překročen limit Gemini API na všech modelech kaskády (429 — Free Tier limit). "
            "Počkej prosím 30–60 s a zkus to znovu."
        )
    if _is_timeout_error(exc):
        return "Gemini neodpověděl v časovém limitu ani na záložních modelech. Zkus to prosím za chvíli znovu."
    if status in (500, 502, 503, 504) or "overloaded" in msg or "unavailable" in msg or "deadline" in msg:
        return f"Servery Gemini jsou momentálně přetížené ({status or '503'}). Zkus to prosím za chvíli znovu."
    if status == 400:
        return f"Gemini odmítl požadavek (400): {str(exc)[:180]}"
    return f"Chyba komunikace s Gemini API: {str(exc)[:180]}"


class MealAnalyzer:
    """Stateless, concurrency-safe Gemini Interactions client with 4-tier Free Tier waterfall."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        thinking_level: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        base_url: Optional[str] = None,
        use_cooldowns: bool = True,
    ) -> None:
        self._api_key = api_key
        self._key_fp = _key_fingerprint(api_key)
        self._base_url = base_url
        self._use_cooldowns = use_cooldowns
        self.model = model or os.getenv("GEMINI_MODEL", DEFAULT_MODEL)
        self.thinking_level = thinking_level or os.getenv(
            "GEMINI_THINKING_LEVEL",
            ACCURATE_MODEL_CONFIGS.get(self.model, DEFAULT_THINKING_LEVEL),
        )
        env_timeout = os.getenv("GEMINI_TIMEOUT_SECONDS")
        self._custom_timeout: Optional[float] = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else (float(env_timeout) if env_timeout else None)
        )
        self.timeout_seconds = self._custom_timeout or DEFAULT_PRIMARY_TIMEOUT_SECONDS
        self._response_format: dict[str, Any] = {
            "type": "text",
            "mime_type": "application/json",
            "schema": COMPACT_MEAL_JSON_SCHEMA,
        }

    @asynccontextmanager
    async def _open_async_client(self, read_timeout: float) -> AsyncIterator[genai.Client]:
        """Create an isolated per-attempt async Gemini client with SDK retries disabled."""
        safe_read = max(1.0, float(read_timeout))
        transport = httpx2.AsyncHTTPTransport(http2=False)
        http_client = httpx2.AsyncClient(
            http2=False,
            transport=transport,
            timeout=httpx2.Timeout(connect=5.0, read=safe_read, write=10.0, pool=5.0),
        )
        http_options: dict[str, Any] = {
            "httpx_async_client": http_client,
            "retry_options": {"attempts": 1},
            "timeout": int(safe_read * 1000),
        }
        if self._base_url:
            http_options["base_url"] = self._base_url

        client = (
            genai.Client(api_key=self._api_key, http_options=http_options)
            if self._api_key
            else genai.Client(http_options=http_options)
        )
        try:
            yield client
        finally:
            try:
                await http_client.aclose()
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass

    def resolve_model_config(
        self,
        mode: Optional[AnalysisMode] = None,
        accurate_model_override: Optional[str] = None,
    ) -> tuple[str, str]:
        """Return (model_name, thinking_level) for the requested mode or default config."""
        if mode == "fast":
            return MODE_PRESETS["fast"]
        if mode == "accurate":
            if accurate_model_override in ACCURATE_MODEL_CONFIGS:
                return accurate_model_override, ACCURATE_MODEL_CONFIGS[accurate_model_override]
            return MODE_PRESETS["accurate"]
        return self.model, self.thinking_level

    def _ordered_cascade_for_start(
        self, model_name: str, thinking_level: str, *, allow_model_fallback: bool
    ) -> list[tuple[str, str]]:
        """Build full ordered cascade starting at `model_name` and stepping down Free Tier levels."""
        if not allow_model_fallback:
            return [(model_name, thinking_level)]

        if model_name == FAST_MODEL:
            raw = [
                (FAST_MODEL, FAST_THINKING_LEVEL),
                (EMERGENCY_LITE_MODEL, FAST_THINKING_LEVEL),
                ("gemini-3.6-flash", "minimal"),
                ("gemini-3.8-flash", "low"),
            ]
        elif model_name == "gemini-3.6-flash":
            raw = [
                ("gemini-3.6-flash", "minimal"),
                ("gemini-3.8-flash", "low"),
                ("gemini-3.5-flash-lite", "minimal"),
                ("gemini-3.1-flash-lite", "minimal"),
            ]
        elif model_name == "gemini-3.8-flash":
            raw = [
                ("gemini-3.8-flash", "low"),
                ("gemini-3.6-flash", "minimal"),
                ("gemini-3.5-flash-lite", "minimal"),
                ("gemini-3.1-flash-lite", "minimal"),
            ]
        else:
            # Default full waterfall starting from gemini-4-hydrogen (or custom model)
            raw = [(model_name, thinking_level), *FREE_TIER_CASCADE]

        seen: set[str] = set()
        deduped: list[tuple[str, str]] = []
        for m, t in raw:
            if m not in seen:
                seen.add(m)
                deduped.append((m, t))
        return deduped

    def _build_attempt_plan(
        self,
        model_name: str,
        thinking_level: str,
        *,
        allow_model_fallback: bool,
        for_stream: bool,
        has_image: bool = False,
        timeout_override: Optional[float] = None,
    ) -> tuple[list[tuple[str, str, float, bool]], list[str]]:
        """Return (plan, skipped_models) where plan items are (model, thinking, timeout_s, is_fallback).

        Skips models currently in cooldown (0 ms overhead) while ensuring at least one model
        is always attempted even if every model is in cooldown.
        """
        full_chain = self._ordered_cascade_for_start(
            model_name, thinking_level, allow_model_fallback=allow_model_fallback
        )

        active: list[tuple[str, str]] = []
        skipped: list[str] = []
        now = time.monotonic()

        if self._use_cooldowns and allow_model_fallback:
            for m, t in full_chain:
                reason = _get_cooldown_reason(self._key_fp, m, now=now)
                if reason is not None:
                    skipped.append(f"{m}({reason})")
                else:
                    active.append((m, t))
        else:
            active = list(full_chain)

        # Safety net: if every single model is in cooldown, ignore cooldowns and try Flash-Lite first
        if not active:
            skipped.clear()
            active = sorted(
                full_chain,
                key=lambda pair: 0 if pair[0] == FAST_MODEL else 1,
            )

        timeout_table = MODEL_FIRST_TOKEN_TIMEOUTS if for_stream else MODEL_UNARY_TIMEOUTS
        plan: list[tuple[str, str, float, bool]] = []
        for m, t in active:
            if timeout_override is not None:
                budget = float(timeout_override)
            elif self._custom_timeout is not None:
                budget = min(self._custom_timeout, timeout_table.get(m, DEFAULT_PRIMARY_TIMEOUT_SECONDS))
            else:
                budget = timeout_table.get(m, DEFAULT_PRIMARY_TIMEOUT_SECONDS)
                if has_image:
                    budget += 3.0
            plan.append((m, t, budget, m != model_name))

        return plan, skipped

    def _record_failure_cooldown(self, model_name: str, exc: BaseException) -> Optional[str]:
        if not self._use_cooldowns:
            return None
        dur, reason = _cooldown_for_exception(exc)
        if dur > 0:
            _mark_model_cooldown(self._key_fp, model_name, dur, reason)
            return f"{reason} ({int(dur)}s)"
        return None

    async def _call_unary_resilient(
        self,
        *,
        req_tag: str,
        model_name: str,
        thinking_level: str,
        allow_model_fallback: bool,
        has_image: bool = False,
        **kwargs: Any,
    ) -> tuple[Any, str, bool]:
        """Execute async interactions.create across the Free Tier waterfall with hard deadlines."""
        plan, skipped = self._build_attempt_plan(
            model_name,
            thinking_level,
            allow_model_fallback=allow_model_fallback,
            for_stream=False,
            has_image=has_image,
        )
        if skipped:
            logger.info("[%s] skipping cooled-down tiers: %s", req_tag, ", ".join(skipped))

        cascade_deadline = time.monotonic() + TOTAL_UNARY_CASCADE_BUDGET_SECONDS
        last_exc: Optional[Exception] = None

        for idx, (m_name, t_level, tier_timeout, is_fb) in enumerate(plan, start=1):
            remaining_cascade = cascade_deadline - time.monotonic()
            # Ensure the 500-RPD fast tier always gets a clean shot even if earlier tiers timed out
            if remaining_cascade < 6.0 and m_name != FAST_MODEL:
                has_fast_later = any(p[0] == FAST_MODEL for p in plan[idx:])
                if has_fast_later:
                    logger.info("[%s] low cascade budget (%.1fs) — jumping ahead toward %s", req_tag, remaining_cascade, FAST_MODEL)
                    continue
            wall_timeout = max(6.0, min(tier_timeout, max(remaining_cascade, 10.0)))

            t0 = time.monotonic()
            logger.info(
                "[%s] attempt %d/%d START (model=%s, thinking=%s, timeout=%.0fs)",
                req_tag,
                idx,
                len(plan),
                m_name,
                t_level,
                wall_timeout,
            )
            try:
                async with self._open_async_client(read_timeout=wall_timeout + 2.0) as client:
                    interaction = await asyncio.wait_for(
                        client.aio.interactions.create(
                            model=m_name,
                            generation_config={"thinking_level": t_level},
                            timeout=wall_timeout,
                            automatic_continuation=False,
                            **kwargs,
                        ),
                        timeout=wall_timeout,
                    )
                usage = getattr(interaction, "usage", None)
                in_tok = getattr(usage, "total_input_tokens", None)
                out_tok = getattr(usage, "total_output_tokens", None)
                th_tok = getattr(usage, "total_thought_tokens", None)
                logger.info(
                    "[%s] attempt %d/%d OK in %.2fs (model=%s, fallback=%s, tokens in=%s/out=%s/thought=%s)",
                    req_tag,
                    idx,
                    len(plan),
                    time.monotonic() - t0,
                    m_name,
                    is_fb,
                    in_tok,
                    out_tok,
                    th_tok,
                )
                return interaction, m_name, is_fb
            except asyncio.CancelledError:
                logger.info("[%s] attempt %d/%d CANCELLED after %.2fs", req_tag, idx, len(plan), time.monotonic() - t0)
                raise
            except Exception as exc:
                last_exc = exc
                elapsed = time.monotonic() - t0
                status = _extract_status_code(exc)
                cd_note = self._record_failure_cooldown(m_name, exc)
                logger.warning(
                    "[%s] attempt %d/%d FAILED after %.2fs (model=%s, status=%s, cooldown=%s, err=%s: %s)",
                    req_tag,
                    idx,
                    len(plan),
                    elapsed,
                    m_name,
                    status,
                    cd_note,
                    type(exc).__name__,
                    str(exc)[:220],
                )
                if _is_auth_or_permanent_error(exc):
                    raise
                if idx < len(plan):
                    await asyncio.sleep(0.1)

        assert last_exc is not None
        raise last_exc

    # --- Async public API (used by FastAPI endpoints) ---

    async def analyze_async(
        self,
        *,
        text: Optional[str] = None,
        image_path: Optional[str | Path] = None,
        image_bytes: Optional[bytes] = None,
        image_mime_type: str = "image/jpeg",
        mode: Optional[AnalysisMode] = None,
        accurate_model_override: Optional[str] = None,
        use_priority: bool = False,
    ) -> AnalysisResult:
        """Analyze a meal asynchronously from text, image, or both."""
        if not text and not image_path and not image_bytes:
            raise ValueError("Provide at least one of text, image_path, or image_bytes.")

        model_name, thinking_level = self.resolve_model_config(mode, accurate_model_override)
        content_parts: list[dict[str, Any]] = []

        if text and text.strip():
            content_parts.append({"type": "text", "text": text.strip()})
        else:
            content_parts.append(
                {
                    "type": "text",
                    "text": "Analyze this food image or nutrition label and estimate the nutrition breakdown.",
                }
            )

        has_image = False
        if image_path is not None:
            content_parts.append(_load_image_as_content(image_path))
            has_image = True
        elif image_bytes is not None:
            content_parts.append(_image_bytes_as_content(image_bytes, image_mime_type))
            has_image = True

        req_tag = f"analyze#{_short_req_id()}"
        interaction, actual_model, model_fb = await self._call_unary_resilient(
            req_tag=req_tag,
            model_name=model_name,
            thinking_level=thinking_level,
            allow_model_fallback=True,
            has_image=has_image,
            system_instruction=SYSTEM_INSTRUCTION,
            input=content_parts,
            response_format=self._response_format,
        )

        if not interaction.output_text:
            raise RuntimeError("Gemini returned an empty response.")

        analysis = MealAnalysis.model_validate_json(interaction.output_text)
        return AnalysisResult(
            analysis=analysis,
            interaction_id=getattr(interaction, "id", "") or "",
            model=actual_model,
            service_tier="standard",
            priority_fallback=False,
            model_fallback=model_fb,
        )

    async def refine_async(
        self,
        previous_interaction_id: str,
        correction_text: str,
        *,
        mode: Optional[AnalysisMode] = None,
        accurate_model_override: Optional[str] = None,
        use_priority: bool = False,
    ) -> AnalysisResult:
        """Refine a previous meal analysis in a stateful follow-up turn asynchronously."""
        if not correction_text.strip():
            raise ValueError("correction_text must not be empty.")

        model_name, thinking_level = self.resolve_model_config(mode, accurate_model_override)
        req_tag = f"refine#{_short_req_id()}"

        interaction, actual_model, model_fb = await self._call_unary_resilient(
            req_tag=req_tag,
            model_name=model_name,
            thinking_level=thinking_level,
            allow_model_fallback=True,
            system_instruction=SYSTEM_INSTRUCTION,
            input=correction_text.strip(),
            previous_interaction_id=previous_interaction_id,
            response_format=self._response_format,
        )

        if not interaction.output_text:
            raise RuntimeError("Gemini returned an empty response during refinement.")

        analysis = MealAnalysis.model_validate_json(interaction.output_text)
        return AnalysisResult(
            analysis=analysis,
            interaction_id=getattr(interaction, "id", "") or "",
            model=actual_model,
            service_tier="standard",
            priority_fallback=False,
            model_fallback=model_fb,
        )

    @staticmethod
    def _format_coach_prompt(message: str, history: Optional[list[dict[str, str]]] = None) -> str:
        clean_msg = (message or "").strip() or "Podívej se na tento obrázek a poraď mi podle mých dnešních maker."
        if not history:
            return clean_msg
        lines = ["Předchozí konverzace:"]
        for turn in history[-8:]:
            role = "Uživatel" if turn.get("role") == "user" else "Kouč"
            txt = str(turn.get("text") or "").strip()
            if txt:
                lines.append(f"{role}: {txt[:800]}")
        lines.append(f"\nNový dotaz uživatele: {clean_msg}")
        return "\n".join(lines)

    async def coach_chat_async(
        self,
        *,
        message: str,
        context_data: dict[str, Any],
        history: Optional[list[dict[str, str]]] = None,
        previous_interaction_id: Optional[str] = None,
        image_bytes: Optional[bytes] = None,
        image_mime_type: str = "image/jpeg",
        accurate_model_override: Optional[str] = None,
    ) -> tuple[str, str, str]:
        """Run a stateless multi-turn coaching chat grounded in the user's live tracker data."""
        model_name, thinking_level = self.resolve_model_config("accurate", accurate_model_override)
        system_instruction = COACH_SYSTEM_TEMPLATE.format(
            context_json=json.dumps(context_data, ensure_ascii=False)
        )

        prompt_text = self._format_coach_prompt(message, history)
        if image_bytes is not None:
            input_payload: Any = [
                {"type": "text", "text": prompt_text},
                _image_bytes_as_content(image_bytes, image_mime_type),
            ]
        else:
            input_payload = prompt_text

        req_tag = f"coach#{_short_req_id()}"
        interaction, actual_model, _ = await self._call_unary_resilient(
            req_tag=req_tag,
            model_name=model_name,
            thinking_level=thinking_level,
            allow_model_fallback=True,
            has_image=image_bytes is not None,
            system_instruction=system_instruction,
            input=input_payload,
            store=False,
        )

        reply = (interaction.output_text or "").strip()
        if not reply:
            raise RuntimeError("AI Kouč vrátil prázdnou odpověď.")
        return reply, getattr(interaction, "id", "") or "stateless", actual_model

    async def coach_chat_stream_async(
        self,
        *,
        message: str,
        context_data: dict[str, Any],
        history: Optional[list[dict[str, str]]] = None,
        previous_interaction_id: Optional[str] = None,
        image_bytes: Optional[bytes] = None,
        image_mime_type: str = "image/jpeg",
        accurate_model_override: Optional[str] = None,
        first_token_timeout: Optional[float] = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield incremental SSE dicts ({type: 'status'|'delta'|'done'|'error', ...}) natively async."""
        model_name, thinking_level = self.resolve_model_config("accurate", accurate_model_override)
        system_instruction = COACH_SYSTEM_TEMPLATE.format(
            context_json=json.dumps(context_data, ensure_ascii=False)
        )

        prompt_text = self._format_coach_prompt(message, history)
        if image_bytes is not None:
            input_payload: Any = [
                {"type": "text", "text": prompt_text},
                _image_bytes_as_content(image_bytes, image_mime_type),
            ]
        else:
            input_payload = prompt_text

        plan, skipped = self._build_attempt_plan(
            model_name,
            thinking_level,
            allow_model_fallback=True,
            for_stream=True,
            has_image=image_bytes is not None,
            timeout_override=first_token_timeout,
        )

        req_tag = f"coach-sse#{_short_req_id()}"
        if skipped:
            logger.info("[%s] skipping cooled-down tiers: %s", req_tag, ", ".join(skipped))

        cascade_deadline = time.monotonic() + TOTAL_STREAM_FIRST_TOKEN_BUDGET_SECONDS
        last_exc: Optional[Exception] = None

        for idx, (m_name, t_level, tier_ft, is_fb) in enumerate(plan, start=1):
            remaining_cascade = cascade_deadline - time.monotonic()
            if remaining_cascade < 5.0 and m_name != FAST_MODEL:
                has_fast_later = any(p[0] == FAST_MODEL for p in plan[idx:])
                if has_fast_later:
                    logger.info("[%s] low stream cascade budget (%.1fs) — jumping ahead toward %s", req_tag, remaining_cascade, FAST_MODEL)
                    continue
            ft_budget = (
                float(first_token_timeout)
                if first_token_timeout is not None
                else max(5.0, min(tier_ft, max(remaining_cascade, 10.0)))
            )

            t0 = time.monotonic()
            emitted_any = False
            friendly = MODEL_FRIENDLY_NAMES.get(m_name, m_name)

            if idx > 1:
                yield {
                    "type": "status",
                    "text": f"⚡ Přepínám na {friendly}…",
                }
            else:
                yield {
                    "type": "status",
                    "text": f"⏳ Kouč analyzuje tvoje data ({friendly})…",
                }

            logger.info(
                "[%s] attempt %d/%d START (model=%s, thinking=%s, history=%d, img_bytes=%d, ft_budget=%.1fs)",
                req_tag,
                idx,
                len(plan),
                m_name,
                t_level,
                len(history) if history else 0,
                len(image_bytes) if image_bytes else 0,
                ft_budget,
            )

            try:
                async with self._open_async_client(
                    read_timeout=max(ft_budget + 2.0, DEFAULT_STREAM_CHUNK_TIMEOUT_SECONDS)
                ) as client:
                    stream = await asyncio.wait_for(
                        client.aio.interactions.create(
                            model=m_name,
                            system_instruction=system_instruction,
                            input=input_payload,
                            generation_config={"thinking_level": t_level},
                            stream=True,
                            store=False,
                            timeout=max(ft_budget + 2.0, DEFAULT_STREAM_CHUNK_TIMEOUT_SECONDS),
                            automatic_continuation=False,
                        ),
                        timeout=ft_budget,
                    )
                    try:
                        logger.info(
                            "[%s] attempt %d/%d STREAM_OPENED in %.2fs (model=%s)",
                            req_tag,
                            idx,
                            len(plan),
                            time.monotonic() - t0,
                            m_name,
                        )

                        stream_iter = stream.__aiter__()
                        first_token_deadline = t0 + ft_budget
                        total_deadline = t0 + DEFAULT_STREAM_TOTAL_TIMEOUT_SECONDS
                        usage_info: Any = None

                        while True:
                            now = time.monotonic()
                            if not emitted_any:
                                remaining = first_token_deadline - now
                                if remaining <= 0:
                                    raise asyncio.TimeoutError(
                                        f"No first token within {ft_budget:.1f}s"
                                    )
                                step_timeout = remaining
                            else:
                                remaining_total = total_deadline - now
                                if remaining_total <= 0:
                                    raise asyncio.TimeoutError("Total stream duration exceeded")
                                step_timeout = min(DEFAULT_STREAM_CHUNK_TIMEOUT_SECONDS, remaining_total)

                            try:
                                event = await asyncio.wait_for(stream_iter.__anext__(), timeout=step_timeout)
                            except StopAsyncIteration:
                                break

                            etype = getattr(event, "event_type", None)
                            if etype == "step.delta":
                                delta = getattr(event, "delta", None)
                                if delta and getattr(delta, "type", None) == "text":
                                    chunk = getattr(delta, "text", "")
                                    if chunk:
                                        if not emitted_any:
                                            emitted_any = True
                                            logger.info(
                                                "[%s] attempt %d/%d FIRST_TOKEN in %.2fs (model=%s)",
                                                req_tag,
                                                idx,
                                                len(plan),
                                                time.monotonic() - t0,
                                                m_name,
                                            )
                                        yield {"type": "delta", "text": chunk}
                            elif etype == "error":
                                err_obj = getattr(event, "error", None)
                                err_code = getattr(err_obj, "code", None)
                                err_msg = getattr(err_obj, "message", None) or str(err_obj or event)
                                raise RuntimeError(f"Gemini stream error ({err_code}): {err_msg}")
                            elif etype == "interaction.completed":
                                inter = getattr(event, "interaction", None)
                                if inter is not None:
                                    usage_info = getattr(inter, "usage", None)
                                    st_val = getattr(inter, "status", None)
                                    if st_val == "failed" and not emitted_any:
                                        raise RuntimeError("Gemini interaction ended with status=failed")
                    finally:
                        if stream is not None and hasattr(stream, "close"):
                            try:
                                res = stream.close()
                                if asyncio.iscoroutine(res):
                                    await res
                            except Exception:
                                pass

                    if not emitted_any:
                        raise RuntimeError("Gemini stream closed without returning any text.")

                    logger.info(
                        "[%s] attempt %d/%d COMPLETED in %.2fs (model=%s, fallback=%s, usage=%s)",
                        req_tag,
                        idx,
                        len(plan),
                        time.monotonic() - t0,
                        m_name,
                        is_fb,
                        usage_info,
                    )
                    yield {
                        "type": "done",
                        "interaction_id": "stateless",
                        "model": m_name,
                        "model_label": friendly,
                        "model_fallback": is_fb,
                    }
                    return
            except asyncio.CancelledError:
                logger.info(
                    "[%s] attempt %d/%d CANCELLED by client after %.2fs (model=%s)",
                    req_tag,
                    idx,
                    len(plan),
                    time.monotonic() - t0,
                    m_name,
                )
                raise
            except Exception as exc:
                last_exc = exc
                elapsed = time.monotonic() - t0
                status = _extract_status_code(exc)
                cd_note = self._record_failure_cooldown(m_name, exc)
                logger.warning(
                    "[%s] attempt %d/%d FAILED after %.2fs (model=%s, emitted=%s, status=%s, cooldown=%s, err=%s: %s)",
                    req_tag,
                    idx,
                    len(plan),
                    elapsed,
                    m_name,
                    emitted_any,
                    status,
                    cd_note,
                    type(exc).__name__,
                    str(exc)[:220],
                )
                if emitted_any:
                    yield {"type": "error", "detail": format_user_error(exc)}
                    return
                if _is_auth_or_permanent_error(exc):
                    yield {"type": "error", "detail": format_user_error(exc)}
                    return
                if idx < len(plan):
                    await asyncio.sleep(0.1)

        assert last_exc is not None
        yield {"type": "error", "detail": format_user_error(last_exc)}

    # --- Synchronous wrappers (for CLI usage in cli.py) ---

    def analyze(self, **kwargs: Any) -> AnalysisResult:
        return asyncio.run(self.analyze_async(**kwargs))

    def refine(
        self,
        previous_interaction_id: str,
        correction_text: str,
        **kwargs: Any,
    ) -> AnalysisResult:
        return asyncio.run(self.refine_async(previous_interaction_id, correction_text, **kwargs))

    def coach_chat(self, **kwargs: Any) -> tuple[str, str, str]:
        return asyncio.run(self.coach_chat_async(**kwargs))
