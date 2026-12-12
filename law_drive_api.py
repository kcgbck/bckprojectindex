"""Access only the approved project paths using the existing rclone Drive OAuth session."""
import configparser
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


ID = re.compile(r"[A-Za-z0-9_-]{1,150}")
FOLDER = "application/vnd.google-apps.folder"
FILE_FIELDS = "id,name,mimeType,parents,size,sha256Checksum,trashed,capabilities(canEdit,canDownload)"
API_ROOT = "https://www.googleapis.com"


class DriveError(RuntimeError):
    def __init__(self, category, http=None, stage=None):
        super().__init__(category)
        self.category = category
        self.http = http
        self.stage = stage


class RejectRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def id_path(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise DriveError("INVALID_DRIVE_ID")
    return value


class Drive:
    def __init__(self, config: Path):
        self._config = config
        token = self._config_token()
        try:
            expires = datetime.fromisoformat(token["expiry"])
        except (KeyError, TypeError, ValueError):
            expires = None
        if expires is None or expires.tzinfo is None or expires <= datetime.now(timezone.utc) + timedelta(minutes=2):
            token = self._refresh_token()
        self._token = token["access_token"]
        self._token_expiry = datetime.fromisoformat(token["expiry"]) if token.get("expiry") else None
        self._open = build_opener(RejectRedirect()).open

    def _config_token(self):
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(self._config, encoding="utf-8")
            if parser.get("gdrive", "type") != "drive":
                raise DriveError("AUTH_REQUIRED", stage="CONFIG")
            config = parser["gdrive"]
            self._scope = config.get("scope", "drive")
            if config.get("team_drive") or self._scope not in {"drive", "drive.readonly"}:
                raise DriveError("AUTH_REQUIRED", stage="UNSUPPORTED_RCLONE_SCOPE")
            self.root = id_path(config.get("root_folder_id") or "root")
            token = json.loads(parser["gdrive"]["token"])
            if not isinstance(token["access_token"], str) or not token["access_token"]:
                raise DriveError("AUTH_REQUIRED", stage="CONFIG")
            return token
        except (OSError, configparser.Error, TypeError, KeyError, json.JSONDecodeError) as exc:
            raise DriveError("AUTH_REQUIRED", stage="CONFIG") from exc

    def _refresh_token(self):
        # rclone refreshes the existing OAuth session in the protected config.
        try:
            probe = subprocess.run(["rclone", "--config", str(self._config), "--contimeout", "10s", "--timeout", "20s",
                                    "--low-level-retries", "1", "--retries", "1", "about", "gdrive:", "--json"],
                                   capture_output=True, timeout=85, check=False)
            if probe.returncode:
                details = probe.stderr.lower()
                auth = any(term in details for term in
                           (b"invalid_grant", b"unauthorized", b"expired", b"config section", b"no token"))
                timed_out = any(term in details for term in (b"timeout", b"deadline exceeded", b"timed out"))
                stage = "RCLONE_AUTH_REJECTED" if auth else "RCLONE_NETWORK_TIMEOUT" if timed_out else "RCLONE_FAILED"
                raise DriveError("AUTH_REQUIRED" if auth else "RETRY_PENDING", stage=stage)
            return self._config_token()
        except OSError as exc:
            raise DriveError("RETRY_PENDING", stage="RCLONE_UNAVAILABLE") from exc
        except subprocess.TimeoutExpired as exc:
            raise DriveError("RETRY_PENDING", stage="RCLONE_TIMEOUT") from exc

    def verify_write_session(self):
        if (self._scope != "drive" or not self._token_expiry or not self._token_expiry.tzinfo
                or self._token_expiry < datetime.now(timezone.utc) + timedelta(minutes=25)):
            raise DriveError("AUTH_REQUIRED", stage="INSUFFICIENT_WRITE_SESSION")

    def call(self, path, params=None, *, method="GET", data=None, content_type=None, media_limit=None):
        url = API_ROOT + path + ("?" + urlencode(params) if params else "")
        headers = {"Authorization": "Bearer " + self._token}
        if content_type:
            headers["Content-Type"] = content_type
        try:
            with self._open(Request(url, data=data, method=method, headers=headers), timeout=45) as response:
                if media_limit is not None:
                    body = response.read(media_limit + 1)
                    if len(body) > media_limit:
                        raise DriveError("REMOTE_SIZE_MISMATCH")
                    return body
                return json.loads(response.read(2 * 1024 * 1024 + 1))
        except HTTPError as exc:
            reasons = set()
            try:
                reasons = {row.get("reason") for row in json.loads(exc.read(16384))["error"].get("errors", [])}
            except (KeyError, ValueError, AttributeError, TypeError):
                pass
            if exc.code == 401 or "authError" in reasons:
                category = "AUTH_REQUIRED"
            elif "storageQuotaExceeded" in reasons:
                category = "QUOTA_BLOCKED"
            elif exc.code in (409, 429) or exc.code >= 500 or reasons & {"rateLimitExceeded", "userRateLimitExceeded"}:
                category = "RETRY_PENDING"
            else:
                category = "DRIVE_API_REJECTED"
            raise DriveError(category, exc.code, "DRIVE_API") from None
        except (URLError, TimeoutError, OSError, ValueError):
            stage = "DRIVE_QUOTA_REQUEST" if path.endswith("/about") else "DRIVE_INVENTORY_REQUEST"
            raise DriveError("RETRY_PENDING", stage=stage) from None

    def quota(self):
        return self.call("/drive/v3/about", {"fields": "storageQuota"})["storageQuota"]

    def children(self, parent, *, trash=False):
        query = f"'{id_path(parent)}' in parents and trashed = {str(trash).lower()}"
        return self._files("drive", query)

    def _files(self, space, query):
        token = None
        seen = set()
        while True:
            params = {"q": query, "spaces": space, "fields": "nextPageToken,files(" + FILE_FIELDS + ")", "pageSize": 100}
            if token:
                params["pageToken"] = token
            response = self.call("/drive/v3/files", params)
            yield from response["files"]
            token = response.get("nextPageToken")
            if not token:
                return
            if token in seen:
                raise DriveError("DRIVE_REPEAT_PAGE")
            seen.add(token)

    def revisions(self, file_id):
        token = None
        seen = set()
        while True:
            params = {"fields": "nextPageToken,revisions(keepForever,size)", "pageSize": 100}
            if token:
                params["pageToken"] = token
            response = self.call(f"/drive/v3/files/{id_path(file_id)}/revisions", params)
            yield from response.get("revisions", ())
            token = response.get("nextPageToken")
            if not token:
                return
            if token in seen:
                raise DriveError("DRIVE_REPEAT_PAGE")
            seen.add(token)

    def read(self, file_id, limit):
        return self.call(f"/drive/v3/files/{id_path(file_id)}", {"alt": "media"}, media_limit=limit)

    def metadata(self, file_id):
        return self.call(f"/drive/v3/files/{id_path(file_id)}", {"fields": FILE_FIELDS})

    def private_state(self, file_id, project):
        item = self.metadata(file_id)
        response = self.call(f"/drive/v3/files/{id_path(file_id)}/permissions",
                             {"fields": "nextPageToken,permissions(type,role)", "pageSize": 100})
        if (response.get("nextPageToken") or response.get("permissions") != [{"type": "user", "role": "owner"}]
                or item["id"] != file_id or item.get("parents") != [project] or item["name"] != "drive-sync-status.json"
                or item["mimeType"] != "application/json" or item.get("trashed")
                or not item.get("capabilities", {}).get("canEdit")):
            raise DriveError("PRIVATE_CHECKPOINT_REQUIRED")

    def reserve(self):
        return id_path(self.call("/drive/v3/files/generateIds", {"count": 1, "space": "drive"})["ids"][0])

    def create(self, file_id, parent, name, data, content_type):
        boundary = uuid4().hex.encode("ascii")
        facts = json.dumps({"id": id_path(file_id), "name": name, "parents": [id_path(parent)]}).encode("utf-8")
        payload = (b"--" + boundary + b"\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n" + facts +
                   b"\r\n--" + boundary + b"\r\nContent-Type: " + content_type.encode("ascii") + b"\r\n\r\n" +
                   data + b"\r\n--" + boundary + b"--\r\n")
        return self.call("/upload/drive/v3/files", {"uploadType": "multipart", "fields": FILE_FIELDS},
                         method="POST", data=payload, content_type="multipart/related; boundary=" + boundary.decode())

    def update(self, file_id, data, content_type):
        return self.call(f"/upload/drive/v3/files/{id_path(file_id)}",
                         {"uploadType": "media", "fields": FILE_FIELDS, "keepRevisionForever": "false"},
                         method="PATCH", data=data, content_type=content_type)
