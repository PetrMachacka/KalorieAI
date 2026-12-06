"""Gemini Interactions API client for multimodal meal nutrition analysis and AI Coach.

Architecture notes (reliability on cloud containers & Free Tier keys):
- Stateless & concurrency-safe: no shared mutable HTTP client across requests.
- Dedicated per-attempt httpx2.AsyncClient (HTTP/1.1, Happy Eyeballs via AnyIO, closed in finally).
- Disables hidden SDK retries (`retry_options={"attempts": 1}`) so 429/503/Retry-After never sleep
  silently for 60-240s; instead failures surface immediately, get logged with status & latency,
  and fall back across distinct model quota buckets (`gemini-3.6-flash` -> `gemini-3.5-flash-lite`
  -> `gemini-3.1-flash-lite`).
- Enforces hard wall-clock deadlines with `asyncio.wait_for` (including time-to-first-token on SSE
  streams so server keepalives or queued streams can never hang indefinitely).
"""

from __future__ import annotations

import asyncio
import base64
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

AKTUÁLNÍ DATA UŽIVATELE (JSON):
{context_json}
"""

logger = logging.getLogger("uvicorn.error")

DEFAULT_MODEL = "gemini-3.6-flash"
DEFAULT_THINKING_LEVEL = "minimal"
FALLBACK_MODEL_1 = "gemini-3.5-flash-lite"
FALLBACK_MODEL_2 = "gemini-3.1-flash-lite"
FALLBACK_THINKING_LEVEL = "minimal"

DEFAULT_PRIMARY_TIMEOUT_SECONDS = 16.0
DEFAULT_FALLBACK_TIMEOUT_SECONDS = 14.0
DEFAULT_FIRST_TOKEN_TIMEOUT_SECONDS = 14.0
DEFAULT_STREAM_CHUNK_TIMEOUT_SECONDS = 18.0
DEFAULT_STREAM_TOTAL_TIMEOUT_SECONDS = 55.0

AnalysisMode = Literal["accurate", "fast"]

ACCURATE_MODEL_CONFIGS: dict[str, str] = {
    "gemini-3.6-flash": "minimal",
    "gemini-3.8-flash": "low",
    "gemini-4-hydrogen": "low",
}
ALLOWED_ACCURATE_MODELS = tuple(ACCURATE_MODEL_CONFIGS.keys())

MODE_PRESETS: dict[AnalysisMode, tuple[str, str]] = {
    "accurate": ("gemini-3.6-flash", "minimal"),
    "fast": ("gemini-3.5-flash-lite", "minimal"),
}

MODEL_FRIENDLY_NAMES: dict[str, str] = {
    "gemini-3.6-flash": "Gemini 3.6 Flash",
    "gemini-3.8-flash": "Gemini 3.8 Flash",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
    "gemini-3.1-flash-lite": "Gemini 3.1 Flash-Lite",
}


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
    """Return True for hard credential/request errors where trying another model cannot help."""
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


def _is_timeout_error(exc: BaseException) -> bool:
    return isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx2.TimeoutException)) or (
        type(exc).__name__ == "APITimeoutError"
    )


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
            "Překročen limit Gemini API (429 — Free Tier má omezený počet požadavků za minutu). "
            "Počkej prosím 15–30 s a zkus to znovu."
        )
    if _is_timeout_error(exc):
        return "Gemini neodpověděl v časovém limitu ani na záložních modelech. Zkus to prosím za chvíli znovu."
    if status in (500, 502, 503, 504) or "overloaded" in msg or "unavailable" in msg or "deadline" in msg:
        return f"Servery Gemini jsou momentálně přetížené ({status or '503'}). Zkus to prosím za chvíli znovu."
    if status == 400:
        return f"Gemini odmítl požadavek (400): {str(exc)[:180]}"
    return f"Chyba komunikace s Gemini API: {str(exc)[:180]}"


class MealAnalyzer:
    """Stateless, concurrency-safe Gemini Interactions client for meal analysis & AI Coach."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        thinking_level: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        base_url: Optional[str] = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url
        self.model = model or os.getenv("GEMINI_MODEL", DEFAULT_MODEL)
        self.thinking_level = thinking_level or os.getenv(
            "GEMINI_THINKING_LEVEL", DEFAULT_THINKING_LEVEL
        )
        env_timeout = os.getenv("GEMINI_TIMEOUT_SECONDS")
        if timeout_seconds is not None:
            self.timeout_seconds = float(timeout_seconds)
        elif env_timeout:
            self.timeout_seconds = float(env_timeout)
        else:
            self.timeout_seconds = DEFAULT_PRIMARY_TIMEOUT_SECONDS

        self._response_format: dict[str, Any] = {
            "type": "text",
            "mime_type": "application/json",
            "schema": COMPACT_MEAL_JSON_SCHEMA,
        }

    @asynccontextmanager
    async def _open_async_client(self, read_timeout: float) -> AsyncIterator[genai.Client]:
        """Create an isolated per-attempt async Gemini client with SDK retries disabled.

        Uses HTTP/1.1 + AnyIO Happy Eyeballs (IPv6/IPv4 automatic race) and guarantees
        clean closure on completion, timeout, or task cancellation.
        """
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

    def _build_attempt_plan(
        self,
        model_name: str,
        thinking_level: str,
        *,
        allow_model_fallback: bool,
        primary_timeout: float,
        fallback_timeout: float,
    ) -> list[tuple[str, str, float, bool]]:
        """Build an ordered list of (model, thinking_level, wall_timeout_s, is_fallback).

        Fallbacks switch across distinct models so each attempt gets an independent
        Free Tier RPM/TPM quota bucket and inference pool.
        """
        plan: list[tuple[str, str, float, bool]] = [
            (model_name, thinking_level, primary_timeout, False)
        ]
        if not allow_model_fallback:
            return plan

        candidates: list[tuple[str, str]] = [
            (FALLBACK_MODEL_1, FALLBACK_THINKING_LEVEL),
            (FALLBACK_MODEL_2, FALLBACK_THINKING_LEVEL),
            (DEFAULT_MODEL, DEFAULT_THINKING_LEVEL),
        ]
        # If user chose a slower reasoning model (3.8-flash / 4-hydrogen), try 3.6-flash first on fallback
        if model_name not in (DEFAULT_MODEL, FALLBACK_MODEL_1, FALLBACK_MODEL_2):
            candidates = [
                (DEFAULT_MODEL, DEFAULT_THINKING_LEVEL),
                (FALLBACK_MODEL_1, FALLBACK_THINKING_LEVEL),
                (FALLBACK_MODEL_2, FALLBACK_THINKING_LEVEL),
            ]

        seen = {model_name}
        for fb_model, fb_thinking in candidates:
            if fb_model not in seen and len(plan) < 3:
                seen.add(fb_model)
                plan.append((fb_model, fb_thinking, fallback_timeout, True))

        return plan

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
        """Execute async interactions.create with hard asyncio.wait_for deadlines and cross-model fallback."""
        primary_timeout = self.timeout_seconds
        if has_image:
            primary_timeout = max(primary_timeout, 20.0)
        if thinking_level != "minimal":
            primary_timeout = max(primary_timeout, 22.0)
        fallback_timeout = min(DEFAULT_FALLBACK_TIMEOUT_SECONDS, primary_timeout)

        plan = self._build_attempt_plan(
            model_name,
            thinking_level,
            allow_model_fallback=allow_model_fallback,
            primary_timeout=primary_timeout,
            fallback_timeout=fallback_timeout,
        )

        last_exc: Optional[Exception] = None
        for idx, (m_name, t_level, wall_timeout, is_fb) in enumerate(plan, start=1):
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
                logger.warning(
                    "[%s] attempt %d/%d FAILED after %.2fs (model=%s, status=%s, err=%s: %s)",
                    req_tag,
                    idx,
                    len(plan),
                    elapsed,
                    m_name,
                    status,
                    type(exc).__name__,
                    str(exc)[:220],
                )
                if _is_auth_or_permanent_error(exc):
                    raise
                if idx < len(plan):
                    await asyncio.sleep(0.15)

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
        """Yield incremental SSE dicts ({type: 'status'|'delta'|'done'|'error', ...}) natively async.

        Enforces strict wall-clock time-to-first-token per model and falls back seamlessly across
        independent model buckets before any text has been emitted.
        """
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

        primary_ft = (
            float(first_token_timeout)
            if first_token_timeout is not None
            else (18.0 if (image_bytes is not None or thinking_level != "minimal") else DEFAULT_FIRST_TOKEN_TIMEOUT_SECONDS)
        )
        fallback_ft = min(12.0, primary_ft)

        plan = self._build_attempt_plan(
            model_name,
            thinking_level,
            allow_model_fallback=True,
            primary_timeout=primary_ft,
            fallback_timeout=fallback_ft,
        )

        req_tag = f"coach-sse#{_short_req_id()}"
        last_exc: Optional[Exception] = None

        for idx, (m_name, t_level, ft_budget, is_fb) in enumerate(plan, start=1):
            t0 = time.monotonic()
            emitted_any = False
            friendly = MODEL_FRIENDLY_NAMES.get(m_name, m_name)

            if is_fb:
                yield {
                    "type": "status",
                    "text": f"⚡ Přepínám na záložní model ({friendly})…",
                }
            else:
                yield {
                    "type": "status",
                    "text": f"⏳ Kouč analyzuje tvoje data ({friendly})…",
                }

            logger.info(
                "[%s] attempt %d/%d START (model=%s, thinking=%s, history=%d, img_bytes=%d, ft_budget=%.0fs)",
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
                logger.warning(
                    "[%s] attempt %d/%d FAILED after %.2fs (model=%s, emitted=%s, status=%s, err=%s: %s)",
                    req_tag,
                    idx,
                    len(plan),
                    elapsed,
                    m_name,
                    emitted_any,
                    status,
                    type(exc).__name__,
                    str(exc)[:220],
                )
                if emitted_any:
                    # Partial response was already shown to the user; report cleanly rather than duplicating.
                    yield {"type": "error", "detail": format_user_error(exc)}
                    return
                if _is_auth_or_permanent_error(exc):
                    yield {"type": "error", "detail": format_user_error(exc)}
                    return
                if idx < len(plan):
                    await asyncio.sleep(0.15)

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
