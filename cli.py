#!/usr/bin/env python3
"""Interactive CLI prototype to test Gemini meal analysis (text, photo, or both)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

from calorie_tracker import MealAnalysis, MealAnalyzer


def print_analysis(analysis: MealAnalysis) -> None:
    print("\n" + "=" * 64)
    print(f"Meal: {analysis.meal_name}")
    print(f"Slot: {analysis.meal_type_suggestion} | Mode: {analysis.input_mode_detected}")
    print("-" * 64)
    print(f"{'Item':<28} {'g':>6} {'kcal':>6} {'P':>5} {'C':>5} {'F':>5} {'Conf':>6}")
    print("-" * 64)
    for item in analysis.items:
        name = item.name if len(item.name) <= 27 else item.name[:24] + "..."
        print(
            f"{name:<28} {item.estimated_grams:>6.0f} {item.kcal:>6.0f} "
            f"{item.protein_g:>5.1f} {item.carbs_g:>5.1f} {item.fat_g:>5.1f} {item.confidence:>6}"
        )
    print("-" * 64)
    print(
        f"{'TOTAL':<28} {'':>6} {analysis.total_kcal:>6.0f} "
        f"{analysis.total_protein_g:>5.1f} {analysis.total_carbs_g:>5.1f} {analysis.total_fat_g:>5.1f}"
    )
    print(f"Fiber: {analysis.total_fiber_g:.1f} g")

    if analysis.assumptions:
        print("\nAssumptions:")
        for note in analysis.assumptions:
            print(f"  - {note}")

    if analysis.clarification_question:
        print(f"\nQuestion: {analysis.clarification_question}")
    print("=" * 64)


def main() -> int:
    load_dotenv(override=True)

    parser = argparse.ArgumentParser(
        description="Prototype CLI for Gemini-powered calorie & macro estimation."
    )
    parser.add_argument(
        "text",
        nargs="?",
        default=None,
        help="Meal description (e.g. '2 míchaná vejce na másle, krajíc Šumavy, flat white')",
    )
    parser.add_argument(
        "-i",
        "--image",
        type=Path,
        default=None,
        help="Optional path to a meal photo or nutrition label photo.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Override Gemini model (default: gemini-4-hydrogen).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print raw structured JSON instead of the formatted table.",
    )
    args = parser.parse_args()

    if not args.text and not args.image:
        parser.print_help()
        return 1

    import os

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_api_key_here":
        print(
            "Error: GEMINI_API_KEY is not set in .env.\n"
            "Get a free key at https://aistudio.google.com/apikey and paste it into .env.",
            file=sys.stderr,
        )
        return 1

    if args.image is not None and not args.image.is_file():
        print(f"Error: Image file not found: {args.image}", file=sys.stderr)
        return 1

    analyzer = MealAnalyzer(model=args.model)
    result = analyzer.analyze(text=args.text, image_path=args.image)

    if args.json:
        print(result.analysis.model_dump_json(indent=2))
    else:
        print_analysis(result.analysis)

    # Interactive follow-up refinement loop
    if sys.stdin.isatty():
        while True:
            try:
                followup = input("\nRefine meal (or press Enter to finish): ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not followup:
                break
            result = analyzer.refine(result.interaction_id, followup)
            if args.json:
                print(result.analysis.model_dump_json(indent=2))
            else:
                print_analysis(result.analysis)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
