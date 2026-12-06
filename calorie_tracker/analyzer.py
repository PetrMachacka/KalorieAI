"""Gemini Interactions API client for multimodal meal nutrition analysis with fast decoding."""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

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
FALLBACK_MODEL = "gemini-3.5-flash-lite"
FALLBACK_THINKING_LEVEL = "minimal"

DEFAULT_ATTEMPT_TIMEOUT_SECONDS = 25.0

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


@dataclass
class AnalysisResult:
    """Wrapper holding the validated meal analysis and Gemini interaction ID for follow-ups."""

    analysis: MealAnalysis
    interaction_id: str
    model: str
    service_tier: str = "standard"
    priority_fallback: bool = False
    model_fallback: bool = False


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


def _is_non_retryable_client_error(exc: Exception) -> bool:
    """Return True for hard 4xx errors like invalid API key that should not be retried."""
    status_code = getattr(exc, "status_code", None)
    msg = str(exc).lower()
    if "api_key_invalid" in msg or "api key not valid" in msg:
        return True
    if status_code in (401, 404):
        return True
    return False


class MealAnalyzer:
    """Analyzes text and/or meal photos into structured nutrition data via Gemini."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        thinking_level: Optional[str] = None,
        timeout_seconds: float = DEFAULT_ATTEMPT_TIMEOUT_SECONDS,
    ) -> None:
        self._api_key = api_key
        self.model = model or os.getenv("GEMINI_MODEL", DEFAULT_MODEL)
        self.thinking_level = thinking_level or os.getenv(
            "GEMINI_THINKING_LEVEL", DEFAULT_THINKING_LEVEL
        )
        self.timeout_seconds = float(os.getenv("GEMINI_TIMEOUT_SECONDS", str(timeout_seconds)))
        self.client = self._new_client()
        self._last_call_ts: float = 0.0
        self._response_format: dict[str, Any] = {
            "type": "text",
            "mime_type": "application/json",
            "schema": MealAnalysis.model_json_schema() if False else COMPACT_MEAL_JSON_SCHEMA,
        }

    def _new_client(self) -> genai.Client:
        # Force IPv4 (local_address="0.0.0.0"), HTTP/1.1 (http2=False), and explicit socket timeouts.
        # Default google-genai SyncHttpx2Client uses Timeout(None) and IPv6/HTTP2 which can hang on Railway.
        read_s = max(10.0, self.timeout_seconds)
        transport = httpx2.HTTPTransport(local_address="0.0.0.0")
        http_client = httpx2.Client(
            http2=False,
            transport=transport,
            timeout=httpx2.Timeout(connect=5.0, read=read_s, write=10.0, pool=5.0),
        )
        http_options = {
            "httpx_client": http_client,
            "timeout": int(read_s * 1000),
        }
        return (
            genai.Client(api_key=self._api_key, http_options=http_options)
            if self._api_key
            else genai.Client(http_options=http_options)
        )

    def _reset_client(self) -> None:
        """Close old httpx2 client cleanly and create a fresh one."""
        old = getattr(self, "client", None)
        if old is not None:
            try:
                old._api_client._httpx_client.close()
            except Exception:
                pass
        self.client = self._new_client()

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

    def _ensure_fresh_client(self) -> None:
        """Always use a clean client to prevent stale/stuck HTTP/2 keep-alive sockets in httpx2."""
        self._reset_client()
        self._last_call_ts = time.monotonic()

    def _call_resilient(
        self,
        *,
        model_name: str,
        thinking_level: str,
        allow_model_fallback: bool,
        **kwargs: Any,
    ) -> tuple[Any, str, bool]:
        """Execute interactions.create with numeric wall-clock timeout, fresh-socket retry, and fallback."""
        self._ensure_fresh_client()
        attempts: list[tuple[str, str, float, bool]] = [
            (model_name, thinking_level, self.timeout_seconds, False),
            (model_name, thinking_level, self.timeout_seconds, False),
        ]
        if allow_model_fallback and model_name != FALLBACK_MODEL:
            attempts.append((FALLBACK_MODEL, FALLBACK_THINKING_LEVEL, 15.0, True))

        last_exc: Optional[Exception] = None
        for idx, (m_name, t_level, wall_timeout, is_model_fb) in enumerate(attempts, start=1):
            t0 = time.monotonic()
            try:
                interaction = self.client.interactions.create(
                    model=m_name,
                    generation_config={"thinking_level": t_level},
                    timeout=wall_timeout,
                    automatic_continuation=False,
                    **kwargs,
                )
                usage = getattr(interaction, "usage", None)
                logger.info(
                    "Gemini attempt %d/%d OK in %.1fs (model=%s, thinking=%s, usage=%s)",
                    idx,
                    len(attempts),
                    time.monotonic() - t0,
                    m_name,
                    t_level,
                    usage,
                )
                return interaction, m_name, is_model_fb
            except Exception as exc:
                last_exc = exc
                elapsed = time.monotonic() - t0
                if _is_non_retryable_client_error(exc):
                    raise
                logger.warning(
                    "Gemini attempt %d/%d failed after %.1fs (model=%s, thinking=%s, err=%s: %s)",
                    idx,
                    len(attempts),
                    elapsed,
                    m_name,
                    t_level,
                    type(exc).__name__,
                    str(exc)[:200],
                )
                if idx < len(attempts):
                    self._reset_client()
                    time.sleep(0.25)

        assert last_exc is not None
        raise last_exc

    def analyze(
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
        """Analyze a meal from text, an image (path or bytes), or both combined."""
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

        if image_path is not None:
            content_parts.append(_load_image_as_content(image_path))
        elif image_bytes is not None:
            content_parts.append(_image_bytes_as_content(image_bytes, image_mime_type))

        interaction, actual_model, model_fb = self._call_resilient(
            model_name=model_name,
            thinking_level=thinking_level,
            allow_model_fallback=True,
            system_instruction=SYSTEM_INSTRUCTION,
            input=content_parts,
            response_format=self._response_format,
        )

        if not interaction.output_text:
            raise RuntimeError("Gemini returned an empty response.")

        analysis = MealAnalysis.model_validate_json(interaction.output_text)
        return AnalysisResult(
            analysis=analysis,
            interaction_id=interaction.id,
            model=actual_model,
            service_tier="standard",
            priority_fallback=False,
            model_fallback=model_fb,
        )

    def refine(
        self,
        previous_interaction_id: str,
        correction_text: str,
        *,
        mode: Optional[AnalysisMode] = None,
        accurate_model_override: Optional[str] = None,
        use_priority: bool = False,
    ) -> AnalysisResult:
        """Refine a previous meal analysis in a stateful follow-up turn."""
        if not correction_text.strip():
            raise ValueError("correction_text must not be empty.")

        model_name, thinking_level = self.resolve_model_config(mode, accurate_model_override)

        interaction, actual_model, model_fb = self._call_resilient(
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
            interaction_id=interaction.id,
            model=actual_model,
            service_tier="standard",
            priority_fallback=False,
            model_fallback=model_fb,
        )

    def coach_chat(
        self,
        *,
        message: str,
        context_data: dict[str, Any],
        previous_interaction_id: Optional[str] = None,
        image_bytes: Optional[bytes] = None,
        image_mime_type: str = "image/jpeg",
        accurate_model_override: Optional[str] = None,
    ) -> tuple[str, str, str]:
        """Run a multi-turn coaching chat grounded in the user's live tracker data."""
        import json

        model_name, thinking_level = self.resolve_model_config("accurate", accurate_model_override)
        system_instruction = COACH_SYSTEM_TEMPLATE.format(
            context_json=json.dumps(context_data, ensure_ascii=False)
        )

        if image_bytes is not None:
            input_payload: Any = [
                {"type": "text", "text": message.strip() or "Podívej se na tento obrázek a poraď mi podle mých dnešních maker."},
                _image_bytes_as_content(image_bytes, image_mime_type),
            ]
        else:
            input_payload = message.strip()

        call_kwargs: dict[str, Any] = {
            "system_instruction": system_instruction,
            "input": input_payload,
        }
        if previous_interaction_id:
            call_kwargs["previous_interaction_id"] = previous_interaction_id

        interaction, actual_model, _ = self._call_resilient(
            model_name=model_name,
            thinking_level=thinking_level,
            allow_model_fallback=True,
            **call_kwargs,
        )

        reply = (interaction.output_text or "").strip()
        if not reply:
            raise RuntimeError("AI Kouč vrátil prázdnou odpověď.")
        return reply, interaction.id, actual_model

    def coach_chat_stream(
        self,
        *,
        message: str,
        context_data: dict[str, Any],
        previous_interaction_id: Optional[str] = None,
        image_bytes: Optional[bytes] = None,
        image_mime_type: str = "image/jpeg",
        accurate_model_override: Optional[str] = None,
    ):
        """Yield incremental SSE events ({type: 'delta'|'done'|'error', ...}) for real-time coach replies."""
        import json

        self._ensure_fresh_client()
        model_name, thinking_level = self.resolve_model_config("accurate", accurate_model_override)
        system_instruction = COACH_SYSTEM_TEMPLATE.format(
            context_json=json.dumps(context_data, ensure_ascii=False)
        )

        if image_bytes is not None:
            input_payload: Any = [
                {
                    "type": "text",
                    "text": message.strip()
                    or "Podívej se na tento obrázek a poraď mi podle mých dnešních maker.",
                },
                _image_bytes_as_content(image_bytes, image_mime_type),
            ]
        else:
            input_payload = message.strip()

        call_kwargs: dict[str, Any] = {
            "model": model_name,
            "system_instruction": system_instruction,
            "input": input_payload,
            "generation_config": {"thinking_level": thinking_level},
            "stream": True,
            "timeout": 25.0,
            "automatic_continuation": False,
        }
        if previous_interaction_id:
            call_kwargs["previous_interaction_id"] = previous_interaction_id

        t0 = time.monotonic()
        final_interaction_id = previous_interaction_id
        emitted_any = False
        stream = None

        try:
            stream = self.client.interactions.create(**call_kwargs)
            for event in stream:
                etype = getattr(event, "event_type", None)
                if etype == "interaction.created":
                    inter = getattr(event, "interaction", None)
                    if inter and getattr(inter, "id", None):
                        final_interaction_id = inter.id
                elif etype == "step.delta":
                    delta = getattr(event, "delta", None)
                    if delta and getattr(delta, "type", None) == "text":
                        chunk = getattr(delta, "text", "")
                        if chunk:
                            emitted_any = True
                            yield {"type": "delta", "text": chunk}
                elif etype == "interaction.completed":
                    inter = getattr(event, "interaction", None)
                    if inter and getattr(inter, "id", None):
                        final_interaction_id = inter.id
            logger.info("Coach stream completed in %.1fs (model=%s)", time.monotonic() - t0, model_name)
            yield {
                "type": "done",
                "interaction_id": final_interaction_id,
                "model": model_name,
            }
        except Exception as exc:
            self._reset_client()
            logger.warning("Coach stream failed after %.1fs: %s", time.monotonic() - t0, exc)
            if not emitted_any:
                # Fallback cleanly to non-streaming resilient call (including Flash-Lite fallback)
                reply, new_id, actual_model = self.coach_chat(
                    message=message,
                    context_data=context_data,
                    previous_interaction_id=previous_interaction_id,
                    image_bytes=image_bytes,
                    image_mime_type=image_mime_type,
                    accurate_model_override=accurate_model_override,
                )
                yield {"type": "delta", "text": reply}
                yield {"type": "done", "interaction_id": new_id, "model": actual_model}
            else:
                yield {"type": "error", "detail": str(exc)}
        finally:
            if stream is not None and hasattr(stream, "close"):
                try:
                    stream.close()
                except Exception:
                    pass
