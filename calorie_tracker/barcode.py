"""Open Food Facts barcode lookup and nutrition parser."""

from __future__ import annotations

import re
from typing import Any, Optional

import requests

OFF_API_URL = "https://world.openfoodfacts.org/api/v2/product/{barcode}.json"
OFF_USER_AGENT = "KalorieAI/0.3 (https://github.com/PetrMachacka/KalorieAI)"
BARCODE_RE = re.compile(r"^\d{8,14}$")


def normalize_barcode(raw: str) -> str:
    """Strip spaces/dashes and validate an EAN/UPC barcode."""
    cleaned = re.sub(r"[\s-]+", "", raw or "")
    if not BARCODE_RE.match(cleaned):
        raise ValueError("Čárový kód musí obsahovat 8 až 14 číslic (EAN/UPC).")
    return cleaned


def _num(nutriments: dict[str, Any], *keys: str) -> Optional[float]:
    for key in keys:
        val = nutriments.get(key)
        if val is None or val == "":
            continue
        try:
            f = float(val)
            if f >= 0:
                return f
        except (TypeError, ValueError):
            continue
    return None


def _round1(val: float) -> float:
    return round(max(0.0, val), 1)


def _round2(val: float) -> float:
    return round(max(0.0, val), 2)


def parse_off_product(barcode: str, payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Convert an Open Food Facts API v2 response into a Kalorie AI item payload."""
    if not payload or payload.get("status") != 1:
        return None

    product = payload.get("product") or {}
    nutriments = product.get("nutriments") or {}

    name = (
        product.get("product_name_cs")
        or product.get("product_name")
        or product.get("generic_name_cs")
        or product.get("generic_name")
        or f"Produkt {barcode}"
    ).strip()
    brands = (product.get("brands") or "").split(",")[0].strip()
    full_name = f"{name} ({brands})" if brands and brands.lower() not in name.lower() else name

    kcal_100 = _num(nutriments, "energy-kcal_100g", "energy-kcal")
    if kcal_100 is None:
        kj_100 = _num(nutriments, "energy-kj_100g", "energy_100g")
        if kj_100 is not None:
            kcal_100 = kj_100 / 4.184

    protein_100 = _num(nutriments, "proteins_100g", "proteins") or 0.0
    carbs_100 = _num(nutriments, "carbohydrates_100g", "carbohydrates") or 0.0
    sugar_100 = _num(nutriments, "sugars_100g", "sugars") or 0.0
    fat_100 = _num(nutriments, "fat_100g", "fat") or 0.0
    sat_fat_100 = _num(nutriments, "saturated-fat_100g", "saturated-fat") or 0.0
    fiber_100 = _num(nutriments, "fiber_100g", "fiber") or 0.0
    salt_100 = _num(nutriments, "salt_100g", "salt")
    if salt_100 is None:
        sodium_100 = _num(nutriments, "sodium_100g", "sodium")
        salt_100 = (sodium_100 * 2.5) if sodium_100 is not None else 0.0

    # If the product has zero nutrition info at all, treat as incomplete / not useful
    if kcal_100 is None:
        estimated = protein_100 * 4 + carbs_100 * 4 + fat_100 * 9
        if estimated <= 0:
            return None
        kcal_100 = estimated

    # Default portion: 100 g so user can easily scale to actual weight
    grams = 100.0
    serving_hint = product.get("serving_size") or product.get("quantity")
    assumptions = [f"Načteno z Open Food Facts (EAN {barcode}) — hodnoty jsou pro 100 g, uprav gramáž podle své porce."]
    if serving_hint:
        assumptions.append(f"Na obalu uvedeno: {serving_hint}")

    return {
        "barcode": barcode,
        "meal_name": full_name,
        "assumptions": assumptions,
        "item": {
            "name": full_name,
            "estimated_grams": grams,
            "kcal": _round1(kcal_100),
            "protein_g": _round1(protein_100),
            "carbs_g": _round1(carbs_100),
            "sugar_g": _round1(min(sugar_100, carbs_100) if carbs_100 > 0 else sugar_100),
            "fat_g": _round1(fat_100),
            "saturated_fat_g": _round1(min(sat_fat_100, fat_100) if fat_100 > 0 else sat_fat_100),
            "fiber_g": _round1(fiber_100),
            "salt_g": _round2(salt_100),
            "confidence": "high",
        },
    }


def fetch_off_product(barcode: str, timeout: float = 8.0) -> Optional[dict[str, Any]]:
    """Fetch and parse a product from Open Food Facts by EAN/UPC barcode."""
    clean = normalize_barcode(barcode)
    url = OFF_API_URL.format(barcode=clean)
    resp = requests.get(
        url,
        headers={"User-Agent": OFF_USER_AGENT, "Accept": "application/json"},
        timeout=timeout,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return parse_off_product(clean, resp.json())
