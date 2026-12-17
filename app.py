"""Amazon ASIN Scraper — standalone software (NOT a Chrome extension).

Local Flask web UI on 127.0.0.1:7504. Port of amazon-asin-scraper-v1.3:
the same keywords, filters, relevance engine, ranking and CSV export,
driven by Playwright Chromium instead of a browser extension.

Run:  ./run.sh        (or: venv/bin/python app.py)
Then open http://127.0.0.1:7504 in a browser.
"""

import datetime
import json
import os
import queue as _queue
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser

from flask import (Flask, jsonify, render_template, request, Response,
                   send_from_directory)

import auto_collect as ac
import post_data as pd
from drive_upload import DriveError, DriveUploader, UploadCancelled
from scraper import (Scraper, applog, build_csv, copy_text,
                     find_duplicate_asins)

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
    # Verify runs headed by default (2026-12-16 anti-block):
    # headless dp bursts drew direct blocks; collect/scraper
    # keep the showBrowser toggle above.
    "verifyShowBrowser": True,
    "negativeKeywords": "",
    "driveFolderName": "Video Inputs", "driveAutoUpload": False,
    "verifyGate": True, "verifyGateOverride": False,
    # Post Data resume (2026-12-14): reuse ASINs already complete in
    # the previous zip for the same keyword instead of re-fetching
    # every dp page. This is what keeps repeat runs out of Amazon's
    # human-verification checkpoint.
    "postDataReuse": True,
    # Post Data draft (2026-12-16 shortcuts): the tab's form state
    # persists across reload/restart like every other tab's inputs.
    "postDataSite": "sweeppick", "postDataType": "roundup",
    "postDataKeyword": "", "postDataAsins": "",
    "postVerifyAsins": "",
    # Optional ASIN target count (0 = off); preset per post type in
    # the UI (roundup 9 / review 1 / comparison 2 / guide 0).
    "postDataTarget": 9,
    # Auto-upload the finished post-data zip to Drive (default OFF;
    # duplicate-filename guard in the UI, see index.html).
    "postDataAutoUpload": False,
    "drivePrimaryProject": "",
    "inputJobs": [],
    # Video Inputs manual draft (2026-12-16 tabs shortcuts):
    # keyword + ASIN box persist across reload/restart.
    "manualKeyword": "", "manualAsins": "",
    # Auto Collect (Phase A): per-channel config + per-run keyword
    # cap. A pre-auto-collect settings.json has neither key and
    # migrates to the defaults (Smart Picks enabled, Neat Habitat
    # present but disabled/not connected).
    "channels": ac.DEFAULT_CHANNELS,
    "autoCollectMaxKeywords": 25,
    # Auto Collect scheduler (Phase B): nightly run at a PC-local
    # time (default 21:30, after the 21:00 keyword cron) with
    # catch-up on start. A pre-Phase-B settings.json migrates to
    # these defaults.
    "autoCollectSchedule": ac.DEFAULT_SCHEDULE,
}

# When this process started — the scheduler's catch-up rule keys
# off it (an app that only started after tonight's window may
# still fire once; an app that sat busy through the window may
# not). Tests monkeypatch it.
APP_STARTED_AT = datetime.datetime.now()

state = {
    "isRunning": False, "isCancelled": False, "status": "Ready to scan...",
    "currentKeyword": "", "page": 1, "collectedCount": 0, "targetCount": 0,
    "totalCollected": 0, "results": [], "lastCsvContent": None,
    "lastCsvFilename": None, "error": None, "block_text": None, "block_url": None,
    "isVerifying": False, "duplicateAsins": {},
    "isDownloadingInputs": False, "inputsProgress": [], "inputsZips": [],
    "isCollectingPostData": False, "postDataProgress": [],
    "postDataZips": [], "postDataStatus": "", "postDataUploads": {},
    "isVerifyingPostData": False, "postDataVerifyResults": [],
    "postDataVerifyStatus": "",
    "driveProjects": [], "driveUploads": {}, "driveUploaded": {},
    "drivePrimaryProject": "", "driveStatus": "",
    "autoCollect": {"running": False, "status": "", "channels": [],
                    "schedule": {}, "log": [], "runSource": ""},
    "jobQueue": [], "queuePaused": False, "currentJob": "",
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
        merged["channels"] = ac.sanitize_channels(
            merged.get("channels"))
        # Migration: a pre-channel install's custom Drive folder
        # name becomes the Smart Picks channel's zip folder.
        if "channels" not in saved:
            smart = ac.channel_by_id(merged["channels"],
                                     "smart-picks")
            if smart and merged.get("driveFolderName"):
                smart["zip_folder_name"] = merged["driveFolderName"]
        try:
            merged["autoCollectMaxKeywords"] = max(
                1, min(100, int(merged.get(
                    "autoCollectMaxKeywords") or 25)))
        except (TypeError, ValueError):
            merged["autoCollectMaxKeywords"] = 25
        merged["autoCollectSchedule"] = ac.sanitize_schedule(
            merged.get("autoCollectSchedule"))
        # Post Data draft keys: a hand-edited/corrupt settings.json
        # must not break the tab's selects or target input.
        if merged.get("postDataSite") not in pd.SITES:
            merged["postDataSite"] = "sweeppick"
        if merged.get("postDataType") not in pd.POST_TYPES:
            merged["postDataType"] = "roundup"
        for key, cap in (("postDataKeyword", 200),
                         ("postDataAsins", 5000),
                         ("postVerifyAsins", 8000),
                         ("manualKeyword", 200),
                         ("manualAsins", 5000)):
            value = merged.get(key)
            merged[key] = "" if value is None else str(value)[:cap]
        try:
            merged["postDataTarget"] = max(
                0, min(50, int(merged.get("postDataTarget") or 0)))
        except (TypeError, ValueError):
            merged["postDataTarget"] = 0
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
                  "verifyGateOverride", "postDataReuse",
                  "postDataAutoUpload")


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
        elif key == "channels":
            out[key] = ac.sanitize_channels(value)
        elif key == "autoCollectMaxKeywords":
            try:
                out[key] = max(1, min(100, int(value)))
            except (TypeError, ValueError):
                continue
        elif key == "autoCollectSchedule":
            out[key] = ac.sanitize_schedule(value)
        elif key == "postDataSite":
            out[key] = value if value in pd.SITES else "sweeppick"
        elif key == "postDataType":
            out[key] = value if value in pd.POST_TYPES else "roundup"
        elif key == "postDataTarget":
            try:
                out[key] = max(0, min(50, int(value)))
            except (TypeError, ValueError):
                continue
        elif key in ("postDataKeyword", "postDataAsins",
                     "postVerifyAsins", "manualKeyword",
                     "manualAsins"):
            cap = {"postDataKeyword": 200, "postDataAsins": 5000,
                   "postVerifyAsins": 8000, "manualKeyword": 200,
                   "manualAsins": 5000}[key]
            out[key] = ("" if value is None else str(value))[:cap]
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
    # The uploader reports the Drive filename; upload state is
    # keyed by outputs-relative path (channel zips live in
    # subfolders), so resolve to the active upload's key.
    with _upload_lock:
        key = next((k for k in _upload_active
                    if k == filename
                    or k.endswith("/" + filename)), None)
    if key is None:
        # Report/Post-Data uploads also fire progress; without an
        # active zip upload there is no row to update. Creating
        # one here left a permanent "1 uploading" ghost with no
        # visible row (2026-12-17).
        return
    with lock:
        state["driveUploads"][key] = {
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


def _norm_relpath(relpath):
    """Outputs-relative zip path with forward slashes, always.
    Windows os.path.relpath yields backslashes; the disk scan and
    the UI use forward slashes, and upload state keyed by the
    backslash form never matched the zip row (no Drive badge,
    On Drive filter empty — 2026-12-17). Every upload-state key
    goes through here."""
    return str(relpath or "").replace("\\", "/").strip("/")


def _outputs_root():
    return os.path.join(BASE_DIR, "outputs")


def _zip_abspath(relpath):
    """Absolute path for an outputs-relative zip path
    ("foo.zip" legacy root, "smart-picks/foo.zip" channel).
    Returns None for anything escaping outputs/."""
    rel = _norm_relpath(relpath)
    if not rel or ".." in rel.split("/"):
        return None
    path = os.path.normpath(os.path.join(_outputs_root(), rel))
    if os.path.commonpath([path, _outputs_root()]) != _outputs_root():
        return None
    return path


def _channel_settings(channel_id, settings=None):
    settings = settings or load_settings()
    return ac.channel_by_id(settings.get("channels") or [],
                            channel_id or "smart-picks")


def _channel_project_names(channel):
    projects = (channel or {}).get("drive_projects") or []
    return projects or None


def _channel_primary_project(channel, settings=None):
    settings = settings or load_settings()
    if (channel or {}).get("id") == "smart-picks":
        return settings.get("drivePrimaryProject") or None
    return None


def _channel_for_relpath(relpath, settings=None):
    parts = _norm_relpath(relpath).split("/")
    if len(parts) > 1:
        channel = _channel_settings(parts[0], settings)
        if channel:
            return channel
    return _channel_settings("smart-picks", settings)


def _upload_is_current(relpath):
    """True when Drive already holds this exact zip version
    (registry size + mtime match the file on disk), so a
    re-downloaded same-name zip is never mistaken for uploaded.
    Legacy root zips keep their filename registry key."""
    relpath = _norm_relpath(relpath)
    reg = uploader.uploads().get(relpath) \
        or uploader.uploads().get(os.path.basename(relpath))
    if not reg:
        return False
    path = _zip_abspath(relpath)
    if not path:
        return False
    try:
        st = os.stat(path)
    except OSError:
        return False
    if reg.get("size") != st.st_size:
        return False
    mtime = reg.get("mtime")
    return mtime is None or abs(float(mtime) - st.st_mtime) < 1.0


def _upload_busy(relpath=None):
    with _upload_lock:
        if relpath is None:
            return bool(_upload_active or _upload_queued)
        relpath = _norm_relpath(relpath)
        return relpath in _upload_active or relpath in _upload_queued


def _set_drive_status(text):
    applog(text)
    with lock:
        state["driveStatus"] = text


def _upload_cancel_requested(filename):
    with _upload_lock:
        active = _upload_active.get(_norm_relpath(filename))
        return bool(active and active.get("cancel"))


def drive_upload_one(relpath, channel_id="smart-picks",
                     replace=False):
    """Upload one outputs/ zip to its channel's Drive folder
    (queue worker only). Uploads a snapshot copy; every outcome
    ends in a terminal state, never stuck on "uploading"."""
    relpath = _norm_relpath(relpath)
    filename = os.path.basename(relpath)
    path = _zip_abspath(relpath)
    settings = load_settings()
    channel = _channel_settings(channel_id, settings) \
        or _channel_for_relpath(relpath, settings)
    folder = ((channel or {}).get("zip_folder_name")
              or settings.get("driveFolderName")
              or "Video Inputs").strip() or "Video Inputs"
    snapshot = os.path.join(
        os.path.dirname(path) if path else _outputs_root(),
        f".upload-snapshot-{filename}")
    try:
        st = os.stat(path)
        total, mtime = st.st_size, st.st_mtime
        shutil.copyfile(path, snapshot)
    except (OSError, TypeError) as exc:
        with lock:
            state["driveUploads"][relpath] = {
                "status": "failed", "error": f"Zip not readable: {exc}"}
        _set_drive_status(
            f"Drive upload failed for {filename}: zip not readable.")
        _refresh_zip_drive_state()
        return
    with lock:
        # Total from the start so the UI can show MB sent/total
        # immediately, before the first chunk reports progress.
        state["driveUploads"][relpath] = {"status": "uploading",
                                          "sent": 0, "total": total,
                                          "project": ""}
    try:
        if replace:
            # Recollect: trash the old same-name zip first so the
            # folder keeps exactly one (the new) zip per keyword.
            # Best effort — a trash failure still uploads.
            try:
                uploader.trash_same_name(
                    folder, filename,
                    primary_project=_channel_primary_project(
                        channel, settings),
                    project_names=_channel_project_names(channel))
            except Exception:
                pass
        result = uploader.upload_file(
            snapshot, folder,
            primary_project=_channel_primary_project(channel,
                                                     settings),
            should_cancel=lambda: _upload_cancel_requested(relpath),
            record_name=filename,
            project_names=_channel_project_names(channel),
            registry_key=relpath)
        uploader.record_upload_meta(relpath, mtime)
        with lock:
            state["driveUploads"][relpath] = {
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
            state["driveUploads"][relpath] = {"status": "cancelled"}
        _set_drive_status(f"Drive upload cancelled for {filename}.")
    except DriveError as exc:
        with lock:
            state["driveUploads"][relpath] = {"status": "failed",
                                              "error": str(exc)}
        _set_drive_status(f"Drive upload failed for {filename}: {exc}")
    except Exception as exc:  # noqa: BLE001 - terminal state, never stuck
        with lock:
            state["driveUploads"][relpath] = {"status": "failed",
                                              "error": str(exc)}
        _set_drive_status(f"Drive upload failed for {filename}: {exc}")
    finally:
        try:
            os.remove(snapshot)
        except OSError:
            pass
    _refresh_zip_drive_state()


def _upload_worker():
    while True:
        relpath, channel_id, replace = _upload_queue.get()
        with _upload_lock:
            _upload_queued.discard(relpath)
            cancelled = relpath in _upload_cancelled
            _upload_cancelled.discard(relpath)
            if not cancelled:
                _upload_active[relpath] = {"cancel": False}
        if cancelled:
            with lock:
                state["driveUploads"][relpath] = {"status": "cancelled"}
            _set_drive_status(
                f"Drive upload cancelled for "
                f"{os.path.basename(relpath)}.")
            continue
        try:
            drive_upload_one(relpath, channel_id, replace=replace)
        except Exception as exc:  # never let the worker die
            applog(f"Drive upload worker error for {relpath}: "
                   f"{type(exc).__name__}: {exc}")
            with lock:
                state["driveUploads"][relpath] = {
                    "status": "failed", "error": str(exc)}
        finally:
            with _upload_lock:
                _upload_active.pop(relpath, None)


def _enqueue_upload(relpath, channel_id="smart-picks",
                    replace=False):
    """Queue a zip for Drive upload to its channel's folder.
    Returns False when it is already queued or uploading (never
    uploaded twice at once)."""
    global _upload_worker_started
    relpath = _norm_relpath(relpath)
    with _upload_lock:
        if relpath in _upload_active or relpath in _upload_queued:
            return False
        _upload_queued.add(relpath)
        _upload_cancelled.discard(relpath)
        start = not _upload_worker_started
        _upload_worker_started = True
    with lock:
        state["driveUploads"][relpath] = {"status": "queued",
                                          "sent": 0, "total": 0,
                                          "project": ""}
    if start:
        threading.Thread(target=_upload_worker, daemon=True).start()
    _upload_queue.put((relpath, channel_id, replace))
    applog(f"Drive upload queued: {relpath} [{channel_id}]")
    return True


def _cancel_upload(relpath):
    relpath = _norm_relpath(relpath)
    with _upload_lock:
        if relpath in _upload_queued:
            _upload_cancelled.add(relpath)
        elif relpath in _upload_active:
            _upload_active[relpath]["cancel"] = True
            return True
        else:
            return False
    with lock:
        state["driveUploads"][relpath] = {"status": "cancelled"}
    _set_drive_status(
        f"Drive upload cancelled for {os.path.basename(relpath)}.")
    return True


def _on_zip_ready(filename, zip_path, complete=True, channel_id=""):
    """Auto-upload hook. Manual downloads honour the Auto-upload
    toggle exactly as before; Auto Collect zips (channel_id set)
    always upload when complete — that is the point of the run."""
    relpath = _norm_relpath(
        os.path.relpath(zip_path, _outputs_root()))
    if channel_id:
        # Auto Collect enqueues via on_zip_complete (with the
        # recollect replace flag); enqueueing here too lost the
        # replace flag and could double-upload.
        with lock:
            state["inputsZips"] = scan_inputs_zips()
        return
    if not complete:
        _set_drive_status(
            f"Auto-upload skipped for {filename} (incomplete zip).")
        return
    if not channel_id and not load_settings().get("driveAutoUpload"):
        return
    if _enqueue_upload(relpath, channel_id or "smart-picks"):
        _set_drive_status(f"Queued {filename} for Google Drive upload.")


def scan_inputs_zips():
    """Zip list from disk truth: every zip in outputs/ (legacy
    flat layout) and outputs/<channel-id>/ (Auto Collect), each
    with its products.json outcome, so restarts and re-runs never
    hide existing bundles. Entries carry relpath + channel."""
    outputs = _outputs_root()
    entries = []
    if not os.path.isdir(outputs):
        return entries
    channel_ids = {c["id"] for c in
                   load_settings().get("channels") or []}
    dirs = [("", outputs)]
    for name in sorted(os.listdir(outputs)):
        path = os.path.join(outputs, name)
        if os.path.isdir(path) and not name.startswith(".") \
                and name in channel_ids:
            dirs.append((name, path))
    for channel_id, folder in dirs:
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".zip") or name.startswith("."):
                continue
            slug = name[:-4]
            keyword, products, outcome = slug, 0, "legacy"
            try:
                with open(os.path.join(folder, slug,
                                       "products.json"),
                          encoding="utf-8") as f:
                    data = json.load(f)
                keyword = data.get("keyword") or slug
                products = len(data.get("products") or [])
                outcome = data.get("outcome") or "legacy"
            except (OSError, ValueError):
                pass
            try:
                size = os.path.getsize(os.path.join(folder, name))
            except OSError:
                size = 0
            relpath = f"{channel_id}/{name}" if channel_id else name
            # On-Drive truth on the entry itself (registry size +
            # mtime match this exact file), so the badge and the
            # On Drive filter read the same flag after a rescan,
            # a restart, or an upload completing mid-run.
            reg = uploader.uploads().get(relpath) \
                or uploader.uploads().get(name) or {}
            entries.append({"keyword": keyword, "filename": name,
                            "relpath": relpath,
                            "channel": channel_id or "smart-picks",
                            "products": products,
                            "complete": outcome == "complete",
                            "outcome": outcome, "size": size,
                            "onDrive": _upload_is_current(relpath),
                            "driveProject": reg.get("project") or ""})
    return entries


def _refresh_zip_drive_state():
    """After an upload outcome: refresh the registry view AND
    rescan zips so onDrive flags flip immediately, without
    waiting for the run to end or the app to restart."""
    refresh_drive_state()
    scanned = scan_inputs_zips()
    with lock:
        state["inputsZips"] = scanned


def _cleanup_temp_bundles():
    """Remove temp bundle leftovers from a crashed run; restore a
    parked .old folder when its slug folder never came back.
    Runs over outputs/ and each channel subfolder."""
    outputs = _outputs_root()
    if not os.path.isdir(outputs):
        return
    channel_ids = {c["id"] for c in
                   load_settings().get("channels") or []}
    folders = [outputs] + [
        os.path.join(outputs, name) for name in os.listdir(outputs)
        if name in channel_ids
        and os.path.isdir(os.path.join(outputs, name))]
    for outputs in folders:
        _cleanup_temp_in(outputs)


def _cleanup_temp_in(outputs):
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
post_collector = pd.PostDataCollector(state, lock)
refresh_drive_state()
_cleanup_temp_bundles()
with lock:
    state["inputsZips"] = scan_inputs_zips()
    state["postDataZips"] = pd.scan_post_data_zips()

# -- Auto Collect ---------------------------------------------------
AUTO_STATE_FILE = os.path.join(BASE_DIR, "auto_collect_state.json")
AUTO_REPORTS_DIR = os.path.join(BASE_DIR, "auto-reports")
LOCAL_QUEUE_DIR = os.path.join(BASE_DIR, "collect-queue")
auto_registry = ac.AutoCollectRegistry(AUTO_STATE_FILE)


def _channel_connected(channel):
    return uploader.channel_connected(
        _channel_project_names(channel))


def _scheduler_busy():
    """Anything that must finish before a scheduled Auto Collect
    run may start: a scrape, a verify, a Video Inputs download,
    an Auto Collect run, or a Drive upload in flight."""
    with lock:
        busy = bool(state["isRunning"] or state.get("isVerifying")
                    or state.get("isDownloadingInputs")
                    or state.get("isCollectingPostData")
                    or state.get("isVerifyingPostData")
                    or state["autoCollect"].get("running"))
    return busy or _upload_busy()


# -- Job queue --------------------------------------------------------
# One Amazon job runs at a time (single browser profile). A start
# request that arrives while a job runs is queued instead of
# rejected, and starts by itself when the current job finishes.
# Stop pauses dispatch (the user stopped Amazon work on purpose);
# Resume or a fresh manual start unpauses it. The queue lives in
# memory: an app restart clears it (the nightly Auto Collect
# schedule persists separately in the registry).
job_queue = []
_job_seq = 0

JOB_LABELS = {"scrape": "Scraper", "verify": "Verify ASINs",
              "download": "Video Inputs", "autocollect": "Auto Collect",
              "postdata": "Post Data",
              "postverify": "Verify ASINs (Post Data)"}


def _amazon_busy():
    with lock:
        return bool(state["isRunning"] or state.get("isVerifying")
                    or state.get("isDownloadingInputs")
                    or state.get("isCollectingPostData")
                    or state.get("isVerifyingPostData")
                    or state["autoCollect"].get("running"))


def _current_job_label():
    with lock:
        if state["autoCollect"].get("running"):
            return "Auto Collect"
        if state.get("isVerifyingPostData"):
            return "Verify ASINs (Post Data)"
        if state.get("isCollectingPostData"):
            return "Post Data collect"
        if state.get("isDownloadingInputs"):
            return "Video Inputs download"
        if state.get("isVerifying"):
            return "Verify ASINs"
        if state["isRunning"]:
            kw = state.get("currentKeyword") or ""
            return f"Scraper — {kw}" if kw else "Scraper"
    return ""


def _sync_queue_state():
    with lock:
        state["jobQueue"] = [
            {"id": j["id"], "type": j["type"], "label": j["label"],
             "queued_at": j["queued_at"]} for j in job_queue]
    state["currentJob"] = _current_job_label()


def _enqueue_job(job_type, payload, label=None):
    """Append a job; Auto Collect dedupes (one queued run is
    enough). Returns the job dict."""
    global _job_seq
    with lock:
        if job_type == "autocollect":
            for j in job_queue:
                if j["type"] == "autocollect":
                    return j
        _job_seq += 1
        job = {"id": _job_seq, "type": job_type, "payload": payload,
               "label": label or JOB_LABELS.get(job_type, job_type),
               "queued_at": datetime.datetime.now().isoformat(
                   timespec="seconds")}
        job_queue.append(job)
    _sync_queue_state()
    return job


def _start_job(job):
    """Start one job now. Returns "started", "busy" (try later),
    or "dropped" (payload no longer valid; a status note says
    why)."""
    if _amazon_busy():
        return "busy"
    kind, payload = job["type"], job["payload"]
    if kind == "scrape":
        ok, err = _start_scrape(payload)
    elif kind == "verify":
        ok, err = _start_verify(payload)
    elif kind == "download":
        ok, err = _start_download(payload)
    elif kind == "postdata":
        ok, err = _start_post_data(payload)
    elif kind == "postverify":
        ok, err = _start_post_verify(payload)
    elif kind == "autocollect":
        ok = _claim_auto_collect_start(
            payload.get("status_text", "Auto Collect starting..."),
            source=payload.get("source", "manual"))
        err = None if ok else "busy"
        if not ok:
            return "busy"
    else:
        ok, err = False, f"Unknown job type {kind}"
    if ok:
        _sync_queue_state()
        return "started"
    with lock:
        state["status"] = f"Queued {job['label']} dropped: {err}"
    return "dropped"


def _dispatch_jobs():
    """Start queued jobs while the Amazon slot is free."""
    while True:
        with lock:
            if state.get("queuePaused") or not job_queue:
                return
            job = job_queue[0]
        result = _start_job(job)
        if result == "busy":
            return
        with lock:
            if job_queue and job_queue[0]["id"] == job["id"]:
                job_queue.pop(0)
        _sync_queue_state()
        if result == "started":
            return


def _job_watcher_loop():
    while True:
        try:
            _dispatch_jobs()
            _sync_queue_state()
        except Exception as exc:  # never let the watcher die
            applog(f"Job watcher failed: {type(exc).__name__}: {exc}")
        time.sleep(2)


def _latest_report_file(channel_id):
    """Newest local collect-report JSON for one channel, or None.

    Whitelist by construction: only files directly inside
    auto-reports/ named "<channel-id>-collect-report-YYYY-MM-DD.json"
    for a channel id from settings can ever be returned — the
    channel id itself is validated against the settings list by
    the caller, and the filename shape is regex-checked here."""
    settings = load_settings()
    known = {c.get("id") for c in settings.get("channels") or []}
    if channel_id not in known:
        return None
    if not os.path.isdir(AUTO_REPORTS_DIR):
        return None
    pattern = re.compile(
        r"^" + re.escape(channel_id)
        + r"-collect-report-\d{4}-\d{2}-\d{2}\.json$")
    candidates = []
    for name in os.listdir(AUTO_REPORTS_DIR):
        if not pattern.match(name):
            continue
        path = os.path.join(AUTO_REPORTS_DIR, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        candidates.append((name, path))
    if not candidates:
        return None
    candidates.sort()
    return candidates[-1][1]


def _test_channel_connection(channel, settings=None, timeout=25):
    """Read-only Drive check for one Auto Collect channel.

    Lists the queue folder and the zip folder through the Drive
    API (GET only — no Amazon, no upload/write/delete, no folder
    creation). Bounded by a timeout so a hung network call can
    never wedge the UI; the abandoned read thread is daemon and
    read-only. Returns a plain dict for the UI badge/toast."""
    import concurrent.futures
    settings = settings or load_settings()
    if not _channel_connected(channel):
        return {"ok": False,
                "error": "Drive not connected for this channel."}

    def probe():
        return uploader.test_channel_folders(
            channel.get("queue_folder_name") or "Collect Queue",
            channel.get("zip_folder_name") or "Video Inputs",
            primary_project=_channel_primary_project(channel,
                                                     settings),
            project_names=_channel_project_names(channel))

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        result = pool.submit(probe).result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        return {"ok": False,
                "error": f"Drive test timed out after {timeout}s."}
    except DriveError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - surfaced to the UI
        return {"ok": False, "error": str(exc)}
    finally:
        pool.shutdown(wait=False)
    result = dict(result or {})
    result["ok"] = True
    result["checkedAt"] = datetime.datetime.now().strftime("%H:%M")
    return result


def refresh_auto_collect_state():
    """Channel rows for the Auto Collect card: Drive connection,
    pending queue keywords (registry snapshot), last run result,
    plus the scheduler's honest next/last-run block."""
    settings = load_settings()
    rows = []
    for channel in settings.get("channels") or []:
        last = auto_registry.last_report(channel["id"])
        rows.append({
            "id": channel["id"], "name": channel["name"],
            "enabled": bool(channel.get("enabled")),
            "connected": _channel_connected(channel),
            "accountLabel": channel.get("drive_account_label") or "",
            "queueFolder": channel.get("queue_folder_name") or "",
            "zipFolder": channel.get("zip_folder_name") or "",
            "nicheProfile": channel.get("niche_profile") or "",
            "queuePending": auto_registry.pending_count(
                channel["id"]),
            "lastRun": last.get("summary_line") or "",
            "lastRunDate": last.get("date") or "",
            # Last-run report card (2026-12-16): summary counts
            # exactly as recorded by the run (build_report), plus
            # whether the local report JSON is downloadable.
            "lastReportSummary": last.get("summary") or {},
            "lastReportFile": _latest_report_file(channel["id"])
            is not None,
        })
    with lock:
        running = state["autoCollect"].get("running", False)
        status = state["autoCollect"].get("status", "")
        run_source = state["autoCollect"].get("runSource", "")
    schedule_info = ac.next_run_info(
        datetime.datetime.now(),
        settings.get("autoCollectSchedule"),
        auto_registry.schedule_state(),
        busy=_scheduler_busy(), running=running,
        app_started_at=APP_STARTED_AT,
        running_source=run_source)
    with lock:
        log = list(state["autoCollect"].get("log") or [])
        state["autoCollect"] = {
            "running": running, "status": status,
            "runSource": run_source if running else "",
            "channels": rows, "schedule": schedule_info,
            "log": log,
            # Server truth for the cap field + run scope line, so
            # field, scope and the actual run can never disagree.
            "maxKeywords": int(
                settings.get("autoCollectMaxKeywords") or 25)}


def _set_auto_status(text):
    applog(text)
    with lock:
        state["autoCollect"]["status"] = text
        state["status"] = text
        log = state["autoCollect"].setdefault("log", [])
        log.append(f"[{time.strftime('%H:%M:%S')}] {text}")
        del log[:-200]


def _fetch_channel_queue(channel, settings):
    """Queue entries for one channel: Drive queue folder files
    plus any local collect-queue/<channel-id>/*.json drop files
    (manual fallback). Returns (entries, file_ids, notes) with
    entries deduped by keyword. Updates the registry snapshot."""
    entries, file_ids, notes = [], [], []
    snapshot = {}
    seen = set()

    def absorb(file_id, payload):
        parsed, parse_notes = ac.parse_queue_payload(
            payload, channel["id"])
        notes.extend(parse_notes)
        snapshot[file_id] = [{
            "keyword": e["keyword"],
            "recollect": bool(e.get("recollect")),
            "queue_date": e.get("queue_date") or "",
        } for e in parsed]
        file_ids.append(file_id)
        for entry in parsed:
            key = entry["keyword"].strip().lower()
            if key not in seen:
                seen.add(key)
                entries.append(entry)

    listing_failed = False
    try:
        files = uploader.list_folder_files(
            channel.get("queue_folder_name") or "Collect Queue",
            primary_project=_channel_primary_project(channel,
                                                     settings),
            project_names=_channel_project_names(channel))
    except DriveError as exc:
        files = []
        listing_failed = True
        notes.append(f"Drive queue listing failed: {exc}")
        applog(f"Auto Collect [{channel['name']}]: Drive queue "
               f"listing failed: {exc}")
    # Newest queue file first: dedupe is first-wins, so a newer
    # recollect entry must shadow an older plain entry.
    files = sorted(files, key=lambda f: (
        f.get("modifiedTime") or "", f.get("name") or ""),
        reverse=True)
    tmp_dir = os.path.join(BASE_DIR, ".queue-tmp")
    for f in files:
        name = f.get("name") or ""
        if not name.endswith(".json") or name.startswith(
                "collect-report-"):
            continue
        file_id = f.get("id") or name
        try:
            os.makedirs(tmp_dir, exist_ok=True)
            dest = os.path.join(tmp_dir, f"{channel['id']}-{name}")
            uploader.download_file(
                file_id, dest,
                primary_project=_channel_primary_project(channel,
                                                         settings),
                project_names=_channel_project_names(channel))
            with open(dest, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (DriveError, OSError, ValueError) as exc:
            notes.append(f"queue file {name} unreadable: {exc}")
            continue
        absorb(file_id, payload)
    local_dir = os.path.join(LOCAL_QUEUE_DIR, channel["id"])
    if os.path.isdir(local_dir):
        for name in sorted(os.listdir(local_dir)):
            if not name.endswith(".json") or name.startswith(
                    "collect-report-"):
                continue
            try:
                with open(os.path.join(local_dir, name),
                          encoding="utf-8") as fh:
                    payload = json.load(fh)
            except (OSError, ValueError) as exc:
                notes.append(f"local queue file {name} unreadable: "
                             f"{exc}")
                continue
            absorb(f"local:{name}", payload)
    if listing_failed and not entries:
        # Keep the previous snapshot: overwriting it with an
        # empty listing wiped the pending badge and hid the queue.
        applog(f"Auto Collect [{channel['name']}]: keeping "
               f"previous queue snapshot (listing failed)")
    else:
        auto_registry.set_queue_snapshot(channel["id"], snapshot)
    auto_registry.save()
    applog(f"Auto Collect [{channel['name']}]: queue fetch -> "
           f"{len(entries)} keyword(s) from {len(file_ids)} file(s)"
           + (f"; notes: {'; '.join(notes)}" if notes else ""))
    return entries, file_ids, notes


def run_auto_collect():
    """Wrapper: the running flag must clear on ANY failure —
    previously an exception in the queue-fetch phase killed the
    thread with running=True forever and every later start
    queued behind a dead run."""
    applog("Auto Collect run starting...")
    try:
        _run_auto_collect_inner()
    except Exception as exc:  # noqa: BLE001 - surfaced, never stuck
        applog(f"Auto Collect run failed: "
               f"{type(exc).__name__}: {exc}")
        _set_auto_status(
            f"Auto Collect failed: {type(exc).__name__}: {exc}")
    finally:
        with lock:
            state["autoCollect"]["running"] = False
            state["inputsZips"] = scan_inputs_zips()
        refresh_auto_collect_state()
        applog("Auto Collect run ended.")


def _run_auto_collect_inner():
    """One Auto Collect run: fetch queues, gate-fill + download
    per keyword (Scraper), record results, write reports.
    Runs in the worker thread; Stop cancels via scraper.stop()."""
    import datetime as _dt
    settings = load_settings()
    date = _dt.date.today().isoformat()
    max_keywords = int(settings.get("autoCollectMaxKeywords") or 25)
    work, channel_files, fetch_notes = [], {}, {}
    skipped_channels = []
    for channel in settings.get("channels") or []:
        if not channel.get("enabled"):
            continue
        if not _channel_connected(channel):
            fetch_notes[channel["id"]] = [
                "Drive not connected for this channel — skipped"]
            skipped_channels.append(channel)
            continue
        entries, file_ids, notes = _fetch_channel_queue(channel,
                                                        settings)
        channel_files[channel["id"]] = file_ids
        fetch_notes[channel["id"]] = notes
        pending = auto_registry.pending_keywords(channel["id"],
                                                 entries)
        # Duplicate guard (Drive side): a zip with this keyword's
        # slug already in the channel folder means it was
        # collected before the registry existed.
        _set_auto_status(
            f"Auto Collect [{channel['name']}]: "
            f"{len(pending)} pending keyword(s); checking Drive "
            f"for already-collected zips...")
        # One folder listing for the whole guard (was one full
        # listing per keyword: 85 keywords = 170+ Drive calls
        # before any Amazon work, minutes of apparent nothing).
        try:
            existing_zips = {
                f.get("name") for f in uploader.list_folder_files(
                    channel.get("zip_folder_name") or "Video Inputs",
                    primary_project=_channel_primary_project(
                        channel, settings),
                    project_names=_channel_project_names(channel))
                if int(f.get("size") or 0) > 0}
        except Exception as exc:
            existing_zips = set()
            fetch_notes[channel["id"]].append(
                f"duplicate-guard listing failed ({exc}) — "
                f"collecting without it")
            applog(f"Auto Collect [{channel['name']}]: duplicate "
                   f"guard listing failed: {exc}")
        kept = []
        dup_guarded = 0
        for entry in pending:
            if scraper.cancelled:
                break
            zip_name = ac.zip_name_for_keyword(entry["keyword"])
            # A recollect entry explicitly asks to redo this
            # keyword — the existing zip is the bad/missing one
            # being replaced, so the duplicate guard must not
            # mark it collected.
            if entry.get("recollect"):
                kept.append(entry)
                continue
            if zip_name in existing_zips:
                auto_registry.record_result(
                    channel["id"], entry["keyword"], "collected",
                    zip_name=zip_name, date=date)
                fetch_notes[channel["id"]].append(
                    f"{entry['keyword']}: zip already in Drive "
                    f"folder — marked collected")
                dup_guarded += 1
                continue
            kept.append(entry)
        if dup_guarded:
            applog(f"Auto Collect [{channel['name']}]: "
                   f"{dup_guarded} keyword(s) already in Drive "
                   f"— marked collected, skipped")
        auto_registry.save()
        # The cap is PER CHANNEL: a shared budget let the first
        # channel (Smart Picks, 20 + 5 recollects = 25) starve
        # every later channel to zero, silently (2026-12-07:
        # Neat Habitat's 40 queued keywords never ran).
        if len(kept) > max_keywords:
            fetch_notes[channel["id"]].append(
                f"channel cap ({max_keywords}) — "
                f"{len(kept) - max_keywords} keyword(s) left "
                f"for next run")
            kept = kept[:max_keywords]
        if kept:
            work.append({"channel": channel, "keywords": kept})
        elif fetch_notes[channel["id"]]:
            skipped_channels.append(channel)
    refresh_auto_collect_state()

    # Recollect bookkeeping: manual-needed outcomes consume the
    # recollect retry budget, and a recollected zip replaces the
    # old same-name zip in Drive instead of duplicating it.
    recollect_by_channel = {}
    for item in work:
        recollect_by_channel[item["channel"]["id"]] = {
            e["keyword"].strip().lower(): e.get("queue_date") or ""
            for e in item["keywords"] if e.get("recollect")}

    def on_keyword(channel, result):
        auto_registry.record_result(
            channel["id"], result.get("keyword"),
            result.get("status"), asins=result.get("asins"),
            zip_name=result.get("zip_name"), date=date,
            count_attempt=not result.get("infra_error"))
        if result.get("status") == "manual-needed":
            qd = recollect_by_channel.get(
                channel["id"], {}).get(
                    (result.get("keyword") or "").strip().lower())
            if qd:
                auto_registry.note_recollect_attempt(
                    channel["id"], result.get("keyword"), qd)
        auto_registry.save()
        reason = ""
        if result.get("status") == "manual-needed" \
                and result.get("notes"):
            reason = f" — {result['notes'][-1]}"
        _set_auto_status(
            f"Auto Collect [{channel['name']}]: "
            f"\"{result.get('keyword')}\" — "
            f"{result.get('status')}{reason}")

    def on_zip_complete(channel, relpath):
        relpath = _norm_relpath(relpath)
        if relpath:
            with lock:
                state["inputsZips"] = scan_inputs_zips()
            applog(f"Auto Collect [{channel['name']}]: zip ready "
                   f"{relpath}; queueing Drive upload")
            recollect_zips = {
                ac.zip_name_for_keyword(kw)
                for kw in recollect_by_channel.get(
                    channel["id"], {})}
            _enqueue_upload(
                relpath, channel["id"],
                replace=os.path.basename(relpath)
                in recollect_zips)

    def on_channel_done(channel, results, run_notes):
        notes = list(fetch_notes.get(channel["id"]) or []) \
            + list(run_notes or [])
        report = ac.build_report(channel, date, results, notes)
        os.makedirs(AUTO_REPORTS_DIR, exist_ok=True)
        local_path = os.path.join(
            AUTO_REPORTS_DIR,
            f"{channel['id']}-{ac.report_filename(date)}")
        try:
            with open(local_path, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=1)
        except OSError:
            pass
        try:
            uploader.upload_small_file(
                local_path,
                channel.get("queue_folder_name") or "Collect Queue",
                primary_project=_channel_primary_project(channel,
                                                         settings),
                project_names=_channel_project_names(channel),
                record_name=ac.report_filename(date))
        except DriveError as exc:
            notes.append(f"report upload failed: {exc} "
                         f"(local copy kept)")
            report["run_notes"] = notes
        # A queue file is processed once every keyword in it is
        # terminal (collected or retries exhausted).
        snapshot = auto_registry.data["queue_snapshot"].get(
            channel["id"]) or {}
        for file_id in channel_files.get(channel["id"]) or []:
            keywords = snapshot.get(file_id) or []
            if keywords and all(
                    not auto_registry.entry_pending(
                        channel["id"],
                        k if isinstance(k, dict)
                        else {"keyword": k})
                    for k in keywords):
                auto_registry.mark_queue_file(channel["id"], file_id)
        auto_registry.set_last_report(channel["id"], {
            "date": date,
            "summary_line": ac.report_summary_line(report),
            "summary": report["summary"]})
        auto_registry.save()
        refresh_auto_collect_state()

    config = {
        "showBrowser": bool(settings.get("showBrowser", False)),
        "usLocation": bool(settings.get("usLocation", True)),
        "strictRelevance": bool(settings.get("strictRelevance", True)),
        "strictGender": bool(settings.get("strictGender", True)),
        "excludeAccessories": bool(settings.get(
            "excludeAccessories", True)),
        "excludeSponsored": bool(settings.get(
            "excludeSponsored", True)),
        "kitchenRelevance": bool(settings.get(
            "kitchenRelevance", True)),
        "minRating": float(settings.get("minRating") or 0),
        "minReviews": int(settings.get("minReviews") or 0),
        "minSales": int(settings.get("minSales") or 0),
        "minPrice": float(settings.get("minPrice") or 0),
        "maxPrice": float(settings.get("maxPrice") or 0),
        "negativeKeywords": [w.strip() for w in
                             str(settings.get(
                                 "negativeKeywords", "")).split(",")
                             if w.strip()],
    }
    # Channels that had queue notes but no work (cap overflow,
    # all duplicate-guarded, Drive disconnected) still get a
    # report, so the skip is visible in Drive + the UI card
    # instead of silent.
    for channel in skipped_channels:
        try:
            on_channel_done(channel, [], [])
        except Exception as exc:
            applog(f"Auto Collect skip report failed: {exc}")
    if not work:
        with lock:
            state["autoCollect"]["running"] = False
        if skipped_channels:
            names = ", ".join(c.get("name") or c["id"]
                              for c in skipped_channels)
            _set_auto_status(
                f"Auto Collect: nothing collected — {names} "
                f"skipped, see channel report.")
        else:
            _set_auto_status(
                "Auto Collect: no pending keywords in any "
                "connected channel queue.")
        refresh_auto_collect_state()
        return
    try:
        scraper.auto_collect(work, config, {
            "on_keyword": on_keyword,
            "on_zip_complete": on_zip_complete,
            "on_channel_done": on_channel_done,
            "on_log": _set_auto_status})
    finally:
        with lock:
            state["autoCollect"]["running"] = False
            state["inputsZips"] = scan_inputs_zips()
        refresh_auto_collect_state()
    if skipped_channels:
        names = ", ".join(c.get("name") or c["id"]
                          for c in skipped_channels)
        _set_auto_status(
            f"Auto Collect finished. {names}: keywords left "
            f"for next run — see channel report.")


refresh_auto_collect_state()


def _claim_auto_collect_start(status_text, respect_uploads=False,
                              source="manual"):
    """Atomically claim the Auto Collect slot and start the run
    thread. False when anything is already busy — the manual
    endpoint turns that into a 400, the scheduler retries on
    its next tick. Stop cancels the run through the shared
    scraper stop flag, exactly like a manual run."""
    global worker
    if respect_uploads and _upload_busy():
        return False
    with lock:
        if (state["isRunning"] or state.get("isVerifying")
                or state.get("isDownloadingInputs")
                or state.get("isCollectingPostData")
                or state.get("isVerifyingPostData")
                or state["autoCollect"].get("running")):
            return False
        # Busy flag preset here, not in the worker, so a second
        # rapid start can never slip through the guard.
        state["autoCollect"]["running"] = True
        state["autoCollect"]["runSource"] = source
        state["autoCollect"]["status"] = status_text
        state["status"] = status_text
        # Fresh Video Inputs log for the run: a stale manual
        # group must not sit above auto-collect keyword rows
        # during the queue-fetch phase.
        state["inputsProgress"] = []
    scraper.cancelled = False
    worker = threading.Thread(target=run_auto_collect, daemon=True)
    worker.start()
    return True


# -- Auto Collect scheduler (Phase B) --------------------------------
_scheduler_started = False


def _scheduler_tick(now=None):
    """One scheduler check. The loop calls this every minute;
    tests call it with a fake clock. Returns the decision."""
    now = now or datetime.datetime.now()
    settings = load_settings()
    decision = ac.scheduler_decision(
        now, settings.get("autoCollectSchedule"),
        auto_registry.schedule_state(), busy=_scheduler_busy(),
        app_started_at=APP_STARTED_AT)
    if decision["action"] == "busy-wait":
        # Queue tonight's run behind the current job instead of
        # risking a missed window; mark it so it fires once.
        _enqueue_job("autocollect", {
            "status_text": "Auto Collect scheduled run starting...",
            "source": decision.get("source") or "scheduled"})
        auto_registry.mark_schedule_run(
            decision["due_date"], decision["source"],
            now.isoformat(timespec="seconds"))
        auto_registry.save()
        _set_auto_status(
            "Auto Collect: tonight's run is queued behind the "
            "current job and will start when it finishes.")
    elif decision["action"] == "fire":
        source = decision["source"]
        label = ("catch-up run" if source == "catch-up"
                 else "scheduled run")
        if _claim_auto_collect_start(
                f"Auto Collect {label} starting...",
                respect_uploads=True, source=source):
            # Mark at start: a blocked (CAPTCHA) or crashed run
            # must not auto-retry tonight — its pending keywords
            # wait for tomorrow night or a manual run.
            auto_registry.mark_schedule_run(
                decision["due_date"], source,
                now.isoformat(timespec="seconds"))
            auto_registry.save()
    elif decision["action"] == "missed":
        if auto_registry.schedule_state().get(
                "missed_date") != decision["due_date"]:
            auto_registry.mark_schedule_missed(
                decision["due_date"])
            auto_registry.save()
            sched_time = ac.sanitize_schedule(
                settings.get("autoCollectSchedule"))["time"]
            _set_auto_status(
                "Auto Collect: the scheduled run was missed "
                "(PC busy or off past the window). Next run "
                f"tomorrow at {sched_time}.")
    refresh_auto_collect_state()
    return decision


def _scheduler_loop():
    time.sleep(20)  # let startup scans settle before first tick
    while True:
        try:
            _scheduler_tick()
        except Exception as exc:  # never let the scheduler die
            applog(f"Auto Collect scheduler tick failed: {exc}")
        # Tick on minute boundaries so a 21:30 run starts at 21:30.
        time.sleep(max(1, 61 - datetime.datetime.now().second))


def start_scheduler():
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True
    threading.Thread(target=_scheduler_loop, daemon=True).start()
    threading.Thread(target=_keep_awake_loop, daemon=True).start()
    threading.Thread(target=_job_watcher_loop, daemon=True).start()


# -- Keep-awake hold (Windows) ----------------------------------------
# Windows' idle sleep timer counts from the last user input, not
# from app activity, so a 30-minute sleep setting would put the
# PC to sleep in the middle of a 40-minute Auto Collect run.
# While work is in flight — or a scheduled run is about to start
# (the wake-timer gap) — the app asks Windows to stay awake via
# SetThreadExecutionState; the hold releases as soon as the work
# ends and the PC sleeps on its normal timer. No-op off Windows.
def _set_execution_state(hold):
    if sys.platform != "win32":
        return
    try:
        import ctypes
        es_continuous = 0x80000000
        es_system_required = 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(
            es_continuous | (es_system_required if hold else 0))
    except Exception:
        pass  # never let power management break the app


def _keep_awake_loop():
    holding = False
    while True:
        try:
            settings = load_settings()
            wanted = ac.keep_awake_wanted(
                datetime.datetime.now(),
                settings.get("autoCollectSchedule"),
                auto_registry.schedule_state(),
                busy=_scheduler_busy() or bool(job_queue))
        except Exception:
            wanted = False
        if wanted:
            _set_execution_state(True)
            holding = True
        elif holding:
            _set_execution_state(False)
            holding = False
        time.sleep(20)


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
    # The Auto Collect card renders from state, not from the
    # settings file — refresh it now so a channel toggle (or a
    # schedule edit) shows immediately instead of at the next
    # scheduler tick up to a minute later.
    refresh_auto_collect_state()
    return jsonify({"success": True, "settings": merged})


def _start_scrape(data):
    """Start a scrape now; (False, error) when the payload is
    invalid. Caller checked the Amazon slot is free."""
    global worker
    config = parse_config(data)
    if not config["keywords"]:
        return False, "Please enter at least one keyword."
    scraper.cancelled = False
    with lock:
        # Set the busy flag here, not in the worker thread, so a
        # second rapid start can never slip through the guard.
        state["isRunning"] = True
    worker = threading.Thread(target=scraper.run, args=(config,), daemon=True)
    worker.start()
    return True, None


@app.route("/api/start", methods=["POST"])
def api_start():
    data = request.get_json(force=True) or {}
    save_settings_merged(data)
    if not parse_config(data)["keywords"]:
        return jsonify({"error": "Please enter at least one keyword."}), 400
    if _amazon_busy():
        job = _enqueue_job("scrape", data)
        return jsonify({"success": True, "queued": True,
                        "jobId": job["id"],
                        "position": len(job_queue)})
    ok, err = _start_scrape(data)
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"success": True})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    applog("Stop pressed by user.")
    scraper.stop()
    post_collector.stop()
    with lock:
        state["isCancelled"] = True
        state["status"] = "Stopping..."
        # Stop means stop Amazon work: queued jobs wait for an
        # explicit Resume instead of firing into a possible block.
        if job_queue:
            state["queuePaused"] = True
    _sync_queue_state()
    return jsonify({"success": True})


@app.route("/api/jobs/cancel", methods=["POST"])
def api_jobs_cancel():
    data = request.get_json(force=True, silent=True) or {}
    job_id = data.get("id")
    with lock:
        before = len(job_queue)
        job_queue[:] = [j for j in job_queue if j["id"] != job_id]
        removed = len(job_queue) != before
    _sync_queue_state()
    return jsonify({"success": removed})


@app.route("/api/jobs/resume", methods=["POST"])
def api_jobs_resume():
    with lock:
        state["queuePaused"] = False
    _dispatch_jobs()
    return jsonify({"success": True})


@app.route("/api/verify", methods=["POST"])
def api_verify():
    """dp-check every collected ASIN: open its Amazon product page,
    compare the live title against its keyword with the same relevance
    engine, and flag ok / mismatch / unavailable / not found. Runs in
    the background like a scrape; verdicts persist in results.json."""
    data = request.get_json(force=True, silent=True) or {}
    save_settings_merged(data)
    if _amazon_busy():
        job = _enqueue_job("verify", data)
        return jsonify({"success": True, "queued": True,
                        "jobId": job["id"],
                        "position": len(job_queue)})
    ok, err = _start_verify(data)
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"success": True})


def _verify_scope(data, results):
    """ASIN scope for a verify run, or None for verify-all.

    The UI's "Re-verify failed only" sends onlyFailed (server
    derives the failed set from the current verdicts, so a stale
    page can never widen the run) and/or an explicit onlyAsins
    list (validated to the 10-char form, deduped, capped).
    Anything else means the classic verify-everything run."""
    data = data or {}
    scope = []
    if data.get("onlyFailed"):
        for group in results or []:
            for item in group.get("items") or []:
                verdict = item.get("verify") or {}
                if verdict.get("status") and \
                        verdict.get("status") != "ok":
                    asin = str(item.get("asin") or "").strip().upper()
                    if asin and asin not in scope:
                        scope.append(asin)
        return scope
    raw = data.get("onlyAsins")
    if isinstance(raw, list):
        for value in raw[:200]:
            asin = str(value or "").strip().upper()
            if re.fullmatch(r"[A-Z0-9]{10}", asin) \
                    and asin not in scope:
                scope.append(asin)
        return scope
    return None


def _start_verify(data):
    global worker
    with lock:
        results = state.get("results") or []
        if not results:
            return False, "No collected ASINs to verify."
    scope = _verify_scope(data, results)
    if scope is not None:
        present = {str(it.get("asin") or "").strip().upper()
                   for g in results for it in g.get("items") or []}
        scope = [a for a in scope if a in present]
        if not scope:
            return False, "No failed ASINs to re-verify."
    config = parse_config({**load_settings(), **data})
    if scope is not None:
        config["verifyOnlyAsins"] = scope
    scraper.cancelled = False
    with lock:
        state["isVerifying"] = True
    worker = threading.Thread(target=scraper.verify, args=(config,),
                              daemon=True)
    worker.start()
    return True, None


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
    data = request.get_json(force=True, silent=True) or {}
    jobs = _sanitize_jobs(data)
    if not jobs:
        return jsonify({"error": "Pick at least one keyword with ASINs."}), 400
    save_settings_merged(data)
    label = "Video Inputs: " + ", ".join(
        j["keyword"] for j in jobs[:2]) + (
        f" +{len(jobs) - 2} more" if len(jobs) > 2 else "")
    if _amazon_busy():
        job = _enqueue_job("download", {"jobs": jobs}, label=label)
        return jsonify({"success": True, "queued": True,
                        "jobId": job["id"],
                        "position": len(job_queue),
                        "total": sum(len(j["asins"]) for j in jobs)})
    ok, err = _start_download({"jobs": jobs})
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"success": True,
                    "total": sum(len(j["asins"]) for j in jobs)})


def _start_download(payload):
    global worker
    jobs = payload.get("jobs") or []
    if not jobs:
        return False, "Pick at least one keyword with ASINs."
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
    return True, None



# -- Post Data (blog) ---------------------------------------------------
# Separate from Video Inputs: zips land in outputs-post-data/ and
# Drive folders "SweepPick Post Data" / "BurrPick Post Data" only.

def _start_post_data(payload):
    global worker
    keyword = str(payload.get("keyword") or "").strip()
    asins = pd.parse_asins(" ".join(payload.get("asins") or []))
    if not keyword or not asins:
        return False, "Enter a keyword and at least one ASIN."
    settings = load_settings()
    config = {"site": payload.get("site") or "sweeppick",
              "post_type": payload.get("post_type") or "roundup",
              "keyword": keyword, "asins": asins,
              "showBrowser": bool(settings.get("showBrowser", False)),
              "usLocation": bool(settings.get("usLocation", True)),
              "reuseExisting": bool(settings.get("postDataReuse", True)),
              "strictRelevance": bool(settings.get("strictRelevance", True)),
              "strictGender": bool(settings.get("strictGender", True)),
              "excludeAccessories": bool(settings.get("excludeAccessories", True)),
              "kitchenRelevance": bool(settings.get("kitchenRelevance", True)),
              "negativeKeywords": [w.strip() for w in
                                   str(settings.get("negativeKeywords", "")).split(",")
                                   if w.strip()]}
    post_collector.cancelled = False
    with lock:
        state["isCollectingPostData"] = True
        state["postDataStatus"] = "Starting Post Data collect..."
    worker = threading.Thread(target=post_collector.collect,
                              args=(config,), daemon=True)
    worker.start()
    return True, None


@app.route("/api/post-data/collect", methods=["POST"])
def api_post_data_collect():
    data = request.get_json(force=True, silent=True) or {}
    keyword = str(data.get("keyword") or "").strip()
    asins = pd.parse_asins(str(data.get("asins") or ""))
    if not keyword or not asins:
        return jsonify({"error": "Enter a keyword and at least one ASIN."}), 400
    payload = {"site": data.get("site"), "post_type": data.get("post_type"),
               "keyword": keyword, "asins": asins}
    label = f"Post Data: {keyword}"
    if _amazon_busy():
        job = _enqueue_job("postdata", payload, label=label)
        return jsonify({"success": True, "queued": True,
                        "jobId": job["id"], "position": len(job_queue),
                        "total": len(asins)})
    ok, err = _start_post_data(payload)
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"success": True, "total": len(asins)})



def _start_post_verify(payload):
    global worker
    entries = payload.get("entries") or []
    if not entries:
        return False, "Enter at least one ASIN to verify."
    settings = load_settings()
    config = {"entries": entries,
              "showBrowser": bool(settings.get("verifyShowBrowser",
                                               True)),
              "usLocation": bool(settings.get("usLocation", True)),
              "strictGender": bool(settings.get("strictGender", True)),
              "negativeKeywords": []}
    post_collector.cancelled = False
    with lock:
        state["isVerifyingPostData"] = True
        state["postDataVerifyResults"] = []
        state["postDataVerifyStatus"] = "Starting verify..."
    worker = threading.Thread(target=post_collector.verify_only,
                              args=(config,), daemon=True)
    worker.start()
    return True, None


@app.route("/api/post-data/verify", methods=["POST"])
def api_post_data_verify():
    """Verify-only dp check from the Post Data tab: live title /
    stock / price + expected-model, accessory and duplicate
    warnings. No collect, no download, no zip."""
    data = request.get_json(force=True, silent=True) or {}
    entries = pd.parse_verify_input(str(data.get("asins") or ""))
    if not entries:
        return jsonify({"error": "Enter at least one valid ASIN."}), 400
    payload = {"entries": entries}
    label = f"Verify {len(entries)} ASINs (Post Data)"
    if _amazon_busy():
        job = _enqueue_job("postverify", payload, label=label)
        return jsonify({"success": True, "queued": True,
                        "jobId": job["id"], "position": len(job_queue),
                        "total": len(entries)})
    ok, err = _start_post_verify(payload)
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"success": True, "total": len(entries)})


def _post_data_zip_path(filename):
    name = os.path.basename(str(filename or ""))
    if not name.startswith("post-data-") or not name.endswith(".zip"):
        return None
    path = os.path.join(pd.OUTPUTS_DIR, name)
    return path if os.path.isfile(path) else None


@app.route("/api/post-data/download/<filename>")
def api_post_data_download(filename):
    path = _post_data_zip_path(filename)
    if not path:
        return jsonify({"error": "Zip not found."}), 404
    return send_from_directory(pd.OUTPUTS_DIR, os.path.basename(path),
                               as_attachment=True)


@app.route("/api/post-data/delete", methods=["POST"])
def api_post_data_delete():
    data = request.get_json(force=True, silent=True) or {}
    path = _post_data_zip_path(data.get("filename"))
    if not path:
        return jsonify({"error": "Zip not found."}), 404
    try:
        os.remove(path)
    except OSError as exc:
        return jsonify({"error": str(exc)}), 500
    with lock:
        state["postDataZips"] = pd.scan_post_data_zips()
    return jsonify({"success": True})


@app.route("/api/post-data/clear-log", methods=["POST"])
def api_post_data_clear_log():
    """Clear the Post Data Collect Log (progress rows only — zips,
    Drive state and the form draft are untouched). Refused while a
    collect is running: the worker owns the live progress list and
    the rows would reappear on the next poll anyway."""
    with lock:
        if state.get("isCollectingPostData"):
            return jsonify({"error": "A Post Data collect is running "
                                     "— stop it first."}), 409
        state["postDataProgress"] = []
    return jsonify({"success": True})


def _clear_post_data_downloads(outputs_dir=None):
    """Delete every *.zip file directly inside outputs-post-data/.

    Path-safe by construction: only regular files (never symlinks,
    never directories, no recursion) whose name ends in .zip and
    that sit directly in the post-data outputs folder. Drive copies
    and the upload registry are never touched. Returns the number
    of files removed."""
    outputs_dir = outputs_dir or pd.OUTPUTS_DIR
    removed = 0
    if not os.path.isdir(outputs_dir):
        return 0
    for name in os.listdir(outputs_dir):
        if not name.lower().endswith(".zip"):
            continue
        path = os.path.join(outputs_dir, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed


@app.route("/api/post-data/clear-downloads", methods=["POST"])
def api_post_data_clear_downloads():
    """Clear All Downloads: delete every zip in outputs-post-data/
    (local files only — Drive copies stay). Refused while a collect
    or a post-data Drive upload is running."""
    with lock:
        if state.get("isCollectingPostData"):
            return jsonify({"error": "A Post Data collect is running "
                                     "— stop it first."}), 409
        uploading = [name for name, up
                     in (state.get("postDataUploads") or {}).items()
                     if (up or {}).get("status")
                     in ("queued", "uploading")]
        if uploading:
            return jsonify({"error": "A Drive upload is running — "
                                     "wait for it to finish."}), 409
    removed = _clear_post_data_downloads()
    with lock:
        state["postDataZips"] = pd.scan_post_data_zips()
        state["postDataUploads"] = {}
        state["postDataStatus"] = (
            f"Cleared {removed} post-data zip"
            f"{'s' if removed != 1 else ''} (Drive copies kept).")
    return jsonify({"success": True, "removed": removed})


@app.route("/api/post-data/upload", methods=["POST"])
def api_post_data_upload():
    """Upload one post-data zip to its site's Drive folder
    ("SweepPick Post Data" / "BurrPick Post Data") — never the
    Video Inputs folder. Runs in a thread; progress in state."""
    data = request.get_json(force=True, silent=True) or {}
    path = _post_data_zip_path(data.get("filename"))
    if not path:
        return jsonify({"error": "Zip not found."}), 404
    filename = os.path.basename(path)
    site = next((k for k in pd.SITES
                 if filename.startswith(f"post-data-{k}-")), "")
    folder = pd.SITES.get(site, {}).get("drive_folder")
    if not folder:
        return jsonify({"error": "Unknown site in zip name."}), 400
    with lock:
        current = state["postDataUploads"].get(filename) or {}
        if current.get("status") in ("queued", "uploading"):
            return jsonify({"success": True, "already": True})
        state["postDataUploads"][filename] = {
            "status": "uploading", "folder": folder}

    def run():
        settings = load_settings()
        try:
            result = uploader.upload_file(
                path, folder,
                primary_project=settings.get("drivePrimaryProject") or None,
                registry_key=f"post-data/{filename}")
            with lock:
                state["postDataUploads"][filename] = {
                    "status": "done", "folder": folder,
                    "project": result["project"]}
                state["postDataStatus"] = (
                    f"Uploaded {filename} to Drive folder "
                    f"'{folder}' ({result['project']}).")
        except Exception as exc:  # noqa: BLE001 - terminal state
            with lock:
                state["postDataUploads"][filename] = {
                    "status": "failed", "folder": folder,
                    "error": str(exc)}
                state["postDataStatus"] = (
                    f"Drive upload failed for {filename}: {exc}")
        refresh_drive_state()

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"success": True, "folder": folder})


@app.route("/api/clear-inputs-files", methods=["POST"])
def api_clear_inputs_files():
    """Delete every Video Inputs file in outputs/ (zips + their
    folders) and clear the tab's progress/zip lists."""
    with lock:
        if state.get("isDownloadingInputs") \
                or state["autoCollect"].get("running"):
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


def _request_relpath(data):
    """Outputs-relative zip path from a request body (relpath, or
    legacy filename). None when invalid or escaping outputs/."""
    rel = str((data or {}).get("relpath")
              or (data or {}).get("filename") or "")
    rel = rel.replace("\\", "/").strip("/")
    if ".." in rel.split("/"):
        # Legacy behaviour: a path-y filename degrades to its
        # basename inside outputs/, never escapes it.
        rel = rel.rsplit("/", 1)[-1]
    if not rel.endswith(".zip") or not _zip_abspath(rel):
        return None
    return rel


@app.route("/api/delete-input-zip", methods=["POST"])
def api_delete_input_zip():
    """Delete one Video Inputs bundle: the zip and its extracted
    folder in outputs/ (or outputs/<channel-id>/)."""
    with lock:
        if state.get("isDownloadingInputs"):
            return jsonify({"error": "A download is running — stop it first."}), 400
    data = request.get_json(force=True, silent=True) or {}
    relpath = _request_relpath(data)
    if not relpath:
        return jsonify({"error": "Not a zip file."}), 400
    name = os.path.basename(relpath)
    if _upload_busy(relpath):
        return jsonify({"error": "That zip is uploading to Drive — cancel the upload first."}), 409
    zip_path = _zip_abspath(relpath)
    folder = zip_path[:-4]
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
    uploader.forget_upload(relpath)
    uploader.forget_upload(name)
    refresh_drive_state()
    with lock:
        state["inputsZips"] = [
            z for z in (state.get("inputsZips") or [])
            if (z.get("relpath") or z.get("filename")) != relpath]
        state["status"] = (f"Deleted {name}." if deleted
                           else f"{name} was already gone.")
    return jsonify({"success": True, "deleted": deleted})


@app.route("/api/download-zip/<path:relpath>")
def api_download_zip(relpath):
    """Serve a finished Video Inputs zip from outputs/ (.zip only,
    never a path escape — channel subfolders included)."""
    rel = str(relpath or "").replace("\\", "/").strip("/")
    path = _zip_abspath(rel)
    if not rel.endswith(".zip") or not path:
        return jsonify({"error": "Not a zip file."}), 400
    if not os.path.isfile(path):
        return jsonify({"error": "Zip not found."}), 404
    return send_from_directory(_outputs_root(), rel,
                               as_attachment=True)


@app.route("/api/drive/status")
def api_drive_status():
    refresh_drive_state()
    refresh_auto_collect_state()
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
    relpath = _request_relpath(data)
    if not relpath or not os.path.isfile(_zip_abspath(relpath)):
        return jsonify({"error": "Zip not found."}), 404
    channel = _channel_for_relpath(relpath)
    queued = _enqueue_upload(relpath, (channel or {}).get(
        "id", "smart-picks"))
    return jsonify({"success": True, "already": not queued})


@app.route("/api/drive/upload-all", methods=["POST"])
def api_drive_upload_all():
    pending = [z for z in scan_inputs_zips()
               if not _upload_is_current(z.get("relpath")
                                         or z["filename"])
               and not _upload_busy(z.get("relpath")
                                    or z["filename"])]
    if not pending:
        return jsonify({"error": "No zip waiting for Drive upload."}), 400
    count = sum(1 for z in pending
                if _enqueue_upload(z.get("relpath") or z["filename"],
                                   z.get("channel", "smart-picks")))
    return jsonify({"success": True, "count": count})


@app.route("/api/drive/cancel", methods=["POST"])
def api_drive_cancel():
    data = request.get_json(force=True, silent=True) or {}
    relpath = _request_relpath(data)
    if not relpath or not _cancel_upload(relpath):
        return jsonify({"error": "That zip is not uploading."}), 404
    return jsonify({"success": True})


@app.route("/api/auto-collect/run", methods=["POST"])
def api_auto_collect_run():
    """Start one Auto Collect run manually (queue -> gate-fill ->
    download -> channel Drive upload -> report). A manual run
    does not consume tonight's scheduled run; Stop cancels
    through the shared scraper stop flag."""
    data = request.get_json(force=True, silent=True) or {}
    # Only auto-collect keys from this endpoint: a stale tab
    # posting its boot snapshot must not overwrite channel
    # config (folders/projects/tag) saved since.
    save_settings_merged({
        k: data[k] for k in
        ("autoCollectMaxKeywords", "autoCollectSchedule")
        if k in data})
    settings = load_settings()
    scope = ", ".join(
        f"{c['name']} {'ON' if c.get('enabled') else 'OFF'}"
        for c in settings.get("channels") or [])
    applog(f"Manual Auto Collect requested. Channels: {scope}; "
           f"max {settings.get('autoCollectMaxKeywords')} "
           f"keyword(s) per channel "
           f"(~2-4 min/keyword — large caps take hours).")
    if _amazon_busy():
        job = _enqueue_job(
            "autocollect", {"status_text": "Auto Collect starting...",
                            "source": "manual"})
        return jsonify({"success": True, "queued": True,
                        "jobId": job["id"],
                        "position": len(job_queue)})
    if not _claim_auto_collect_start("Auto Collect starting...",
                                     source="manual"):
        return jsonify(
            {"error": "A run is already in progress."}), 400
    return jsonify({"success": True})


@app.route("/api/auto-collect/refresh-queues", methods=["POST"])
def api_auto_collect_refresh():
    """Re-list channel queues (Drive + local) so pending counts
    are current without starting a run."""
    with lock:
        if state["autoCollect"].get("running"):
            return jsonify(
                {"error": "Auto Collect is running."}), 400
    settings = load_settings()
    for channel in settings.get("channels") or []:
        if channel.get("enabled") and _channel_connected(channel):
            _fetch_channel_queue(channel, settings)
    refresh_auto_collect_state()
    with lock:
        return jsonify({"success": True,
                        "autoCollect": state["autoCollect"]})


@app.route("/api/auto-collect/report/<channel_id>")
def api_auto_collect_report(channel_id):
    """Download the newest local collect-report JSON for one
    channel. Path-safe: _latest_report_file whitelists the
    channel id against settings and the exact filename shape
    inside auto-reports/ — nothing else can be served."""
    path = _latest_report_file(channel_id)
    if not path:
        return jsonify({"error": "No report for this channel yet."}), 404
    return send_from_directory(AUTO_REPORTS_DIR,
                               os.path.basename(path),
                               as_attachment=True)


@app.route("/api/auto-collect/test-connection", methods=["POST"])
def api_auto_collect_test_connection():
    """Read-only Drive test for one channel (queue folder +
    zip folder listing). No Amazon requests, no writes.
    Refused while Auto Collect runs."""
    data = request.get_json(force=True, silent=True) or {}
    channel_id = str(data.get("channel") or "").strip()
    settings = load_settings()
    channel = _channel_settings(channel_id, settings)
    if not channel or channel.get("id") != channel_id:
        return jsonify({"error": "Unknown channel."}), 400
    with lock:
        if state["autoCollect"].get("running"):
            return jsonify({"error": "Auto Collect is running — "
                                     "test after it finishes."}), 409
    result = _test_channel_connection(channel, settings)
    result["channel"] = channel_id
    return jsonify(result)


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


@app.route("/api/delete-failed-asins", methods=["POST"])
def api_delete_failed_asins():
    """Remove every ASIN whose dp-verify verdict is not ok
    (Scraper tab "Remove failed"). Server-derived set only — the
    request body cannot name ASINs — and refused while Amazon
    work runs so it can never race a live verify/scrape."""
    if _amazon_busy():
        return jsonify({"error": "Amazon work is running — wait "
                                 "for it to finish."}), 409
    with lock:
        results = state.get("results") or []
        removed = 0
        kept_groups = []
        for grp in results:
            kept = []
            for it in grp.get("items") or []:
                verdict = it.get("verify") or {}
                if verdict.get("status") and \
                        verdict.get("status") != "ok":
                    removed += 1
                else:
                    kept.append(it)
            if kept:
                grp["items"] = kept
                kept_groups.append(grp)
        state["results"] = kept_groups
        total = sum(len(g["items"]) for g in kept_groups)
        state["totalCollected"] = total
        state["duplicateAsins"] = find_duplicate_asins(kept_groups)
        state["lastCsvContent"] = build_csv(kept_groups)
        state["status"] = (
            f"Removed {removed} failed ASIN"
            f"{'s' if removed != 1 else ''} ({total} remaining)."
            if removed else "No failed ASINs to remove.")
    save_results(state["results"])
    return jsonify({"success": True, "removed": removed,
                    "total": total})


@app.route("/api/inputs/clear-log", methods=["POST"])
def api_inputs_clear_log():
    """Clear the Video Inputs Download Log (progress rows only —
    zips and Drive state untouched). Refused while a download or
    Auto Collect run owns the live progress list."""
    with lock:
        if state.get("isDownloadingInputs") \
                or state["autoCollect"].get("running"):
            return jsonify({"error": "A download is running — "
                                     "stop it first."}), 409
        state["inputsProgress"] = []
    return jsonify({"success": True})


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
    # The UI polls /api/state every second; Werkzeug would log
    # every poll and flood the terminal. Keep warnings/errors.
    import logging as _logging
    _logging.getLogger("werkzeug").setLevel(_logging.WARNING)
    if not os.environ.get("ASIN_SCRAPER_NO_BROWSER"):
        threading.Timer(1.2, open_browser).start()
    start_scheduler()
    applog(f"Amazon ASIN Scraper Software running at "
           f"http://127.0.0.1:{PORT} — terminal log ON "
           f"(auto collect / uploads / errors print here).")
    _sched = load_settings()
    applog("Channels: " + ", ".join(
        f"{c['name']} {'ON' if c.get('enabled') else 'OFF'}"
        for c in _sched.get("channels") or [])
        + f"; schedule {(_sched.get('autoCollectSchedule') or {})}"
        + f"; max {_sched.get('autoCollectMaxKeywords')} "
          f"keyword(s)/channel/run.")
    try:
        app.run(host="127.0.0.1", port=PORT, debug=False)
    except OSError:
        # The wake task starts run.bat --autostart blindly; when
        # the app is already running this second copy must exit
        # quietly instead of crashing.
        print(f"Port {PORT} is already in use — the scraper is "
              f"probably already running. Exiting this copy.")
