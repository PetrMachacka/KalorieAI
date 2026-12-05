"""Pydantic data models and Gemini Structured Output schemas for the calorie tracker."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator


MealType = Literal["breakfast", "morning_snack", "lunch", "afternoon_snack", "dinner", "evening_snack"]
ConfidenceLevel = Literal["high", "medium", "low"]


class FoodItem(BaseModel):
    """A single food or drink component detected in a meal."""

    name: str = Field(
        description="Clear, concise name of the food item in the user's language (e.g., 'Kuřecí prsa na grilu' or 'Šumava bread')."
    )
    estimated_grams: float = Field(
        ge=0,
        description="Estimated portion weight in grams (or ml for liquids).",
    )
    kcal: float = Field(ge=0, description="Estimated energy in kilocalories (kcal) for this portion.")
    protein_g: float = Field(ge=0, description="Protein in grams for this portion.")
    carbs_g: float = Field(ge=0, description="Total carbohydrates in grams for this portion (includes sugars).")
    sugar_g: float = Field(
        default=0.0,
        ge=0,
        description="Sugars in grams (subset of carbs_g) for this portion. Always estimate realistically.",
    )
    fat_g: float = Field(ge=0, description="Total fat in grams for this portion (includes saturated fat).")
    saturated_fat_g: float = Field(
        default=0.0,
        ge=0,
        description="Saturated fatty acids in grams (subset of fat_g) for this portion. Always estimate realistically.",
    )
    fiber_g: float = Field(ge=0, description="Dietary fiber in grams for this portion.")
    salt_g: float = Field(
        default=0.0,
        ge=0,
        description="Salt (NaCl) in grams for this portion. Always estimate realistically.",
    )
    confidence: ConfidenceLevel = Field(
        description="Confidence in the calorie/macro estimate: 'high' for nutrition labels or explicit weights, 'medium' for typical visual/text estimates, 'low' for ambiguous photos or hidden ingredients."
    )

    @field_validator("sugar_g", "saturated_fat_g", "salt_g", mode="before")
    @classmethod
    def _none_to_zero(cls, v):
        return 0.0 if v is None else v


class MealAnalysis(BaseModel):
    """Structured output returned by Gemini when analyzing text, a meal photo, or a nutrition label."""

    meal_name: str = Field(
        description="Short, human-friendly title for the whole meal (e.g., 'Míchaná vejce s chlebem a flat white')."
    )
    meal_type_suggestion: MealType = Field(
        description="Best-guess meal slot based on the food (breakfast, morning_snack, lunch, afternoon_snack, dinner, evening_snack)."
    )
    input_mode_detected: Literal["text_only", "meal_photo", "nutrition_label", "photo_and_text"] = Field(
        description="What kind of input was analyzed."
    )
    items: list[FoodItem] = Field(
        min_length=1,
        description="Individual food/drink items making up the meal so the user can edit any single component.",
    )
    assumptions: list[str] = Field(
        default_factory=list,
        description="Short, transparent notes on assumptions made (e.g., 'Assumed 10 g butter for scrambling eggs', 'Estimated 180 g cooked white rice').",
    )
    clarification_question: Optional[str] = Field(
        default=None,
        description="Optional single brief question if a major calorie driver is unclear (e.g., 'Was the drink sugar-free or regular?'). Null if reasonably clear.",
    )

    @property
    def total_kcal(self) -> float:
        return round(sum(item.kcal for item in self.items), 1)

    @property
    def total_protein_g(self) -> float:
        return round(sum(item.protein_g for item in self.items), 1)

    @property
    def total_carbs_g(self) -> float:
        return round(sum(item.carbs_g for item in self.items), 1)

    @property
    def total_sugar_g(self) -> float:
        return round(sum(item.sugar_g for item in self.items), 1)

    @property
    def total_fat_g(self) -> float:
        return round(sum(item.fat_g for item in self.items), 1)

    @property
    def total_saturated_fat_g(self) -> float:
        return round(sum(item.saturated_fat_g for item in self.items), 1)

    @property
    def total_fiber_g(self) -> float:
        return round(sum(item.fiber_g for item in self.items), 1)

    @property
    def total_salt_g(self) -> float:
        return round(sum(item.salt_g for item in self.items), 2)


# Compact, flat JSON Schema for fast Gemini constrained decoding (no $defs/anyOf/titles/minimums).
COMPACT_MEAL_JSON_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "meal_name": {"type": "string"},
        "meal_type_suggestion": {
            "type": "string",
            "enum": [
                "breakfast",
                "morning_snack",
                "lunch",
                "afternoon_snack",
                "dinner",
                "evening_snack",
            ],
        },
        "input_mode_detected": {
            "type": "string",
            "enum": ["text_only", "meal_photo", "nutrition_label", "photo_and_text"],
        },
        "items": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "estimated_grams": {"type": "number"},
                    "kcal": {"type": "number"},
                    "protein_g": {"type": "number"},
                    "carbs_g": {"type": "number"},
                    "sugar_g": {"type": "number"},
                    "fat_g": {"type": "number"},
                    "saturated_fat_g": {"type": "number"},
                    "fiber_g": {"type": "number"},
                    "salt_g": {"type": "number"},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                },
                "required": [
                    "name",
                    "estimated_grams",
                    "kcal",
                    "protein_g",
                    "carbs_g",
                    "sugar_g",
                    "fat_g",
                    "saturated_fat_g",
                    "fiber_g",
                    "salt_g",
                    "confidence",
                ],
            },
        },
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "clarification_question": {"type": "string", "nullable": True},
    },
    "required": ["meal_name", "meal_type_suggestion", "input_mode_detected", "items", "assumptions"],
}


# --- Application storage models ---


class UserGoals(BaseModel):
    """Daily calorie and macronutrient/micronutrient targets."""

    daily_kcal: float = 2200.0
    protein_g: float = 140.0
    carbs_g: float = 240.0
    sugar_g: float = 50.0
    fat_g: float = 70.0
    saturated_fat_g: float = 20.0
    fiber_g: float = 30.0
    salt_g: float = 5.0


class MealLog(BaseModel):
    """A saved meal entry in the user's diary."""

    id: Optional[int] = None
    logged_date: date
    logged_at: datetime
    meal_type: MealType
    meal_name: str
    items: list[FoodItem]
    assumptions: list[str] = Field(default_factory=list)
    notes: Optional[str] = None
    is_favorite: bool = False
    interaction_id: Optional[str] = None
