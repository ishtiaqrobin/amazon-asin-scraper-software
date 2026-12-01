"""Headless test runner: run a scrape without the web UI.

Usage:
  venv/bin/python test_run.py "Sourdough Starter Kit" "Salsa Bowl Set" "Turkey Baster"
Writes test_result.json and (on success) amazon_products_data.csv next to this file.
Exit code 0 only if at least one ASIN was collected; 2 if Amazon blocked us;
1 on any other error. Never invents ASINs.

Relevance unit tests (no network — pure check_relevance() cases):
  venv/bin/python test_run.py --relevance-tests
Exit code 0 only if every case passes.
"""
import json
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scraper import Scraper, build_csv, check_relevance, copy_text  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# Relevance unit tests (no network). Each case is:
#   (keyword, title, check_relevance kwargs, expected_valid, label)
# Most kitchen cases use strict_relevance=False so the kitchen engine is
# the deciding factor; the synonym case uses strict_relevance=True on
# purpose, and the last two are old-engine regressions.
# ---------------------------------------------------------------------------
RELEVANCE_CASES = [
    ("cast iron skillet", "Lodge Cast Iron Skillet 12 Inch",
     {"strict_relevance": False}, True, "material match pass"),
    ("cast iron skillet", "Stainless Steel Frying Pan 12 Inch",
     {"strict_relevance": False}, False, "material mismatch reject"),
    ("cast iron skillet", "Lodge Skillet 12 Inch Pre-Seasoned",
     {"strict_relevance": False}, True, "no material in title pass"),
    ("chef knife set", "Knife Sharpener 3-Stage Professional",
     {"strict_relevance": False}, False, "knife set vs sharpener reject"),
    ("skillet", "Stainless Steel Frying Pan 12 Inch",
     {"strict_relevance": True}, True, "skillet vs frying pan synonym pass"),
    ("frying pan", "Cast Iron Skillet 12 Inch",
     {"strict_relevance": True}, True, "frying pan vs skillet synonym pass"),
    ("stock pot", "Glass Lid for Stock Pot",
     {"strict_relevance": False}, False, "pot vs lid reject"),
    ("glass pitcher", "Stainless Steel Pitcher 2 Quart",
     {"strict_relevance": False}, False, "pitcher material mismatch reject"),
    ("12 inch skillet", "10 Inch Skillet Set of 12 Pieces",
     {"strict_relevance": True}, False, "capacity mismatch reject"),
    ("cast iron skillet", "Lodge Cast Iron Skillet 10 Inch",
     {"strict_relevance": False}, True, "capacity absent pass"),
    ("dutch oven", "Replacement Lid Knob for Dutch Oven",
     {"strict_relevance": False}, False, "accessory (replacement part) reject"),
    ("cast iron skillet", "Stainless Steel Frying Pan 12 Inch",
     {"strict_relevance": False, "kitchen_relevance": False}, True,
     "kitchen flag OFF behaves like the old engine"),
    ("cast iron skillet", "Lodge Cast Iron Skillet with Silicone Handle",
     {"strict_relevance": False}, True,
     "secondary material after type word passes"),
    ("spice rack", "Spice Rack Organizer for Kitchen",
     {"strict_relevance": False}, True, "holder/organizer not excluded"),
    ("stainless steel thermos", "Glass Thermos Bottle",
     {"strict_relevance": False}, False, "material mismatch thermos reject"),
    ("4-pack silicone spatula", "Silicone Spatula 6-Pack",
     {"strict_relevance": False}, False, "pack count mismatch reject"),
    ("2 quart saucepan", "Stainless Steel Saucepan 2 Quart",
     {"strict_relevance": False}, True, "capacity match pass"),
    ("walking shoes for men", "Men's Walking Shoes",
     {}, True, "shoe regression pass"),
    ("walking shoes for men", "Women's Running Shoes",
     {}, False, "shoe regression gender reject"),
]


def run_relevance_tests():
    """Run RELEVANCE_CASES against check_relevance(). Returns exit code."""
    passed = 0
    for i, (keyword, title, kwargs, expected, label) in enumerate(
            RELEVANCE_CASES, 1):
        valid, reason = check_relevance(keyword, title, **kwargs)
        ok = valid == expected
        passed += ok
        status = "PASS" if ok else "FAIL"
        detail = "" if ok else (f" (got valid={valid}, reason={reason!r})")
        print(f"[{i:02d}] {status} {label}: {keyword!r} vs {title!r}{detail}")
    total = len(RELEVANCE_CASES)
    print(f"RELEVANCE TESTS: {passed}/{total} passed")
    return 0 if passed == total else 1


def main():
    args = sys.argv[1:]
    if args and args[0] == "--relevance-tests":
        return run_relevance_tests()
    keywords = args or ["Sourdough Starter Kit", "Salsa Bowl Set", "Turkey Baster"]
    config = {"keywords": keywords, "count": 5, "minRating": 0, "minReviews": 0,
              "minSales": 0, "minPrice": 0, "maxPrice": 0, "strictRelevance": True,
              "strictGender": True, "excludeAccessories": True,
              "excludeSponsored": True, "kitchenRelevance": True,
              "negativeKeywords": []}
    state = {"isRunning": False, "results": [], "totalCollected": 0,
             "status": "", "error": None, "block_text": None, "block_url": None}
    scraper = Scraper(state, threading.Lock())
    scraper.run(config)
    result = {"keywords": keywords, "status": state.get("status"),
              "error": state.get("error"), "block_url": state.get("block_url"),
              "block_text": state.get("block_text"),
              "totalCollected": state.get("totalCollected", 0),
              "results": state.get("results") or []}
    with open(os.path.join(BASE, "test_result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    csv_content = build_csv(result["results"])
    if csv_content:
        with open(os.path.join(BASE, "amazon_products_data.csv"), "w",
                  encoding="utf-8-sig", newline="") as f:
            # build_csv already includes the BOM; write raw
            f.write(csv_content)
    print(copy_text(result["results"]) or "(no ASINs collected)")
    print(f"STATUS: {state.get('status')}")
    if state.get("block_text"):
        print("BLOCKED BY AMAZON — see test_result.json for the exact page text")
        return 2
    return 0 if result["totalCollected"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
