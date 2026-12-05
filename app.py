"""Amazon ASIN Scraper — standalone software (NOT a Chrome extension).

Local Flask web UI on 127.0.0.1:7504. Port of amazon-asin-scraper-v1.3:
the same keywords, filters, relevance engine, ranking and CSV export,
driven by Playwright Chromium instead of a browser extension.

Run:  ./run.sh        (or: venv/bin/python app.py)
Then open http://127.0.0.1:7504 in a browser.
"""

import json
import os
import re
import shutil
import subprocess
import threading
import webbrowser

from flask import (Flask, jsonify, render_template, request, Response,
                   send_from_directory)

from drive_upload import DriveError, DriveUploader
from scraper import Scraper, build_csv, copy_text, find_duplicate_asins

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(BASE_DIR, "settings.json")
RESULTS_FILE = os.path.join(BASE_DIR, "results.json")
PORT = int(os.environ.get("ASIN_SCRAPER_PORT", "7504"))

app = Flask(__name__)

DEFAULT_SETTINGS = {
    "keyword": "", "count": 5, "minRating": 0, "minReviews": 0, "minSales": 0,
    "minPrice": 0, "maxPrice": 0, "strictRelevance": True, "strictGender": True,
    "excludeAccessories": True, "excludeSponsored": True, "kitchenRelevance": True,
    "showBrowser": False, "usLocation": True,
    "negativeKeywords": "",
    "driveFolderName": "Video Inputs", "driveAutoUpload": False,
    "verifyGate": True, "verifyGateOverride": False,
    "drivePrimaryProject": "",
}

state = {
    "isRunning": False, "isCancelled": False, "status": "Ready to scan...",
    "currentKeyword": "", "page": 1, "collectedCount": 0, "targetCount": 0,
    "totalCollected": 0, "results": [], "lastCsvContent": None,
    "lastCsvFilename": None, "error": None, "block_text": None, "block_url": None,
    "isVerifying": False, "duplicateAsins": {},
    "isDownloadingInputs": False, "inputsProgress": [], "inputsZips": [],
    "driveProjects": [], "driveUploads": {}, "driveUploaded": {},
    "drivePrimaryProject": "",
}
lock = threading.Lock()
worker = None


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        merged = {**DEFAULT_SETTINGS,
                  **{k: v for k, v in saved.items() if k in DEFAULT_SETTINGS}}
        # Bool keys saved as "True"/"False" strings by older builds
        # (showBrowser/usLocation before 2026-12-03) must read back as
        # real booleans — a non-empty string is always truthy.
        for key in _SETTINGS_BOOL:
            value = merged.get(key)
            if isinstance(value, str):
                merged[key] = value.strip().lower() == "true"
        return merged
    except (OSError, ValueError):
        return dict(DEFAULT_SETTINGS)


def save_settings(settings):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except OSError:
        pass


_SETTINGS_NUMERIC = {
    "count": int, "minRating": float, "minReviews": int, "minSales": int,
    "minPrice": float, "maxPrice": float,
}
_SETTINGS_BOOL = ("strictRelevance", "strictGender", "excludeAccessories",
                  "excludeSponsored", "kitchenRelevance", "showBrowser",
                  "usLocation", "driveAutoUpload", "verifyGate",
                  "verifyGateOverride")


def sanitize_settings(data):
    """Keep only known DEFAULT_SETTINGS keys, coerced to their types.
    Unknown keys and unparseable values are dropped, never crash."""
    out = {}
    for key, value in (data or {}).items():
        if key not in DEFAULT_SETTINGS:
            continue
        if key in _SETTINGS_NUMERIC:
            try:
                out[key] = _SETTINGS_NUMERIC[key](value)
            except (TypeError, ValueError):
                continue
        elif key in _SETTINGS_BOOL:
            out[key] = bool(value)
        else:  # keyword, negativeKeywords: strings
            out[key] = "" if value is None else str(value)
    if "count" in out:
        out["count"] = max(1, min(100, out["count"]))
    return out


def save_settings_merged(data):
    """Merge posted settings onto the saved ones and write settings.json.
    Used by both the auto-save endpoint and Start, so a partial post can
    never reset the fields it did not mention back to defaults."""
    merged = {**load_settings(), **sanitize_settings(data)}
    save_settings(merged)
    return merged


def load_results():
    """Last collected keyword groups from results.json. A missing or
    corrupt file means empty results — startup must never crash on it."""
    try:
        with open(RESULTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [g for g in data
                    if isinstance(g, dict) and isinstance(g.get("items"), list)]
    except (OSError, ValueError):
        pass
    return []


def save_results(results):
    """Persist the collected keyword groups to results.json."""
    try:
        with open(RESULTS_FILE, "w", encoding="utf-8") as f:
            json.dump(results or [], f, ensure_ascii=False, indent=2)
    except OSError:
        pass


# Restore the last collected results from the previous session, if any.
state["results"] = load_results()
state["totalCollected"] = sum(len(g.get("items") or [])
                              for g in state["results"])
state["duplicateAsins"] = find_duplicate_asins(state["results"])
def _drive_progress(filename, sent, total, project):
    with lock:
        state["driveUploads"][filename] = {
            "status": "uploading", "sent": sent, "total": total,
            "project": project}


uploader = DriveUploader(BASE_DIR, on_progress=_drive_progress)


def refresh_drive_state():
    settings = load_settings()
    projects = uploader.projects_status(
        settings.get("drivePrimaryProject") or None)
    with lock:
        state["driveProjects"] = projects
        state["driveUploaded"] = uploader.uploads()
        state["drivePrimaryProject"] = next(
            (p["name"] for p in projects if p.get("primary")), "")


def drive_upload_one(filename):
    """Upload one outputs/ zip to Drive; progress + result in state."""
    path = os.path.join(BASE_DIR, "outputs", filename)
    settings = load_settings()
    folder = (settings.get("driveFolderName") or "Video Inputs").strip() \
        or "Video Inputs"
    with lock:
        state["driveUploads"][filename] = {"status": "uploading",
                                           "sent": 0, "total": 0,
                                           "project": ""}
    try:
        result = uploader.upload_file(
            path, folder,
            primary_project=settings.get("drivePrimaryProject") or None)
        with lock:
            state["driveUploads"][filename] = {
                "status": "done", "project": result["project"],
                "fallback": bool(result.get("fallback"))}
            if result.get("fallback"):
                state["status"] = (
                    f"Uploaded {filename} to Google Drive via standby "
                    f"project {result['project']} (primary "
                    f"{result.get('primary')} unavailable).")
            else:
                state["status"] = (f"Uploaded {filename} to Google Drive "
                                   f"({result['project']}).")
    except DriveError as exc:
        with lock:
            state["driveUploads"][filename] = {"status": "failed",
                                               "error": str(exc)}
            state["status"] = f"Drive upload failed for {filename}: {exc}"
    refresh_drive_state()


def _on_zip_ready(filename, zip_path):
    if load_settings().get("driveAutoUpload"):
        drive_upload_one(filename)


scraper = Scraper(state, lock, on_results_changed=save_results,
                  on_zip_ready=_on_zip_ready)
refresh_drive_state()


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
        "showBrowser": bool(data.get("showBrowser", False)),
        "usLocation": bool(data.get("usLocation", True)),
        "negativeKeywords": [w.strip() for w in
                             __import__("re").split(r"[\n,]+", data.get("negativeKeywords", ""))
                             if w.strip()],
    }


@app.route("/favicon.ico")
def favicon():
    """Browsers still request /favicon.ico directly; serve the PNG icon."""
    return app.send_static_file("favicon.png")


@app.route("/")
def index():
    return render_template("index.html", settings=load_settings())


@app.route("/api/state")
def api_state():
    with lock:
        return jsonify({k: v for k, v in state.items() if k != "lastCsvContent"})


@app.route("/api/settings", methods=["POST"])
def api_settings():
    """Auto-save settings as the user edits them (the UI posts here,
    debounced ~500ms). Merges posted keys onto the saved settings;
    unknown keys are ignored. No Start press needed."""
    data = request.get_json(force=True, silent=True) or {}
    merged = save_settings_merged(data)
    return jsonify({"success": True, "settings": merged})


@app.route("/api/start", methods=["POST"])
def api_start():
    global worker
    with lock:
        if (state["isRunning"] or state.get("isVerifying")
                or state.get("isDownloadingInputs")):
            return jsonify({"error": "Scraping is already running."}), 400
    data = request.get_json(force=True) or {}
    save_settings_merged(data)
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
        state["status"] = "Stopping..."
    return jsonify({"success": True})


@app.route("/api/verify", methods=["POST"])
def api_verify():
    """dp-check every collected ASIN: open its Amazon product page,
    compare the live title against its keyword with the same relevance
    engine, and flag ok / mismatch / unavailable / not found. Runs in
    the background like a scrape; verdicts persist in results.json."""
    global worker
    with lock:
        if (state["isRunning"] or state.get("isVerifying")
                or state.get("isDownloadingInputs")):
            return jsonify({"error": "A run is already in progress."}), 400
        if not state.get("results"):
            return jsonify({"error": "No collected ASINs to verify."}), 400
    data = request.get_json(force=True, silent=True) or {}
    save_settings_merged(data)
    config = parse_config({**load_settings(), **data})
    scraper.cancelled = False
    worker = threading.Thread(target=scraper.verify, args=(config,),
                              daemon=True)
    worker.start()
    return jsonify({"success": True})


def _sanitize_jobs(data):
    """Video Inputs jobs from the UI: [{keyword, asins}...]. ASINs are
    validated to the 10-char form and deduped per job; jobs without a
    keyword or any valid ASIN are dropped."""
    jobs = []
    raw = data.get("jobs")
    if not isinstance(raw, list):
        raw = [{"keyword": data.get("keyword", ""),
                "asins": data.get("asins") or []}]
    for job in raw:
        if not isinstance(job, dict):
            continue
        keyword = str(job.get("keyword") or "").strip()
        seen, asins = set(), []
        for a in job.get("asins") or []:
            asin = str(a or "").strip().upper()
            if re.fullmatch(r"[A-Z0-9]{10}", asin) and asin not in seen:
                seen.add(asin)
                asins.append(asin)
        if keyword and asins:
            jobs.append({"keyword": keyword, "asins": asins})
    return jobs


@app.route("/api/download-inputs", methods=["POST"])
def api_download_inputs():
    """Download video-input-template bundles: per keyword+ASINs, fetch
    title/About/Product information/images/video from each dp page,
    write info.txt and zip it into outputs/<keyword>.zip. Runs in the
    background like a scrape; progress lands in state."""
    global worker
    with lock:
        if (state["isRunning"] or state.get("isVerifying")
                or state.get("isDownloadingInputs")):
            return jsonify({"error": "A run is already in progress."}), 400
    data = request.get_json(force=True, silent=True) or {}
    jobs = _sanitize_jobs(data)
    if not jobs:
        return jsonify({"error": "Pick at least one keyword with ASINs."}), 400
    save_settings_merged(data)
    settings = load_settings()
    config = {"jobs": jobs,
              "showBrowser": bool(settings.get("showBrowser", False)),
              "usLocation": bool(settings.get("usLocation", True)),
              "verifyGate": bool(settings.get("verifyGate", True)),
              "verifyGateOverride": bool(settings.get("verifyGateOverride", False)),
              "strictRelevance": bool(settings.get("strictRelevance", True)),
              "strictGender": bool(settings.get("strictGender", True)),
              "excludeAccessories": bool(settings.get("excludeAccessories", True)),
              "kitchenRelevance": bool(settings.get("kitchenRelevance", True)),
              "negativeKeywords": [w.strip() for w in
                                   str(settings.get("negativeKeywords", "")).split(",")
                                   if w.strip()]}
    scraper.cancelled = False
    worker = threading.Thread(target=scraper.download_inputs,
                              args=(config,), daemon=True)
    worker.start()
    return jsonify({"success": True,
                    "total": sum(len(j["asins"]) for j in jobs)})


@app.route("/api/clear-inputs-files", methods=["POST"])
def api_clear_inputs_files():
    """Delete every Video Inputs file in outputs/ (zips + their
    folders) and clear the tab's progress/zip lists."""
    with lock:
        if state.get("isDownloadingInputs"):
            return jsonify({"error": "A download is running — stop it first."}), 400
    outputs = os.path.join(BASE_DIR, "outputs")
    removed = 0
    if os.path.isdir(outputs):
        for name in os.listdir(outputs):
            path = os.path.join(outputs, name)
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
                removed += 1
            except OSError:
                pass
    with lock:
        state["inputsZips"] = []
        state["inputsProgress"] = []
        state["driveUploads"] = {}
        state["status"] = "All Video Inputs files cleared."
    for name in list(uploader.uploads()):
        uploader.forget_upload(name)
    refresh_drive_state()
    return jsonify({"success": True, "removed": removed})


@app.route("/api/delete-input-zip", methods=["POST"])
def api_delete_input_zip():
    """Delete one Video Inputs bundle: the zip and its extracted
    folder in outputs/."""
    with lock:
        if state.get("isDownloadingInputs"):
            return jsonify({"error": "A download is running — stop it first."}), 400
    data = request.get_json(force=True, silent=True) or {}
    name = os.path.basename(str(data.get("filename") or ""))
    if not name.endswith(".zip"):
        return jsonify({"error": "Not a zip file."}), 400
    outputs = os.path.join(BASE_DIR, "outputs")
    zip_path = os.path.join(outputs, name)
    folder = os.path.join(outputs, name[:-4])
    deleted = False
    try:
        if os.path.isfile(zip_path):
            os.remove(zip_path)
            deleted = True
        if os.path.isdir(folder):
            shutil.rmtree(folder)
            deleted = True
    except OSError as exc:
        return jsonify({"error": f"Could not delete: {exc}"}), 500
    uploader.forget_upload(name)
    refresh_drive_state()
    with lock:
        state["inputsZips"] = [z for z in (state.get("inputsZips") or [])
                               if z.get("filename") != name]
        state["status"] = (f"Deleted {name}." if deleted
                           else f"{name} was already gone.")
    return jsonify({"success": True, "deleted": deleted})


@app.route("/api/download-zip/<filename>")
def api_download_zip(filename):
    """Serve a finished Video Inputs zip from outputs/ (basename only,
    .zip only — never a path escape)."""
    name = os.path.basename(filename)
    if not name.endswith(".zip"):
        return jsonify({"error": "Not a zip file."}), 400
    outputs = os.path.join(BASE_DIR, "outputs")
    if not os.path.isfile(os.path.join(outputs, name)):
        return jsonify({"error": "Zip not found."}), 404
    return send_from_directory(outputs, name, as_attachment=True)


@app.route("/api/drive/status")
def api_drive_status():
    refresh_drive_state()
    settings = load_settings()
    with lock:
        return jsonify({
            "projects": state["driveProjects"],
            "uploaded": state["driveUploaded"],
            "uploads": state["driveUploads"],
            "folderName": settings.get("driveFolderName", "Video Inputs"),
            "autoUpload": bool(settings.get("driveAutoUpload", False)),
            "primaryProject": state["drivePrimaryProject"],
            "configuredPrimaryProject":
                settings.get("drivePrimaryProject", ""),
        })


@app.route("/api/drive/connect", methods=["POST"])
def api_drive_connect():
    """Run the Google sign-in flow for one project (opens the system
    browser on this computer; the token is saved locally)."""
    data = request.get_json(force=True, silent=True) or {}
    project = str(data.get("project") or "").strip()
    if not project:
        return jsonify({"error": "No project given."}), 400

    def run():
        with lock:
            state["status"] = (f"Waiting for Google sign-in for "
                               f"'{project}' — finish in the browser tab "
                               f"that opened...")
        try:
            uploader.connect(project)
            with lock:
                state["status"] = f"Google Drive project '{project}' connected."
        except DriveError as exc:
            with lock:
                state["status"] = f"Drive connect failed: {exc}"
        refresh_drive_state()

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"success": True})


@app.route("/api/drive/upload", methods=["POST"])
def api_drive_upload():
    data = request.get_json(force=True, silent=True) or {}
    name = os.path.basename(str(data.get("filename") or ""))
    if not name.endswith(".zip") or not os.path.isfile(
            os.path.join(BASE_DIR, "outputs", name)):
        return jsonify({"error": "Zip not found."}), 404
    threading.Thread(target=drive_upload_one, args=(name,),
                     daemon=True).start()
    return jsonify({"success": True})


@app.route("/api/drive/upload-all", methods=["POST"])
def api_drive_upload_all():
    outputs = os.path.join(BASE_DIR, "outputs")
    done = uploader.uploads()
    pending = []
    if os.path.isdir(outputs):
        pending = [n for n in sorted(os.listdir(outputs))
                   if n.endswith(".zip") and n not in done]
    if not pending:
        return jsonify({"error": "No zip waiting for Drive upload."}), 400

    def run():
        for name in pending:
            drive_upload_one(name)

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"success": True, "count": len(pending)})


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
        state["duplicateAsins"] = find_duplicate_asins(state["results"])
        state["lastCsvContent"] = build_csv(state["results"])
        state["status"] = ("All ASINs removed." if total == 0
                           else f"Removed {asin} ({total} remaining).")
    save_results(state["results"])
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
        state["duplicateAsins"] = find_duplicate_asins(state["results"])
        state["lastCsvContent"] = build_csv(state["results"])
        state["status"] = (f'Removed keyword "{keyword}" ({total} remaining).'
                           if total else "All ASINs removed.")
    save_results(state["results"])
    return jsonify({"success": True, "total": total})


@app.route("/api/clear", methods=["POST"])
def api_clear():
    with lock:
        state["results"] = []
        state["totalCollected"] = 0
        state["duplicateAsins"] = {}
        state["lastCsvContent"] = None
        state["status"] = "All collected ASINs cleared."
    save_results([])
    return jsonify({"success": True})


def open_browser():
    """Open the app tab, the same way Amazon Tube Pro does it.

    The old run.bat/run.sh way (a background shell waiter polling the
    URL) proved unreliable on Windows, so the app opens the tab itself
    1.2 s after starting: first try a known Chrome install path, then
    fall back to the default browser in a new tab. Set
    ASIN_SCRAPER_NO_BROWSER=1 to disable.
    """
    url = f"http://127.0.0.1:{PORT}"
    chrome_paths = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe"),
    ]
    for cp in chrome_paths:
        if cp and os.path.exists(cp):
            try:
                subprocess.Popen([cp, url])
                return
            except Exception:
                pass
    try:
        webbrowser.open(url, new=2)
    except Exception as e:
        print(f"Could not open browser automatically: {e}")


if __name__ == "__main__":
    if not os.environ.get("ASIN_SCRAPER_NO_BROWSER"):
        threading.Timer(1.2, open_browser).start()
    print(f"Amazon ASIN Scraper Software running at http://127.0.0.1:{PORT}")
    app.run(host="127.0.0.1", port=PORT, debug=False)
