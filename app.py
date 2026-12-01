"""Amazon ASIN Scraper — standalone software (NOT a Chrome extension).

Local Flask web UI on 127.0.0.1:7504. Port of amazon-asin-scraper-v1.3:
the same keywords, filters, relevance engine, ranking and CSV export,
driven by Playwright Chromium instead of a browser extension.

Run:  ./run.sh        (or: venv/bin/python app.py)
Then open http://127.0.0.1:7504 in a browser.
"""

import json
import os
import threading

from flask import Flask, jsonify, render_template, request, Response

from scraper import Scraper, build_csv, copy_text

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(BASE_DIR, "settings.json")
PORT = int(os.environ.get("ASIN_SCRAPER_PORT", "7504"))

app = Flask(__name__)

DEFAULT_SETTINGS = {
    "keyword": "", "count": 5, "minRating": 0, "minReviews": 0, "minSales": 0,
    "minPrice": 0, "maxPrice": 0, "strictRelevance": True, "strictGender": True,
    "excludeAccessories": True, "excludeSponsored": True, "kitchenRelevance": True,
    "negativeKeywords": "",
}

state = {
    "isRunning": False, "isCancelled": False, "status": "Ready to scan...",
    "currentKeyword": "", "page": 1, "collectedCount": 0, "targetCount": 0,
    "totalCollected": 0, "results": [], "lastCsvContent": None,
    "lastCsvFilename": None, "error": None, "block_text": None, "block_url": None,
}
lock = threading.Lock()
scraper = Scraper(state, lock)
worker = None


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        return {**DEFAULT_SETTINGS, **{k: v for k, v in saved.items() if k in DEFAULT_SETTINGS}}
    except (OSError, ValueError):
        return dict(DEFAULT_SETTINGS)


def save_settings(settings):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except OSError:
        pass


def parse_config(data):
    keywords = [k.strip() for k in
                __import__("re").split(r"[\n,]+", data.get("keyword", "")) if k.strip()]
    return {
        "keywords": keywords,
        "count": max(1, min(100, int(data.get("count") or 5))),
        "minRating": float(data.get("minRating") or 0),
        "minReviews": int(data.get("minReviews") or 0),
        "minSales": int(data.get("minSales") or 0),
        "minPrice": float(data.get("minPrice") or 0),
        "maxPrice": float(data.get("maxPrice") or 0),
        "strictRelevance": bool(data.get("strictRelevance", True)),
        "strictGender": bool(data.get("strictGender", True)),
        "excludeAccessories": bool(data.get("excludeAccessories", True)),
        "excludeSponsored": bool(data.get("excludeSponsored", True)),
        "kitchenRelevance": bool(data.get("kitchenRelevance", True)),
        "negativeKeywords": [w.strip() for w in
                             __import__("re").split(r"[\n,]+", data.get("negativeKeywords", ""))
                             if w.strip()],
    }


@app.route("/")
def index():
    return render_template("index.html", settings=load_settings())


@app.route("/api/state")
def api_state():
    with lock:
        return jsonify({k: v for k, v in state.items() if k != "lastCsvContent"})


@app.route("/api/start", methods=["POST"])
def api_start():
    global worker
    with lock:
        if state["isRunning"]:
            return jsonify({"error": "Scraping is already running."}), 400
    data = request.get_json(force=True) or {}
    save_settings({k: data.get(k, v) for k, v in DEFAULT_SETTINGS.items()})
    config = parse_config(data)
    if not config["keywords"]:
        return jsonify({"error": "Please enter at least one keyword."}), 400
    scraper.cancelled = False
    worker = threading.Thread(target=scraper.run, args=(config,), daemon=True)
    worker.start()
    return jsonify({"success": True})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    scraper.stop()
    with lock:
        state["status"] = "Stopping scraper..."
    return jsonify({"success": True})


@app.route("/api/csv")
def api_csv():
    with lock:
        content = state.get("lastCsvContent") or build_csv(state.get("results") or [])
    if not content:
        return jsonify({"error": "No CSV available to download."}), 404
    return Response(content.encode("utf-8"),
                    mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition":
                             'attachment; filename="amazon_products_data.csv"'})


@app.route("/api/copy")
def api_copy():
    with lock:
        text = copy_text(state.get("results") or [])
    return jsonify({"text": text})


@app.route("/api/delete-asin", methods=["POST"])
def api_delete_asin():
    data = request.get_json(force=True) or {}
    asin, keyword = data.get("asin"), data.get("keyword")
    with lock:
        results = state.get("results") or []
        for grp in results:
            if not keyword or grp["keyword"] == keyword:
                grp["items"] = [it for it in grp["items"] if it["asin"] != asin]
        state["results"] = [g for g in results if g.get("items")]
        total = sum(len(g["items"]) for g in state["results"])
        state["totalCollected"] = total
        state["lastCsvContent"] = build_csv(state["results"])
        state["status"] = ("All ASINs removed." if total == 0
                           else f"Removed {asin} ({total} remaining).")
    return jsonify({"success": True, "total": total})


@app.route("/api/delete-keyword", methods=["POST"])
def api_delete_keyword():
    data = request.get_json(force=True) or {}
    keyword = data.get("keyword")
    with lock:
        state["results"] = [g for g in (state.get("results") or [])
                            if g["keyword"] != keyword]
        total = sum(len(g["items"]) for g in state["results"])
        state["totalCollected"] = total
        state["lastCsvContent"] = build_csv(state["results"])
        state["status"] = (f'Removed keyword "{keyword}" ({total} remaining).'
                           if total else "All ASINs removed.")
    return jsonify({"success": True, "total": total})


@app.route("/api/clear", methods=["POST"])
def api_clear():
    with lock:
        state["results"] = []
        state["totalCollected"] = 0
        state["lastCsvContent"] = None
        state["status"] = "All collected ASINs cleared."
    return jsonify({"success": True})


if __name__ == "__main__":
    print(f"Amazon ASIN Scraper running at http://127.0.0.1:{PORT}")
    app.run(host="127.0.0.1", port=PORT, debug=False)
