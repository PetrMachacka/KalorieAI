"""Gemini Interactions API client for multimodal meal nutrition analysis with fail-fast resilience."""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

import httpx2 as httpx
from google import genai

from .prompts import SYSTEM_INSTRUCTION
from .schemas import MealAnalysis

logger = logging.getLogger("uvicorn.error")

DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_THINKING_LEVEL = "low"
FALLBACK_MODEL = "gemini-3.5-flash-lite"
FALLBACK_THINKING_LEVEL = "low"

# Per-attempt timeout: 25s gives slower models enough room while 2 attempts + 15s fallback stays under 75s.
DEFAULT_ATTEMPT_TIMEOUT_SECONDS = 25.0

AnalysisMode = Literal["accurate", "fast"]

ALLOWED_ACCURATE_MODELS = (
    "gemini-3.8-flash",
    "gemini-4-argon",
    "gemini-4-hydrogen",
)

MODE_PRESETS: dict[AnalysisMode, tuple[str, str]] = {
    "accurate": ("gemini-3.8-flash", "low"),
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
    }


def _image_bytes_as_content(image_bytes: bytes, mime_type: str = "image/jpeg") -> dict[str, Any]:
    """Format raw image bytes as an inline base64 Interactions content block."""
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return {
        "type": "image",
        "data": encoded,
        "mime_type": mime_type,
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


def _is_priority_tier_error(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    msg = str(exc).lower()
    return (
        status_code in (400, 403, 429)
        or "priority" in msg
        or "service_tier" in msg
        or "billing" in msg
        or "paid" in msg
    )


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
        self._response_format: dict[str, Any] = {
            "type": "text",
            "mime_type": "application/json",
            "schema": MealAnalysis.model_json_schema(),
        }

    def _new_client(self) -> genai.Client:
        return genai.Client(api_key=self._api_key) if self._api_key else genai.Client()

    def _reset_client(self) -> None:
        """Drop potentially stale keep-alive sockets after a timeout/network error."""
        self.client = self._new_client()

    def _build_timeout(self, read_seconds: float) -> Any:
        return httpx.Timeout(connect=5.0, read=read_seconds, write=10.0, pool=5.0)

    def resolve_model_config(
        self,
        mode: Optional[AnalysisMode] = None,
        accurate_model_override: Optional[str] = None,
    ) -> tuple[str, str]:
        """Return (model_name, thinking_level) for the requested mode or default config."""
        if mode == "fast":
            return MODE_PRESETS["fast"]
        if mode == "accurate":
            if accurate_model_override in ALLOWED_ACCURATE_MODELS:
                return accurate_model_override, "low"
            return MODE_PRESETS["accurate"]
        return self.model, self.thinking_level

    def _call_resilient(
        self,
        *,
        model_name: str,
        thinking_level: str,
        use_priority: bool,
        allow_model_fallback: bool,
        **kwargs: Any,
    ) -> tuple[Any, str, str, bool, bool]:
        """Execute interactions.create with fail-fast timeout, fresh-socket retry, and model fallback.

        Returns (interaction, actual_model, actual_tier, priority_fallback, model_fallback).
        """
        priority_fallback = False

        # Plan up to 3 fast attempts (total worst-case ~51s, well under 75s client timeout):
        # 1) Requested model (with priority if enabled)
        # 2) Fresh-socket retry on requested model (standard tier)
        # 3) Safety-net fallback to gemini-3.5-flash-lite if primary model is stalling
        attempts: list[tuple[str, str, Optional[str], float, bool]] = []
        if use_priority:
            attempts.append((model_name, thinking_level, "priority", self.timeout_seconds, False))
            attempts.append((model_name, thinking_level, None, self.timeout_seconds, False))
        else:
            attempts.append((model_name, thinking_level, None, self.timeout_seconds, False))
            attempts.append((model_name, thinking_level, None, self.timeout_seconds, False))

        if allow_model_fallback and model_name != FALLBACK_MODEL:
            attempts.append((FALLBACK_MODEL, FALLBACK_THINKING_LEVEL, None, 15.0, True))

        last_exc: Optional[Exception] = None
        for idx, (m_name, t_level, tier, read_timeout, is_model_fb) in enumerate(attempts, start=1):
            t0 = time.monotonic()
            call_kwargs: dict[str, Any] = {
                "model": m_name,
                "generation_config": {"thinking_level": t_level},
                "timeout": self._build_timeout(read_timeout),
                **kwargs,
            }
            if tier:
                call_kwargs["service_tier"] = tier

            try:
                interaction = self.client.interactions.create(**call_kwargs)
                return interaction, m_name, (tier or "standard"), priority_fallback, is_model_fb
            except Exception as exc:
                last_exc = exc
                elapsed = time.monotonic() - t0
                if _is_non_retryable_client_error(exc):
                    raise
                if tier == "priority" and _is_priority_tier_error(exc):
                    priority_fallback = True
                logger.warning(
                    "Gemini attempt %d/%d failed after %.1fs (model=%s, tier=%s, err=%s)",
                    idx,
                    len(attempts),
                    elapsed,
                    m_name,
                    tier or "standard",
                    type(exc).__name__,
                )
                if idx < len(attempts):
                    # Reset client to clear any stale HTTP keep-alive connection before retrying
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

        interaction, actual_model, actual_tier, prio_fb, model_fb = self._call_resilient(
            model_name=model_name,
            thinking_level=thinking_level,
            use_priority=use_priority,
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
            service_tier=actual_tier,
            priority_fallback=prio_fb,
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

        interaction, actual_model, actual_tier, prio_fb, model_fb = self._call_resilient(
            model_name=model_name,
            thinking_level=thinking_level,
            use_priority=use_priority,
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
            service_tier=actual_tier,
            priority_fallback=prio_fb,
            model_fallback=model_fb,
        )
