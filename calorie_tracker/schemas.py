"""Pydantic data models and Gemini Structured Output schemas for the calorie tracker."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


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
    carbs_g: float = Field(ge=0, description="Carbohydrates in grams for this portion.")
    fat_g: float = Field(ge=0, description="Fat in grams for this portion.")
    fiber_g: float = Field(ge=0, description="Dietary fiber in grams for this portion.")
    sugar_g: Optional[float] = Field(
        default=None,
        ge=0,
        description="Sugars in grams if estimable or read from a nutrition label.",
    )
    salt_g: Optional[float] = Field(
        default=None,
        ge=0,
        description="Salt in grams if estimable or read from a nutrition label.",
    )
    confidence: ConfidenceLevel = Field(
        description="Confidence in the calorie/macro estimate: 'high' for nutrition labels or explicit weights, 'medium' for typical visual/text estimates, 'low' for ambiguous photos or hidden ingredients."
    )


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
    def total_fat_g(self) -> float:
        return round(sum(item.fat_g for item in self.items), 1)

    @property
    def total_fiber_g(self) -> float:
        return round(sum(item.fiber_g for item in self.items), 1)


# --- Application storage models (used in upcoming database & UI steps) ---


class UserGoals(BaseModel):
    """Daily calorie and macronutrient targets."""

    daily_kcal: float = 2200.0
    protein_g: float = 140.0
    carbs_g: float = 240.0
    fat_g: float = 70.0
    fiber_g: float = 30.0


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
