"""Headless test runner: run a scrape without the web UI.

Usage:
  venv/bin/python test_run.py "Sourdough Starter Kit" "Salsa Bowl Set" "Turkey Baster"
Writes test_result.json and (on success) amazon_products_data.csv next to this file.
Exit code 0 only if at least one ASIN was collected; 2 if Amazon blocked us;
1 on any other error. Never invents ASINs.
"""
import json
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scraper import Scraper, build_csv, copy_text  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))


def main():
    keywords = sys.argv[1:] or ["Sourdough Starter Kit", "Salsa Bowl Set", "Turkey Baster"]
    config = {"keywords": keywords, "count": 5, "minRating": 0, "minReviews": 0,
              "minSales": 0, "minPrice": 0, "maxPrice": 0, "strictRelevance": True,
              "strictGender": True, "excludeAccessories": True,
              "excludeSponsored": True, "negativeKeywords": []}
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
