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
Scope is drive.file only — the software can touch just the files
and folders it creates itself. Note: under drive.file each OAuth
client sees only its own files, so each project keeps its own
folder (same name) in the user's Drive; rotation is the exception
path, the primary project does the everyday uploads.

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

SCOPE = "https://www.googleapis.com/auth/drive.file"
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
            out.append({"name": proj.name, "connected": proj.connected,
                        "exhausted": exhausted_until > now,
                        "primary": proj.name == primary})
        return out

    def uploads(self):
        return dict(self._state["uploads"])

    def record_upload_meta(self, filename, mtime):
        """Patch a registry entry's mtime to the original file's
        (uploads run from a snapshot copy whose mtime differs)."""
        with self._lock:
            entry = self._state["uploads"].get(filename)
            if entry is not None:
                entry["mtime"] = mtime
                self._save_state()

    def forget_upload(self, filename):
        with self._lock:
            if filename in self._state["uploads"]:
                del self._state["uploads"][filename]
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

    def _ensure_folder(self, proj, folder_name):
        cached = self._state["folders"].get(proj.name)
        if cached and cached.get("id"):
            if self._folder_alive(proj, cached["id"]):
                if cached.get("name") != folder_name:
                    cached["name"] = folder_name
                    self._save_state()
                return cached["id"]
            del self._state["folders"][proj.name]
            self._save_state()
        q = (f"name = '{folder_name.replace(chr(39), chr(92) + chr(39))}' and "
             f"mimeType = 'application/vnd.google-apps.folder' "
             f"and trashed = false")
        found = self._api(proj, "GET", "/files",
                          params={"q": q, "fields": "files(id,name)"})
        files = found.get("files") or []
        if files:
            folder_id = files[0]["id"]
        else:
            created = self._api(proj, "POST", "/files", json_body={
                "name": folder_name,
                "mimeType": "application/vnd.google-apps.folder"})
            folder_id = created["id"]
        self._state["folders"][proj.name] = {"name": folder_name,
                                             "id": folder_id}
        self._save_state()
        return folder_id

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

    # -- public upload, primary-first with standby fallback ----------
    def upload_file(self, local_path, folder_name="Video Inputs",
                    primary_project=None, should_cancel=None,
                    record_name=None):
        """Upload one file with the primary project. Standby projects
        take over only when the primary hits its quota or fails, so
        normal uploads all land in the primary project's folder.
        record_name names the Drive file + registry entry when
        local_path is a snapshot copy. Returns {project, file_id,
        filename, primary, fallback}."""
        filename = record_name or os.path.basename(local_path)
        if not os.path.isfile(local_path):
            raise DriveError(f"Local zip not found: {filename}")
        projects = [p for p in self._projects() if p.connected]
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
                self._state["uploads"][filename] = {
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
