"""Amazon ASIN Scraper — standalone software (NOT a Chrome extension).

Local Flask web UI on 127.0.0.1:7504. Port of amazon-asin-scraper-v1.3:
the same keywords, filters, relevance engine, ranking and CSV export,
driven by Playwright Chromium instead of a browser extension.

Run:  ./run.sh        (or: venv/bin/python app.py)
Then open http://127.0.0.1:7504 in a browser.
"""

import json
import os
import queue as _queue
import re
import shutil
import subprocess
import threading
import webbrowser

from flask import (Flask, jsonify, render_template, request, Response,
                   send_from_directory)

from drive_upload import DriveError, DriveUploader, UploadCancelled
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
    "inputJobs": [],
}

state = {
    "isRunning": False, "isCancelled": False, "status": "Ready to scan...",
    "currentKeyword": "", "page": 1, "collectedCount": 0, "targetCount": 0,
    "totalCollected": 0, "results": [], "lastCsvContent": None,
    "lastCsvFilename": None, "error": None, "block_text": None, "block_url": None,
    "isVerifying": False, "duplicateAsins": {},
    "isDownloadingInputs": False, "inputsProgress": [], "inputsZips": [],
    "driveProjects": [], "driveUploads": {}, "driveUploaded": {},
    "drivePrimaryProject": "", "driveStatus": "",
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


def _sanitize_input_jobs(value):
    """Selected Video Inputs jobs: [{keyword, asins: [{asin, checked}]}].

    Malformed entries are dropped, duplicate keywords/ASINs removed
    and sizes capped, so settings.json stays small and loadable no
    matter what the UI (or anything else) posts."""
    jobs = []
    seen_keywords = set()
    if not isinstance(value, list):
        return jobs
    for item in value[:100]:
        if not isinstance(item, dict):
            continue
        keyword = str(item.get("keyword") or "").strip()[:200]
        if not keyword or keyword in seen_keywords:
            continue
        asins = []
        seen_asins = set()
        raw_asins = item.get("asins")
        if isinstance(raw_asins, list):
            for entry in raw_asins[:50]:
                if isinstance(entry, dict):
                    asin = str(entry.get("asin") or "").strip()[:20]
                    checked = bool(entry.get("checked"))
                else:
                    asin = str(entry or "").strip()[:20]
                    checked = True
                if not asin or asin in seen_asins:
                    continue
                seen_asins.add(asin)
                asins.append({"asin": asin, "checked": checked})
        if not asins:
            continue
        seen_keywords.add(keyword)
        jobs.append({"keyword": keyword, "asins": asins})
    return jobs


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
        elif key == "inputJobs":
            out[key] = _sanitize_input_jobs(value)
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


# -- Drive upload queue -------------------------------------------------
# One worker thread uploads zips one at a time, each from a snapshot
# copy, so a re-download can atomically replace a zip without
# corrupting an in-flight upload and the same zip can never upload
# twice at once. Uploads are cancellable between chunks.
_upload_queue = _queue.Queue()
_upload_lock = threading.Lock()
_upload_active = {}       # filename -> {"cancel": bool}
_upload_queued = set()
_upload_cancelled = set()
_upload_worker_started = False


def _upload_is_current(filename):
    """True when Drive already holds this exact zip version
    (registry size + mtime match the file on disk), so a
    re-downloaded same-name zip is never mistaken for uploaded."""
    reg = uploader.uploads().get(filename)
    if not reg:
        return False
    try:
        st = os.stat(os.path.join(BASE_DIR, "outputs", filename))
    except OSError:
        return False
    if reg.get("size") != st.st_size:
        return False
    mtime = reg.get("mtime")
    return mtime is None or abs(float(mtime) - st.st_mtime) < 1.0


def _upload_busy(filename=None):
    with _upload_lock:
        if filename is None:
            return bool(_upload_active or _upload_queued)
        return filename in _upload_active or filename in _upload_queued


def _set_drive_status(text):
    with lock:
        state["driveStatus"] = text


def _upload_cancel_requested(filename):
    with _upload_lock:
        active = _upload_active.get(filename)
        return bool(active and active.get("cancel"))


def drive_upload_one(filename):
    """Upload one outputs/ zip to Drive (queue worker only).
    Uploads a snapshot copy; every outcome ends in a terminal
    state, never stuck on "uploading"."""
    path = os.path.join(BASE_DIR, "outputs", filename)
    settings = load_settings()
    folder = (settings.get("driveFolderName") or "Video Inputs").strip() \
        or "Video Inputs"
    snapshot = os.path.join(BASE_DIR, "outputs",
                            f".upload-snapshot-{filename}")
    try:
        st = os.stat(path)
        total, mtime = st.st_size, st.st_mtime
        shutil.copyfile(path, snapshot)
    except OSError as exc:
        with lock:
            state["driveUploads"][filename] = {
                "status": "failed", "error": f"Zip not readable: {exc}"}
        _set_drive_status(
            f"Drive upload failed for {filename}: zip not readable.")
        refresh_drive_state()
        return
    with lock:
        # Total from the start so the UI can show MB sent/total
        # immediately, before the first chunk reports progress.
        state["driveUploads"][filename] = {"status": "uploading",
                                           "sent": 0, "total": total,
                                           "project": ""}
    try:
        result = uploader.upload_file(
            snapshot, folder,
            primary_project=settings.get("drivePrimaryProject") or None,
            should_cancel=lambda: _upload_cancel_requested(filename),
            record_name=filename)
        uploader.record_upload_meta(filename, mtime)
        with lock:
            state["driveUploads"][filename] = {
                "status": "done", "project": result["project"],
                "fallback": bool(result.get("fallback"))}
        if result.get("fallback"):
            _set_drive_status(
                f"Uploaded {filename} to Google Drive via standby "
                f"project {result['project']} (primary "
                f"{result.get('primary')} unavailable).")
        else:
            _set_drive_status(f"Uploaded {filename} to Google Drive "
                              f"({result['project']}).")
    except UploadCancelled:
        with lock:
            state["driveUploads"][filename] = {"status": "cancelled"}
        _set_drive_status(f"Drive upload cancelled for {filename}.")
    except DriveError as exc:
        with lock:
            state["driveUploads"][filename] = {"status": "failed",
                                               "error": str(exc)}
        _set_drive_status(f"Drive upload failed for {filename}: {exc}")
    except Exception as exc:  # noqa: BLE001 - terminal state, never stuck
        with lock:
            state["driveUploads"][filename] = {"status": "failed",
                                               "error": str(exc)}
        _set_drive_status(f"Drive upload failed for {filename}: {exc}")
    finally:
        try:
            os.remove(snapshot)
        except OSError:
            pass
    refresh_drive_state()


def _upload_worker():
    while True:
        filename = _upload_queue.get()
        with _upload_lock:
            _upload_queued.discard(filename)
            cancelled = filename in _upload_cancelled
            _upload_cancelled.discard(filename)
            if not cancelled:
                _upload_active[filename] = {"cancel": False}
        if cancelled:
            with lock:
                state["driveUploads"][filename] = {"status": "cancelled"}
            _set_drive_status(
                f"Drive upload cancelled for {filename}.")
            continue
        try:
            drive_upload_one(filename)
        finally:
            with _upload_lock:
                _upload_active.pop(filename, None)


def _enqueue_upload(filename):
    """Queue a zip for Drive upload. Returns False when it is
    already queued or uploading (never uploaded twice at once)."""
    global _upload_worker_started
    with _upload_lock:
        if filename in _upload_active or filename in _upload_queued:
            return False
        _upload_queued.add(filename)
        _upload_cancelled.discard(filename)
        start = not _upload_worker_started
        _upload_worker_started = True
    with lock:
        state["driveUploads"][filename] = {"status": "queued",
                                           "sent": 0, "total": 0,
                                           "project": ""}
    if start:
        threading.Thread(target=_upload_worker, daemon=True).start()
    _upload_queue.put(filename)
    return True


def _cancel_upload(filename):
    with _upload_lock:
        if filename in _upload_queued:
            _upload_cancelled.add(filename)
        elif filename in _upload_active:
            _upload_active[filename]["cancel"] = True
            return True
        else:
            return False
    with lock:
        state["driveUploads"][filename] = {"status": "cancelled"}
    _set_drive_status(f"Drive upload cancelled for {filename}.")
    return True


def _on_zip_ready(filename, zip_path, complete=True):
    if not load_settings().get("driveAutoUpload"):
        return
    if not complete:
        _set_drive_status(
            f"Auto-upload skipped for {filename} (incomplete zip).")
        return
    if _enqueue_upload(filename):
        _set_drive_status(f"Queued {filename} for Google Drive upload.")


def scan_inputs_zips():
    """Zip list from disk truth: every outputs/*.zip with its
    products.json outcome, so restarts and re-runs never hide
    existing bundles."""
    outputs = os.path.join(BASE_DIR, "outputs")
    entries = []
    if not os.path.isdir(outputs):
        return entries
    for name in sorted(os.listdir(outputs)):
        if not name.endswith(".zip") or name.startswith("."):
            continue
        slug = name[:-4]
        keyword, products, outcome = slug, 0, "legacy"
        try:
            with open(os.path.join(outputs, slug, "products.json"),
                      encoding="utf-8") as f:
                data = json.load(f)
            keyword = data.get("keyword") or slug
            products = len(data.get("products") or [])
            outcome = data.get("outcome") or "legacy"
        except (OSError, ValueError):
            pass
        try:
            size = os.path.getsize(os.path.join(outputs, name))
        except OSError:
            size = 0
        entries.append({"keyword": keyword, "filename": name,
                        "products": products,
                        "complete": outcome == "complete",
                        "outcome": outcome, "size": size})
    return entries


def _cleanup_temp_bundles():
    """Remove temp bundle leftovers from a crashed run; restore a
    parked .old folder when its slug folder never came back."""
    outputs = os.path.join(BASE_DIR, "outputs")
    if not os.path.isdir(outputs):
        return
    for name in list(os.listdir(outputs)):
        path = os.path.join(outputs, name)
        if name.startswith(".upload-snapshot-"):
            try:
                os.remove(path)
            except OSError:
                pass
        elif name.startswith(".tmp-"):
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    os.remove(path)
                except OSError:
                    pass
        elif name.startswith(".old-"):
            m = re.match(r"^\.old-(.+)-\d{14}-\d+$", name)
            final = os.path.join(outputs, m.group(1)) if m else None
            if final and not os.path.isdir(final):
                try:
                    os.replace(path, final)
                    continue
                except OSError:
                    pass
            shutil.rmtree(path, ignore_errors=True)


scraper = Scraper(state, lock, on_results_changed=save_results,
                  on_zip_ready=_on_zip_ready)
refresh_drive_state()
_cleanup_temp_bundles()
with lock:
    state["inputsZips"] = scan_inputs_zips()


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
    with lock:
        # Set the busy flag here, not in the worker thread, so a
        # second rapid start can never slip through the guard.
        state["isRunning"] = True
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
    with lock:
        state["isVerifying"] = True
    worker = threading.Thread(target=scraper.verify, args=(config,),
                              daemon=True)
    worker.start()
    return jsonify({"success": True})


def _sanitize_jobs(data):
    """Video Inputs jobs from the UI: [{keyword, asins}...]. ASINs are
    validated to the 10-char form and deduped per job; duplicate
    keywords merge into one job; jobs without a keyword or any
    valid ASIN are dropped."""
    merged, order = {}, []
    raw = data.get("jobs")
    if not isinstance(raw, list):
        raw = [{"keyword": data.get("keyword", ""),
                "asins": data.get("asins") or []}]
    for job in raw:
        if not isinstance(job, dict):
            continue
        keyword = str(job.get("keyword") or "").strip()
        if not keyword:
            continue
        key = keyword.lower()
        if key not in merged:
            merged[key] = {"keyword": keyword, "asins": []}
            order.append(key)
        seen = set(merged[key]["asins"])
        for a in job.get("asins") or []:
            asin = str(a or "").strip().upper()
            if re.fullmatch(r"[A-Z0-9]{10}", asin) and asin not in seen:
                seen.add(asin)
                merged[key]["asins"].append(asin)
    return [merged[k] for k in order if merged[k]["asins"]]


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
    with lock:
        state["isDownloadingInputs"] = True
        state["status"] = "Starting Video Inputs download..."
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
    if _upload_busy():
        return jsonify({"error": "A Drive upload is running — cancel it first."}), 409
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
        state["driveStatus"] = ""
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
    if _upload_busy(name):
        return jsonify({"error": "That zip is uploading to Drive — cancel the upload first."}), 409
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
    queued = _enqueue_upload(name)
    return jsonify({"success": True, "already": not queued})


@app.route("/api/drive/upload-all", methods=["POST"])
def api_drive_upload_all():
    pending = [z["filename"] for z in scan_inputs_zips()
               if not _upload_is_current(z["filename"])
               and not _upload_busy(z["filename"])]
    if not pending:
        return jsonify({"error": "No zip waiting for Drive upload."}), 400
    count = sum(1 for name in pending if _enqueue_upload(name))
    return jsonify({"success": True, "count": count})


@app.route("/api/drive/cancel", methods=["POST"])
def api_drive_cancel():
    data = request.get_json(force=True, silent=True) or {}
    name = os.path.basename(str(data.get("filename") or ""))
    if not name or not _cancel_upload(name):
        return jsonify({"error": "That zip is not uploading."}), 404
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
