"""Google Drive upload for Video Inputs zips — Drive API, multi-project.

Credentials live in drive-credentials/ next to the app: one OAuth
client JSON per Google Cloud project (Desktop app type, downloaded
from Cloud Console). The first Connect per project runs the loopback
OAuth flow and saves <name>.token.json beside the client JSON.

Uploads are primary-first: the primary project uploads every zip,
and other connected projects stay on standby. A standby project
takes over only when the primary hits its quota (marked exhausted
until the next Pacific midnight, when Drive quotas reset) or its
sign-in fails, so normal uploads land in one folder.
Scopes are drive.file + drive.readonly: writes touch just the
files and folders the software creates itself (drive.file), while
drive.readonly lets Auto Collect read queue files that Muse's
Drive connector wrote into the "Collect Queue" folder (under
drive.file alone those files are invisible to this client).
Tokens granted before drive.readonly was added keep working for
uploads; the UI offers a one-time Re-Connect so queue reading
works too. Note: under drive.file each OAuth client writes only
its own files, so each project keeps its own folder (same name)
in the user's Drive; rotation is the exception path, the primary
project does the everyday uploads.

Stdlib only (urllib) — no extra dependency to install.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

SCOPE = ("https://www.googleapis.com/auth/drive.file "
         "https://www.googleapis.com/auth/drive.readonly")
READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_BASE = "https://www.googleapis.com/drive/v3"
UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
QUOTA_REASONS = {"storageQuotaExceeded", "userRateLimitExceeded",
                 "rateLimitExceeded", "dailyLimitExceeded",
                 "quotaExceeded"}
# Resumable-upload chunk: progress is reported per chunk, so a
# smaller chunk makes the live percentage move in finer steps.
# Must stay a multiple of 256 KB (Google resumable-upload rule).
CHUNK = 2 * 1024 * 1024


def normalize_registry_key(key):
    """Upload-registry keys are outputs-relative paths with
    forward slashes, always. On Windows os.path.relpath produced
    "smart-picks\\foo.zip" keys while the zip scan produced
    "smart-picks/foo.zip", so uploaded zips showed no Drive
    badge and the On Drive filter found nothing (2026-12-17)."""
    return str(key or "").replace("\\", "/").strip("/")


class DriveError(Exception):
    def __init__(self, message, status=None, reason=""):
        super().__init__(message)
        self.status = status
        self.reason = reason


class UploadCancelled(DriveError):
    """The user cancelled this upload; not a failure to retry
    on a standby project."""


class QuotaError(DriveError):
    pass


def _next_pacific_midnight():
    tz = ZoneInfo("America/Los_Angeles")
    now = datetime.now(tz)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0,
                                            microsecond=0)
    return nxt.timestamp()


def _http(method, url, headers=None, data=None, timeout=120):
    """Returns (status, headers, body_bytes). HTTP errors are data,
    not exceptions; network errors raise DriveError."""
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise DriveError(f"Network error talking to Google: {e}")


def _api_error(status, body):
    reason, message = "", ""
    try:
        err = json.loads(body.decode("utf-8", "replace")).get("error", {})
        message = err.get("message", "")
        for item in err.get("errors") or []:
            if item.get("reason"):
                reason = item["reason"]
                break
    except (ValueError, AttributeError):
        pass
    if status == 429 or reason in QUOTA_REASONS:
        return QuotaError(message or f"Drive quota error ({status})",
                          status=status, reason=reason)
    return DriveError(message or f"Drive API error ({status})",
                      status=status, reason=reason)


class _Project:
    def __init__(self, cred_dir, filename):
        self.name = os.path.splitext(filename)[0]
        self.cred_path = os.path.join(cred_dir, filename)
        self.token_path = os.path.join(cred_dir, f"{self.name}.token.json")
        self.client_id = ""
        self.client_secret = ""
        try:
            with open(self.cred_path, encoding="utf-8") as f:
                data = json.load(f)
            inner = data.get("installed") or data.get("web") or data
            self.client_id = inner.get("client_id", "")
            self.client_secret = inner.get("client_secret", "")
        except (OSError, ValueError):
            pass

    def load_token(self):
        try:
            with open(self.token_path, encoding="utf-8") as f:
                tok = json.load(f)
            return tok if tok.get("refresh_token") else None
        except (OSError, ValueError):
            return None

    def save_token(self, tok):
        with open(self.token_path, "w", encoding="utf-8") as f:
            json.dump(tok, f, indent=2)

    @property
    def connected(self):
        return bool(self.client_id and self.load_token())


class DriveUploader:
    """Uploads files to a named Drive folder, rotating projects on
    quota errors. on_progress(filename, sent, total, project_name)."""

    def __init__(self, base_dir, on_progress=None, token_url=TOKEN_URL,
                 api_base=API_BASE, upload_base=UPLOAD_BASE,
                 auth_url=AUTH_URL):
        self.base_dir = base_dir
        self.cred_dir = os.path.join(base_dir, "drive-credentials")
        self.state_path = os.path.join(base_dir, "drive_state.json")
        self.on_progress = on_progress
        self.token_url = token_url
        self.api_base = api_base
        self.upload_base = upload_base
        self.auth_url = auth_url
        self._lock = threading.Lock()
        self._state = self._load_state()

    # -- state ------------------------------------------------------
    def _load_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("exhausted", {})
                data.setdefault("uploads", {})
                data.setdefault("folders", {})
                data.setdefault("next_index", 0)
                # Migrate legacy Windows backslash registry keys.
                data["uploads"] = {
                    normalize_registry_key(k): v
                    for k, v in (data["uploads"] or {}).items()}
                return data
        except (OSError, ValueError):
            pass
        return {"exhausted": {}, "uploads": {}, "folders": {},
                "next_index": 0}

    def _save_state(self):
        try:
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(self._state, f, indent=2)
        except OSError:
            pass

    # -- projects ---------------------------------------------------
    def _projects(self):
        out = []
        if os.path.isdir(self.cred_dir):
            for name in sorted(os.listdir(self.cred_dir)):
                if name.endswith(".json") and not name.endswith(".token.json"):
                    proj = _Project(self.cred_dir, name)
                    if proj.client_id:
                        out.append(proj)
        return out

    def resolve_primary(self, primary_project=None, projects=None):
        """The project that uploads first: the configured primary when
        it is connected, otherwise the first connected project."""
        if projects is None:
            projects = [p for p in self._projects() if p.connected]
        if not projects:
            return ""
        if primary_project:
            for proj in projects:
                if proj.name == primary_project:
                    return proj.name
        return projects[0].name

    def projects_status(self, primary_project=None):
        now = time.time()
        primary = self.resolve_primary(primary_project)
        out = []
        for proj in self._projects():
            exhausted_until = self._state["exhausted"].get(proj.name, 0)
            tok = proj.load_token() or {}
            queue_scope_ok = READONLY_SCOPE in (tok.get("scope") or "")
            out.append({"name": proj.name, "connected": proj.connected,
                        "exhausted": exhausted_until > now,
                        "queue_scope_ok": queue_scope_ok,
                        "primary": proj.name == primary})
        return out

    def uploads(self):
        return {normalize_registry_key(k): v
                for k, v in self._state["uploads"].items()}

    def record_upload_meta(self, filename, mtime):
        """Patch a registry entry's mtime to the original file's
        (uploads run from a snapshot copy whose mtime differs)."""
        with self._lock:
            entry = self._state["uploads"].get(
                normalize_registry_key(filename))
            if entry is not None:
                entry["mtime"] = mtime
                self._save_state()

    def forget_upload(self, filename):
        with self._lock:
            key = normalize_registry_key(filename)
            # Also drop a legacy backslash twin if one survives.
            legacy = key.replace("/", "\\")
            removed = False
            for k in (key, legacy):
                if k in self._state["uploads"]:
                    del self._state["uploads"][k]
                    removed = True
            if removed:
                self._save_state()

    # -- OAuth ------------------------------------------------------
    def connect(self, project_name, open_browser=True, timeout=300):
        """Loopback OAuth flow for one project. Blocking — call from a
        worker thread. Returns True when a token was saved."""
        proj = next((p for p in self._projects()
                     if p.name == project_name), None)
        if proj is None:
            raise DriveError(f"No credential file for project "
                             f"'{project_name}' in drive-credentials/.")
        captured = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                params = urllib.parse.parse_qs(
                    urllib.parse.urlparse(self.path).query)
                captured["code"] = (params.get("code") or [""])[0]
                captured["error"] = (params.get("error") or [""])[0]
                body = (b"<html><body style='font-family:sans-serif'>"
                        b"<h3>Google Drive connected.</h3>"
                        b"<p>You can close this tab and return to the "
                        b"ASIN Scraper.</p></body></html>")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/"
        auth_params = urllib.parse.urlencode({
            "client_id": proj.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "access_type": "offline",
            "prompt": "consent",
        })
        url = f"{self.auth_url}?{auth_params}"
        if open_browser:
            webbrowser.open(url)
        server.timeout = timeout
        try:
            server.handle_request()
        finally:
            server.server_close()
        if captured.get("error"):
            raise DriveError(f"Google sign-in was declined: "
                             f"{captured['error']}")
        if not captured.get("code"):
            raise DriveError("Google sign-in timed out — try Connect again.")
        tok = self._exchange_code(proj, captured["code"], redirect_uri)
        proj.save_token(tok)
        return True

    def _exchange_code(self, proj, code, redirect_uri):
        data = urllib.parse.urlencode({
            "code": code,
            "client_id": proj.client_id,
            "client_secret": proj.client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }).encode()
        status, _h, body = _http(
            "POST", self.token_url,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=data)
        if status != 200:
            raise _api_error(status, body)
        tok = json.loads(body.decode())
        tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600))
        return tok

    def _access_token(self, proj):
        tok = proj.load_token()
        if not tok:
            raise DriveError(f"Project '{proj.name}' is not connected.")
        if tok.get("expires_at", 0) > time.time() + 60:
            return tok["access_token"]
        data = urllib.parse.urlencode({
            "client_id": proj.client_id,
            "client_secret": proj.client_secret,
            "refresh_token": tok["refresh_token"],
            "grant_type": "refresh_token",
        }).encode()
        status, _h, body = _http(
            "POST", self.token_url,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=data)
        if status != 200:
            err = _api_error(status, body)
            if status == 400 and "invalid_grant" in body.decode(
                    "utf-8", "replace"):
                # Token revoked/expired for good — drop it so the UI
                # offers Connect again instead of failing forever.
                try:
                    os.remove(proj.token_path)
                except OSError:
                    pass
                raise DriveError(
                    f"Google sign-in for '{proj.name}' expired — press "
                    f"Connect again in the Video Inputs tab.")
            raise err
        fresh = json.loads(body.decode())
        tok["access_token"] = fresh["access_token"]
        tok["expires_at"] = time.time() + int(fresh.get("expires_in", 3600))
        proj.save_token(tok)
        return tok["access_token"]

    # -- Drive API --------------------------------------------------
    def _api(self, proj, method, path, params=None, json_body=None):
        url = f"{self.api_base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": f"Bearer {self._access_token(proj)}"}
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode()
            headers["Content-Type"] = "application/json"
        status, _h, body = _http(method, url, headers=headers, data=data)
        if status not in (200, 201):
            raise _api_error(status, body)
        return json.loads(body.decode()) if body else {}

    def _folder_alive(self, proj, folder_id):
        """True when the cached folder still exists and is not trashed.
        A deleted/trashed folder (the user cleaned up a duplicate)
        must not be reused — the upload would fail on a dead parent."""
        try:
            meta = self._api(proj, "GET", f"/files/{folder_id}",
                             params={"fields": "id,name,mimeType,trashed"})
        except DriveError as exc:
            if exc.status == 404:
                return False
            raise
        return (not meta.get("trashed")
                and meta.get("mimeType")
                == "application/vnd.google-apps.folder")

    def _folder_cache(self, proj):
        """Per-project folder cache {folder_name: id}. Migrates the
        old single-folder shape {"name": ..., "id": ...} in place,
        so existing installs keep their cached Video Inputs folder
        while new folders (Collect Queue, a second channel's zip
        folder) cache beside it."""
        cached = self._state["folders"].get(proj.name)
        if isinstance(cached, dict) and cached.get("id"):
            migrated = {cached.get("name") or "Video Inputs":
                        cached["id"]}
            self._state["folders"][proj.name] = migrated
            self._save_state()
            return migrated
        if not isinstance(cached, dict):
            cached = {}
            self._state["folders"][proj.name] = cached
        return cached

    def _find_folder(self, proj, folder_name, create=False):
        cache = self._folder_cache(proj)
        folder_id = cache.get(folder_name)
        if folder_id:
            if self._folder_alive(proj, folder_id):
                return folder_id
            del cache[folder_name]
            self._save_state()
        q = (f"name = '{folder_name.replace(chr(39), chr(92) + chr(39))}' and "
             f"mimeType = 'application/vnd.google-apps.folder' "
             f"and trashed = false")
        found = self._api(proj, "GET", "/files",
                          params={"q": q, "fields": "files(id,name)"})
        files = found.get("files") or []
        if files:
            folder_id = files[0]["id"]
        elif create:
            created = self._api(proj, "POST", "/files", json_body={
                "name": folder_name,
                "mimeType": "application/vnd.google-apps.folder"})
            folder_id = created["id"]
        else:
            return None
        cache[folder_name] = folder_id
        self._save_state()
        return folder_id

    def _ensure_folder(self, proj, folder_name):
        return self._find_folder(proj, folder_name, create=True)

    def _upload_with_project(self, proj, local_path, folder_name,
                             should_cancel=None, record_name=None):
        if should_cancel and should_cancel():
            raise UploadCancelled("Upload cancelled by user.")
        folder_id = self._ensure_folder(proj, folder_name)
        filename = record_name or os.path.basename(local_path)
        total = os.path.getsize(local_path)
        token = self._access_token(proj)
        meta = json.dumps({"name": filename,
                           "parents": [folder_id]}).encode()
        status, headers, body = _http(
            "POST", f"{self.upload_base}/files?uploadType=resumable",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json; charset=UTF-8",
                     "X-Upload-Content-Type": "application/zip",
                     "X-Upload-Content-Length": str(total)},
            data=meta)
        if status not in (200, 201):
            raise _api_error(status, body)
        session = headers.get("Location") or headers.get("location")
        if not session:
            raise DriveError("Drive did not return an upload session.")
        sent = 0
        with open(local_path, "rb") as f:
            while sent < total:
                if should_cancel and should_cancel():
                    raise UploadCancelled("Upload cancelled by user.")
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                end = sent + len(chunk) - 1
                status, headers, body = _http(
                    "PUT", session,
                    headers={"Content-Length": str(len(chunk)),
                             "Content-Range":
                                 f"bytes {sent}-{end}/{total}"},
                    data=chunk, timeout=300)
                if status in (200, 201):
                    sent = total
                    if self.on_progress:
                        self.on_progress(filename, sent, total, proj.name)
                    return json.loads(body.decode())["id"]
                if status == 308:
                    rng = headers.get("Range") or headers.get("range") or ""
                    m = rng.rsplit("-", 1)[-1]
                    sent = int(m) + 1 if m.isdigit() else end + 1
                    f.seek(sent)
                    if self.on_progress:
                        self.on_progress(filename, sent, total, proj.name)
                    continue
                raise _api_error(status, body)
        raise DriveError("Upload ended without a Drive file id.")

    # -- channel project resolution ----------------------------------
    def _channel_projects(self, project_names=None):
        """Connected projects for one channel. project_names empty
        means every connected project (the Smart Picks primary/
        standby set under its one account); a channel with its own
        Google account names its project(s), so its uploads can
        never land in another channel's Drive."""
        projects = [p for p in self._projects() if p.connected]
        if project_names:
            wanted = set(project_names)
            projects = [p for p in projects if p.name in wanted]
        else:
            # Unpinned channel (Smart Picks): never borrow another
            # channel's named account project (neat-habitat), or
            # its queue/zips can land in the wrong Drive.
            projects = [p for p in projects
                        if p.name != "neat-habitat"] or projects
        return projects

    def channel_connected(self, project_names=None):
        return bool(self._channel_projects(project_names))

    def _channel_primary(self, primary_project=None,
                         project_names=None):
        projects = self._channel_projects(project_names)
        if not projects:
            raise DriveError("No Google Drive project is connected "
                             "for this channel yet.")
        name = self.resolve_primary(primary_project, projects)
        return next(p for p in projects if p.name == name)

    def _api_raw(self, proj, method, path, params=None):
        """Like _api but returns body bytes (file downloads)."""
        url = f"{self.api_base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": f"Bearer {self._access_token(proj)}"}
        status, _h, body = _http(method, url, headers=headers)
        if status not in (200, 201):
            raise _api_error(status, body)
        return body

    def list_folder_files(self, folder_name, primary_project=None,
                          project_names=None):
        """Files in a named folder, via the channel's primary
        project. Returns [] when the folder does not exist. Queue
        files written by Muse's Drive connector are visible only
        when the token carries drive.readonly (projects_status
        reports queue_scope_ok; older tokens need one Re-Connect)."""
        proj = self._channel_primary(primary_project, project_names)
        # Merge across every folder with this name: the queue folder
        # may exist twice (Muse's connector created one; the report
        # fallback may create an app-owned one), and queue files
        # must be found in either. Reads bypass the upload cache.
        q = (f"name = '{folder_name.replace(chr(39), chr(92) + chr(39))}' and "
             f"mimeType = 'application/vnd.google-apps.folder' "
             f"and trashed = false")
        folders = self._api(
            proj, "GET", "/files",
            params={"q": q, "fields": "files(id,name)"}).get("files") or []
        merged, seen_ids = [], set()
        for folder in folders:
            page_token = ""
            while True:
                params = {
                    "q": f"'{folder['id']}' in parents "
                         f"and trashed = false",
                    "fields": "nextPageToken,files(id,name,size,"
                              "modifiedTime,mimeType)",
                    "pageSize": "200"}
                if page_token:
                    params["pageToken"] = page_token
                found = self._api(proj, "GET", "/files",
                                  params=params)
                for f in found.get("files") or []:
                    if f.get("id") not in seen_ids:
                        seen_ids.add(f.get("id"))
                        merged.append(f)
                page_token = found.get("nextPageToken") or ""
                if not page_token:
                    break
        return merged

    def test_channel_folders(self, queue_folder, zip_folder,
                             primary_project=None,
                             project_names=None):
        """Read-only connection test for one Auto Collect channel.

        GET requests only: confirms the channel's primary project
        token works, whether the queue / zip folders exist, and
        how many queue JSON files / zips they hold. Never creates
        folders, never writes, never touches the folder cache —
        safe to click any time (the UI still refuses it while an
        Auto Collect run is in flight)."""
        proj = self._channel_primary(primary_project, project_names)

        def folder_files(folder_name):
            q = (f"name = '{folder_name.replace(chr(39), chr(92) + chr(39))}' and "
                 f"mimeType = 'application/vnd.google-apps.folder' "
                 f"and trashed = false")
            folders = self._api(
                proj, "GET", "/files",
                params={"q": q, "fields": "files(id,name)"}
            ).get("files") or []
            merged, seen_ids = [], set()
            for folder in folders:
                found = self._api(
                    proj, "GET", "/files",
                    params={"q": f"'{folder['id']}' in parents and trashed = false",
                            "fields": "files(id,name,mimeType)",
                            "pageSize": "200"})
                for f in found.get("files") or []:
                    if f.get("id") not in seen_ids:
                        seen_ids.add(f.get("id"))
                        merged.append(f)
            return bool(folders), merged

        queue_exists, queue_files = folder_files(queue_folder)
        zip_exists, zip_files = folder_files(zip_folder)
        queue_json = [f for f in queue_files
                      if (f.get("name") or "").endswith(".json")
                      and not (f.get("name") or "").startswith(
                          "collect-report-")]
        zips = [f for f in zip_files
                if (f.get("name") or "").endswith(".zip")]
        return {
            "project": proj.name,
            "queueFolder": queue_folder,
            "queueFolderExists": queue_exists,
            "queueFiles": len(queue_json),
            "zipFolder": zip_folder,
            "zipFolderExists": zip_exists,
            "zipFiles": len(zips),
        }

    def download_file(self, file_id, dest_path, primary_project=None,
                      project_names=None):
        proj = self._channel_primary(primary_project, project_names)
        body = self._api_raw(proj, "GET", f"/files/{file_id}",
                             params={"alt": "media"})
        tmp = dest_path + ".part"
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, dest_path)
        return dest_path

    def upload_small_file(self, local_path, folder_name,
                          primary_project=None, project_names=None,
                          record_name=None):
        """Upload a small file (collect reports) without touching
        the zip upload registry. Returns the Drive file id.

        The queue folder is created by Muse's Drive connector, and
        under drive.file a client may be refused write access to a
        folder it did not create. If the folder upload is refused,
        fall back to an app-owned folder of the same name (cache
        invalidated first) so the report still lands in Drive;
        Muse finds reports by file name either way."""
        proj = self._channel_primary(primary_project, project_names)
        try:
            return self._upload_with_project(
                proj, local_path, folder_name, record_name=record_name)
        except DriveError:
            cache = self._folder_cache(proj)
            cache.pop(folder_name, None)
            self._save_state()
            created = self._api(proj, "POST", "/files", json_body={
                "name": folder_name,
                "mimeType": "application/vnd.google-apps.folder"})
            cache[folder_name] = created["id"]
            self._save_state()
            return self._upload_with_project(
                proj, local_path, folder_name, record_name=record_name)

    def trash_same_name(self, folder_name, filename,
                        primary_project=None, project_names=None):
        """Trash every file with this name in the folder (recollect
        replace: the old zip is the bad one being superseded).
        Trashing is recoverable for 30 days. Returns how many
        files were trashed; per-file failures are skipped."""
        proj = self._channel_primary(primary_project, project_names)
        trashed = 0
        for f in self.list_folder_files(
                folder_name, primary_project=primary_project,
                project_names=project_names):
            if f.get("name") != filename or not f.get("id"):
                continue
            try:
                self._api(proj, "PATCH", f"/files/{f['id']}",
                          json_body={"trashed": True})
                trashed += 1
            except DriveError:
                continue
        return trashed

    def zip_name_exists(self, folder_name, filename,
                        primary_project=None, project_names=None):
        """True when the channel's zip folder already holds a file
        with this name (auto-collect duplicate guard)."""
        try:
            files = self.list_folder_files(
                folder_name, primary_project=primary_project,
                project_names=project_names)
        except DriveError:
            return False
        return any(f.get("name") == filename for f in files)

    # -- public upload, primary-first with standby fallback ----------
    def upload_file(self, local_path, folder_name="Video Inputs",
                    primary_project=None, should_cancel=None,
                    record_name=None, project_names=None,
                    registry_key=None):
        """Upload one file with the primary project. Standby projects
        take over only when the primary hits its quota or fails, so
        normal uploads all land in the primary project's folder.
        record_name names the Drive file when local_path is a
        snapshot copy; registry_key keys the uploads registry when
        two channels could hold the same zip filename (defaults to
        the Drive filename). project_names restricts the upload to
        one channel's project set. Returns {project, file_id,
        filename, primary, fallback}."""
        filename = record_name or os.path.basename(local_path)
        if not os.path.isfile(local_path):
            raise DriveError(f"Local zip not found: {filename}")
        projects = self._channel_projects(project_names)
        if not projects:
            raise DriveError("No Google Drive project is connected yet — "
                             "connect one in the Video Inputs tab.")
        primary_name = self.resolve_primary(primary_project, projects)
        primary = next(p for p in projects if p.name == primary_name)
        now = time.time()
        order = [p for p in [primary]
                 + [p for p in projects if p is not primary]
                 if self._state["exhausted"].get(p.name, 0) <= now]
        if not order:
            raise DriveError("All connected Drive projects hit their "
                             "quota for today — try again tomorrow.")
        errors = []
        for proj in order:
            try:
                file_id = self._upload_with_project(
                    proj, local_path, folder_name,
                    should_cancel=should_cancel, record_name=filename)
            except UploadCancelled:
                raise
            except QuotaError as exc:
                with self._lock:
                    self._state["exhausted"][proj.name] = \
                        _next_pacific_midnight()
                    self._save_state()
                errors.append(f"{proj.name}: {exc}")
                continue
            except DriveError as exc:
                # Sign-in or API failure on this project — the standby
                # project may still succeed.
                errors.append(f"{proj.name}: {exc}")
                continue
            fallback = proj.name != primary_name
            with self._lock:
                self._state["uploads"][
                    normalize_registry_key(
                        registry_key or filename)] = {
                    "project": proj.name, "file_id": file_id,
                    "folder": folder_name, "primary": primary_name,
                    "fallback": fallback,
                    "uploaded_at": datetime.now().isoformat(
                        timespec="seconds"),
                    "size": os.path.getsize(local_path),
                    "mtime": os.path.getmtime(local_path)}
                self._save_state()
            return {"project": proj.name, "file_id": file_id,
                    "filename": filename, "primary": primary_name,
                    "fallback": fallback, "errors": errors}
        raise DriveError(f"Drive upload failed for {filename} on all "
                         f"available projects: {'; '.join(errors)}")
