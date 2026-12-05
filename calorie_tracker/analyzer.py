"""Gemini Interactions API client for multimodal meal nutrition analysis."""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

from google import genai

from .prompts import SYSTEM_INSTRUCTION
from .schemas import MealAnalysis

logger = logging.getLogger("uvicorn.error")

DEFAULT_MODEL = "gemini-4-hydrogen"
DEFAULT_THINKING_LEVEL = "low"
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_ATTEMPTS = 2

AnalysisMode = Literal["accurate", "fast"]

MODE_PRESETS: dict[AnalysisMode, tuple[str, str]] = {
    "accurate": ("gemini-4-hydrogen", "low"),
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


class MealAnalyzer:
    """Analyzes text and/or meal photos into structured nutrition data via Gemini."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        thinking_level: Optional[str] = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        self.model = model or os.getenv("GEMINI_MODEL", DEFAULT_MODEL)
        self.thinking_level = thinking_level or os.getenv(
            "GEMINI_THINKING_LEVEL", DEFAULT_THINKING_LEVEL
        )
        self.timeout_seconds = float(os.getenv("GEMINI_TIMEOUT_SECONDS", str(timeout_seconds)))
        self.max_attempts = max(1, max_attempts)
        self.client = genai.Client(api_key=api_key) if api_key else genai.Client()
        self._response_format: dict[str, Any] = {
            "type": "text",
            "mime_type": "application/json",
            "schema": MealAnalysis.model_json_schema(),
        }

    def resolve_model_config(self, mode: Optional[AnalysisMode] = None) -> tuple[str, str]:
        """Return (model_name, thinking_level) for the requested mode or default config."""
        if mode in MODE_PRESETS:
            return MODE_PRESETS[mode]
        return self.model, self.thinking_level

    def _create_with_retry(self, **kwargs: Any) -> Any:
        """Call interactions.create with a per-attempt timeout and fast retry on transient stalls."""
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_attempts + 1):
            t0 = time.monotonic()
            try:
                return self.client.interactions.create(
                    timeout=self.timeout_seconds,
                    **kwargs,
                )
            except Exception as exc:
                last_exc = exc
                elapsed = time.monotonic() - t0
                # Do not retry obvious 4xx client errors (bad key, invalid argument)
                status_code = getattr(exc, "status_code", None)
                if status_code is not None and 400 <= status_code < 500 and status_code != 429:
                    raise
                if attempt < self.max_attempts:
                    logger.warning(
                        "Gemini attempt %d/%d failed after %.1fs (%s) — retrying...",
                        attempt,
                        self.max_attempts,
                        elapsed,
                        type(exc).__name__,
                    )
                    time.sleep(0.5)
                else:
                    raise
        assert last_exc is not None
        raise last_exc

    def _create_with_priority_fallback(
        self,
        *,
        use_priority: bool,
        **kwargs: Any,
    ) -> tuple[Any, str, bool]:
        """Try Priority inference when requested, falling back to standard on Free Tier errors."""
        if not use_priority:
            return self._create_with_retry(**kwargs), "standard", False

        try:
            interaction = self._create_with_retry(service_tier="priority", **kwargs)
            return interaction, "priority", False
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            msg = str(exc).lower()
            is_tier_error = (
                status_code in (400, 403, 429)
                or "priority" in msg
                or "service_tier" in msg
                or "billing" in msg
                or "paid" in msg
            )
            if not is_tier_error:
                raise
            logger.warning(
                "Priority tier unavailable (%s) — falling back to standard tier",
                type(exc).__name__,
            )
            interaction = self._create_with_retry(**kwargs)
            return interaction, "standard", True

    def analyze(
        self,
        *,
        text: Optional[str] = None,
        image_path: Optional[str | Path] = None,
        image_bytes: Optional[bytes] = None,
        image_mime_type: str = "image/jpeg",
        mode: Optional[AnalysisMode] = None,
        use_priority: bool = False,
    ) -> AnalysisResult:
        """Analyze a meal from text, an image (path or bytes), or both combined."""
        if not text and not image_path and not image_bytes:
            raise ValueError("Provide at least one of text, image_path, or image_bytes.")

        model_name, thinking_level = self.resolve_model_config(mode)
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

        interaction, actual_tier, fell_back = self._create_with_priority_fallback(
            use_priority=use_priority,
            model=model_name,
            system_instruction=SYSTEM_INSTRUCTION,
            input=content_parts,
            generation_config={"thinking_level": thinking_level},
            response_format=self._response_format,
        )

        if not interaction.output_text:
            raise RuntimeError("Gemini returned an empty response.")

        analysis = MealAnalysis.model_validate_json(interaction.output_text)
        return AnalysisResult(
            analysis=analysis,
            interaction_id=interaction.id,
            model=model_name,
            service_tier=actual_tier,
            priority_fallback=fell_back,
        )

    def refine(
        self,
        previous_interaction_id: str,
        correction_text: str,
        *,
        mode: Optional[AnalysisMode] = None,
        use_priority: bool = False,
    ) -> AnalysisResult:
        """Refine a previous meal analysis in a stateful follow-up turn."""
        if not correction_text.strip():
            raise ValueError("correction_text must not be empty.")

        model_name, thinking_level = self.resolve_model_config(mode)

        interaction, actual_tier, fell_back = self._create_with_priority_fallback(
            use_priority=use_priority,
            model=model_name,
            system_instruction=SYSTEM_INSTRUCTION,
            input=correction_text.strip(),
            previous_interaction_id=previous_interaction_id,
            generation_config={"thinking_level": thinking_level},
            response_format=self._response_format,
        )

        if not interaction.output_text:
            raise RuntimeError("Gemini returned an empty response during refinement.")

        analysis = MealAnalysis.model_validate_json(interaction.output_text)
        return AnalysisResult(
            analysis=analysis,
            interaction_id=interaction.id,
            model=model_name,
            service_tier=actual_tier,
            priority_fallback=fell_back,
        )
