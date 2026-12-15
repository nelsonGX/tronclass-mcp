from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import fnmatch
import html
import io
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import requests

from tronclass_api_catalog import TRONCLASS_API_COUNT, TRONCLASS_API_GROUPS, TRONCLASS_METHOD_COUNT

logger = logging.getLogger("tronclass.mcp")

_MCP_SERVER_AVAILABLE = False
try:
    from mcp.server.fastmcp import Context, FastMCP
    from mcp.types import ImageContent, TextContent

    _MCP_SERVER_AVAILABLE = True
except ImportError:
    FastMCP = None  # type: ignore[assignment,misc]
    Context = None  # type: ignore[assignment,misc]


__version__ = "0.4.1"
# Newest first. server_info shows these so a client can tell when it needs to reconnect.
_CHANGELOG = [
    "0.4.1: submit_homework_uploads posts to /api/course/activities/{id}/submissions with the web app's body "
    "(the per-student endpoint returned 500).",
    "0.4.0: create_upload_link (HTTP transport) returns a one-time URL that a remote client PUTs a file to "
    "(e.g. curl -T), so large files reach TronClass without base64 in a tool call; get_upload_link_status "
    "reads the result back. raw_api can POST/PUT/PATCH/DELETE in the student toolset, takes list bodies, "
    "full TronClass URLs and JSON-encoded object params, and never follows a redirect off the TronClass host "
    "with the session; get_homework falls back to the activity endpoint.",
    "0.3.0: download_file caches fetched files for a few minutes, so base64 chunks no longer re-download "
    "the whole file; new mode='link' (HTTP transport) returns a temporary URL that serves the raw file.",
    "0.2.0: strip response headers (no session token in results); toolsets (read/student/all); "
    "raw_api GET-only by default; slim + paginated activities, courses default to the current semester; "
    "forum, course bulletin, read-status, what's-due and URL-resolver tools; download_file renders PDF pages, "
    "returns xlsx rows per sheet, real base64 in byte ranges, and accepts signed file URLs; output size guard.",
    "0.1.0: initial release.",
]

DEFAULT_BASE_URL = "https://elearn2.fju.edu.tw"
DEFAULT_LOGIN_USER_AGENT = "TronClass/2.14.5 (iPhone; iOS 26.2; Scale/3.00)"
DEFAULT_API_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) TronClass/common"
)
_DEFAULT_GROUP_LIMIT = 100
_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
_DEFAULT_MAX_OUTPUT_CHARS = 90_000
_DEFAULT_BASE64_CHUNK = 60_000
_DEFAULT_DOWNLOAD_CACHE_SECONDS = 600
_DEFAULT_DOWNLOAD_LINK_SECONDS = 900
_DOWNLOAD_STORE_MAX_BYTES = 200 * 1024 * 1024
_DOWNLOAD_ROUTE_PREFIX = "/dl"
_DEFAULT_UPLOAD_LINK_SECONDS = 900
_DEFAULT_UPLOAD_MAX_MB = 100
_MAX_PENDING_UPLOAD_LINKS = 20
_UPLOAD_ROUTE_PREFIX = "/ul"
_MAX_PAGE_IMAGES = 8
_ERROR_TEXT_CHARS = 2_000
# FJU and most TronClass deployments this server targets are in Taiwan (UTC+8).
_LOCAL_TZ = timezone(timedelta(hours=8))
_TEXT_EXTENSIONS = {
    ".txt", ".md", ".csv", ".tsv", ".json", ".xml", ".html", ".htm", ".py", ".java",
    ".c", ".h", ".cpp", ".js", ".ts", ".sql", ".r", ".m", ".ipynb", ".yaml", ".yml",
}
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
_TEXTUAL_CONTENT_TYPES = ("text/", "application/json", "application/xml", "application/javascript", "+json", "+xml")

TOOLSETS = ("read", "student", "all")
_TOOLSET_RANK = {name: rank for rank, name in enumerate(TOOLSETS)}
DEFAULT_TOOLSET = "student"


class TronClassError(RuntimeError):
    """Base exception for TronClass failures."""


class TronClassAuthError(TronClassError):
    """Raised when login or session refresh fails."""


@dataclass(slots=True)
class TronClassConfig:
    base_url: str = DEFAULT_BASE_URL
    username: Optional[str] = None
    password: Optional[str] = None
    request_timeout: int = 30
    verify_tls: bool = True
    login_user_agent: str = DEFAULT_LOGIN_USER_AGENT
    api_user_agent: str = DEFAULT_API_USER_AGENT

    @classmethod
    def from_env(cls) -> "TronClassConfig":
        return cls(
            base_url=os.getenv("TRONCLASS_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
            username=os.getenv("TRONCLASS_USERNAME"),
            password=os.getenv("TRONCLASS_PASSWORD"),
            request_timeout=int(os.getenv("TRONCLASS_TIMEOUT", "30")),
            verify_tls=_env_bool("TRONCLASS_VERIFY_TLS", True),
            login_user_agent=os.getenv("TRONCLASS_LOGIN_USER_AGENT", DEFAULT_LOGIN_USER_AGENT),
            api_user_agent=os.getenv("TRONCLASS_API_USER_AGENT", DEFAULT_API_USER_AGENT),
        )

    def validate_credentials(self) -> None:
        if not self.username or not self.password:
            raise TronClassAuthError(
                "Missing TronClass credentials. Set TRONCLASS_USERNAME and TRONCLASS_PASSWORD."
            )


def load_dotenv(*paths: Path) -> None:
    """Load KEY=VALUE lines from .env files without overriding variables already set."""
    for path in paths:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.removeprefix("export ").strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key, value)


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


# Indirection so tests can move time forward.
_clock = time.monotonic


class _ExpiringStore:
    """Thread-safe in-memory map whose entries expire after ttl seconds.

    The total size is capped at max_bytes; the oldest entries are dropped first, and an
    entry larger than the cap is not stored at all.
    """

    def __init__(self, ttl: float, max_bytes: int = _DOWNLOAD_STORE_MAX_BYTES):
        self.ttl = ttl
        self.max_bytes = max_bytes
        self._entries: "OrderedDict[Any, tuple[float, int, Any]]" = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    def put(self, key: Any, value: Any, size: int) -> bool:
        if self.ttl <= 0 or size > self.max_bytes:
            return False
        with self._lock:
            self._drop(key)
            self._entries[key] = (_clock() + self.ttl, size, value)
            self._size += size
            self._prune()
        return True

    def get(self, key: Any) -> Any:
        with self._lock:
            self._prune()
            entry = self._entries.get(key)
            return entry[2] if entry else None

    def _drop(self, key: Any) -> None:
        entry = self._entries.pop(key, None)
        if entry:
            self._size -= entry[1]

    def _prune(self) -> None:
        now = _clock()
        for key in [key for key, (expires, _, _) in self._entries.items() if expires <= now]:
            self._drop(key)
        while self._size > self.max_bytes and self._entries:
            self._drop(next(iter(self._entries)))


def _safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", Path(name).name).strip() or "download"


def _content_disposition(name: str) -> str:
    """attachment header that survives non-ASCII names (latin-1-only header values)."""
    fallback = re.sub(r'[^\x20-\x7e]|["\\]', "_", name) or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def _public_base_url(ctx: Any) -> str:
    """Public origin for download links: TRONCLASS_PUBLIC_URL, else the incoming request's host.

    Tunnels and reverse proxies (cloudflared, Caddy, nginx) keep the public Host header and
    set X-Forwarded-Proto, so the request tells us how the client reached the server.
    """
    configured = os.getenv("TRONCLASS_PUBLIC_URL", "").strip().rstrip("/")
    if configured:
        return configured
    request = None
    if ctx is not None:
        try:
            request = ctx.request_context.request
        except ValueError:
            request = None
    headers = getattr(request, "headers", None)
    if not headers:
        raise TronClassError("Cannot tell this server's public URL. Set TRONCLASS_PUBLIC_URL, e.g. https://my-tunnel.example.com.")
    scheme = (headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()
    host = (headers.get("x-forwarded-host") or headers.get("host") or "").split(",")[0].strip()
    if scheme not in ("http", "https") or not host or not re.fullmatch(r"[A-Za-z0-9.\-\[\]:]+", host):
        raise TronClassError("Cannot tell this server's public URL. Set TRONCLASS_PUBLIC_URL, e.g. https://my-tunnel.example.com.")
    return f"{scheme}://{host}"


class _UploadTickets:
    """One-time upload tickets for create_upload_link.

    A ticket is pending until a PUT/POST claims it, then done (the TronClass upload result is
    kept for get_upload_link_status). A failed upload puts the ticket back to pending so the
    client can retry the same URL. Tickets expire after ttl seconds whatever their state, and
    at most max_pending unused tickets exist at once.
    """

    def __init__(self, ttl: float, max_pending: int = _MAX_PENDING_UPLOAD_LINKS):
        self.ttl = ttl
        self.max_pending = max_pending
        self._entries: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def create(self, target: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if self.ttl <= 0:
            raise TronClassError("Upload links are disabled (TRONCLASS_UPLOAD_LINK_SECONDS is 0).")
        with self._lock:
            self._prune()
            pending = sum(1 for entry in self._entries.values() if entry["state"] == "pending")
            if pending >= self.max_pending:
                raise TronClassError(
                    f"{pending} upload links are still unused. Use or let them expire (up to "
                    f"{int(self.ttl)} s) before creating more."
                )
            ticket = secrets.token_urlsafe(32)
            entry = {"state": "pending", "expires": _clock() + self.ttl, "target": dict(target), "result": None}
            self._entries[ticket] = entry
            return ticket, dict(entry)

    def claim(self, ticket: str) -> tuple[str, Optional[dict[str, Any]]]:
        """Atomically move a pending ticket to uploading. Returns (state, target)."""
        with self._lock:
            self._prune()
            entry = self._entries.get(ticket)
            if entry is None:
                return "missing", None
            if entry["state"] != "pending":
                return entry["state"], None
            entry["state"] = "uploading"
            return "claimed", dict(entry["target"])

    def release(self, ticket: str, error: Optional[str] = None) -> None:
        with self._lock:
            entry = self._entries.get(ticket)
            if entry is not None and entry["state"] == "uploading":
                entry["state"] = "pending"
                entry["last_error"] = error

    def finish(self, ticket: str, result: dict[str, Any]) -> None:
        with self._lock:
            entry = self._entries.get(ticket)
            if entry is not None:
                entry["state"] = "done"
                entry["result"] = result

    def status(self, ticket: str) -> Optional[dict[str, Any]]:
        with self._lock:
            self._prune()
            entry = self._entries.get(ticket)
            if entry is None:
                return None
            return {
                "state": entry["state"],
                "target": dict(entry["target"]),
                "result": entry["result"],
                "last_error": entry.get("last_error"),
                "expires_in_seconds": max(0, int(entry["expires"] - _clock())),
            }

    def _prune(self) -> None:
        now = _clock()
        for ticket in [ticket for ticket, entry in self._entries.items() if entry["expires"] <= now]:
            del self._entries[ticket]


def _upload_max_bytes() -> int:
    return max(1, _env_int("TRONCLASS_UPLOAD_MAX_MB", _DEFAULT_UPLOAD_MAX_MB)) * 1024 * 1024


def _upload_route_handler(tickets: _UploadTickets, upload_bytes: Callable[..., dict[str, Any]], max_bytes: int):
    """Starlette handler for PUT/POST {_UPLOAD_ROUTE_PREFIX}/{ticket}.

    The request body is the raw file (curl -T / --data-binary). The ticket is a 256-bit
    random secret bound to the file name and parent chosen when it was created, so the
    uploader only supplies bytes. Kept module-level so it can be tested without the MCP SDK.
    """
    from starlette.concurrency import run_in_threadpool
    from starlette.requests import ClientDisconnect, Request
    from starlette.responses import JSONResponse, Response

    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}

    def reply(status: int, body: dict[str, Any]) -> Response:
        return JSONResponse(body, status_code=status, headers=headers)

    async def serve_upload(request: Request) -> Response:
        ticket = request.path_params["ticket"]
        state, target = tickets.claim(ticket)
        if state == "missing":
            return reply(404, {"ok": False, "error": "Upload link not found or expired."})
        if state == "uploading":
            return reply(409, {"ok": False, "error": "An upload to this link is already in progress."})
        if state == "done":
            return reply(410, {"ok": False, "error": "This upload link was already used. Call get_upload_link_status for its result."})
        assert target is not None

        def refuse(status: int, error: str) -> Response:
            tickets.release(ticket, error)
            return reply(status, {"ok": False, "error": error})

        content_type = request.headers.get("content-type", "").lower()
        if content_type.startswith("multipart/"):
            return refuse(415, "Send the raw file as the request body (curl -T FILE URL), not a multipart form (-F).")
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > max_bytes:
                    return refuse(413, f"File is larger than the {max_bytes} byte limit (TRONCLASS_UPLOAD_MAX_MB).")
            except ValueError:
                return refuse(400, "Invalid Content-Length.")
        body = bytearray()
        try:
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > max_bytes:
                    return refuse(413, f"File is larger than the {max_bytes} byte limit (TRONCLASS_UPLOAD_MAX_MB).")
        except ClientDisconnect:
            tickets.release(ticket, "Client disconnected before the upload finished.")
            return Response(status_code=400, headers=headers)
        if not body:
            return refuse(400, "Empty body. Send the file as the request body, e.g. curl -T FILE URL.")
        try:
            result = await run_in_threadpool(
                upload_bytes,
                bytes(body),
                target["name"],
                parent_type=target.get("parent_type"),
                parent_id=target.get("parent_id", 0),
                source=target.get("source", ""),
            )
        except Exception as exc:  # TronClass/network failure: let the client retry the same link
            logger.warning("upload link: TronClass upload failed: %s", exc)
            return refuse(502, f"TronClass upload failed: {type(exc).__name__}: {exc}")
        if not result.get("ok"):
            tickets.release(ticket, f"TronClass upload failed at stage {result.get('stage')}.")
            return reply(502, {**result, "note": "Nothing was stored; the same link can be retried until it expires."})
        tickets.finish(ticket, result)
        upload = result.get("upload") or {}
        return reply(200, {"ok": True, "upload_id": upload.get("id"), "name": upload.get("name"), "size": len(body), "result": result})

    return serve_upload


def _is_textual(content_type: str) -> bool:
    lowered = content_type.lower()
    return any(marker in lowered for marker in _TEXTUAL_CONTENT_TYPES)


def _download_host_allowed(url: str, base_url: str) -> bool:
    """Decide whether download_file may fetch a model-supplied URL.

    Allowed: the TronClass host itself and, by default, sibling hosts under the same
    institution domain (elearn2.fju.edu.tw -> *.fju.edu.tw, which covers mediaelearn2).
    TRONCLASS_DOWNLOAD_HOSTS (comma-separated host names, "*.domain" for subdomains)
    replaces the default list.
    """
    parts = urlsplit(url)
    base = urlsplit(base_url)
    if parts.scheme not in ("https", base.scheme) or not parts.hostname:
        return False
    host = parts.hostname.lower()
    configured = os.getenv("TRONCLASS_DOWNLOAD_HOSTS")
    if configured:
        patterns = [item.strip().lower() for item in configured.split(",") if item.strip()]
    else:
        base_host = (base.hostname or "").lower()
        patterns = [base_host]
        labels = base_host.split(".")
        # Only widen to "*.parent" when the parent is itself an institution domain
        # (fju.edu.tw), never a bare public suffix such as edu.tw or com.
        if len(labels) >= 4:
            patterns.append("*." + ".".join(labels[1:]))
    for pattern in patterns:
        if pattern.startswith("*."):
            if host.endswith(pattern[1:]):
                return True
        elif host == pattern:
            return True
    return False


class TronClassClient:
    """Thin stateful client for TronClass CAS + API session management."""

    def __init__(
        self,
        config: Optional[TronClassConfig] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.config = config or TronClassConfig.from_env()
        self.session = session or requests.Session()
        self._lock = threading.Lock()
        self._session_id: Optional[str] = None
        self._user_id: Optional[int] = None

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    @property
    def user_id(self) -> Optional[int]:
        return self._user_id

    def auth_status(self) -> dict[str, Any]:
        self._ensure_logged_in()
        return {
            "base_url": self.config.base_url,
            "user_id": self._user_id,
            "has_session_id": bool(self._session_id),
            "cookie_names": sorted(self.session.cookies.keys()),
            "verify_tls": self.config.verify_tls,
        }

    def upload_file(
        self,
        file_path: str,
        *,
        name: Optional[str] = None,
        parent_type: Optional[str] = None,
        parent_id: int = 0,
        source: str = "",
    ) -> dict[str, Any]:
        """Upload a local file to TronClass resource storage and mark it uploaded."""
        path = Path(file_path).expanduser().resolve()
        if not path.is_file():
            raise TronClassError(f"Upload file not found: {path}")
        return self.upload_bytes(
            path.read_bytes(),
            name or path.name,
            parent_type=parent_type,
            parent_id=parent_id,
            source=source,
        )

    def upload_bytes(
        self,
        content: bytes,
        name: str,
        *,
        parent_type: Optional[str] = None,
        parent_id: int = 0,
        source: str = "",
    ) -> dict[str, Any]:
        """Upload in-memory file content to TronClass resource storage and mark it uploaded."""
        upload_name = name
        create_body = {
            "name": upload_name,
            "size": len(content),
            "parent_type": parent_type,
            "parent_id": parent_id,
            "is_scorm": False,
            "is_wmpkg": False,
            "source": source,
            "is_marked_attachment": False,
            "embed_material_type": "",
        }
        created = self.request("POST", "/api/uploads", json_body=create_body)
        if not created.get("ok"):
            return {"ok": False, "stage": "create_upload", "result": created}
        upload = created.get("data") or {}
        upload_url = upload.get("upload_url") or upload.get("url")
        upload_id = upload.get("id")
        if not upload_url or not upload_id:
            return {"ok": False, "stage": "create_upload", "result": created, "error": "Missing upload_url or id"}
        response = requests.put(
            upload_url,
            files={"file": (upload_name, content, "application/octet-stream")},
            timeout=self.config.request_timeout,
            verify=self.config.verify_tls,
        )
        if not response.ok:
            return {
                "ok": False,
                "stage": "upload_binary",
                "status": response.status_code,
                "text": response.text[:1000],
                "upload": {"id": upload_id, "name": upload.get("name")},
            }
        uploaded = self.request("PUT", f"/api/uploads/{upload_id}/uploaded")
        return {
            "ok": bool(uploaded.get("ok")),
            "stage": "complete",
            # The signed upload_url is a credential for the storage bucket; keep it out of results.
            "upload": {key: value for key, value in upload.items() if key not in ("upload_url", "url")},
            "binary_status": response.status_code,
            "mark_uploaded": uploaded,
        }

    def submit_homework_uploads(
        self,
        activity_id: int,
        upload_ids: list[int],
        *,
        comment: str = "",
        draft: bool = False,
        user_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Submit already-uploaded resource IDs to a homework activity.

        Sends what the TronClass web app sends: POST /api/course/activities/{id}/submissions
        with upload IDs as plain integers. The older per-student endpoint
        (/students/{user_id}/submission with [{"id": ...}]) answers 500 on FJU, so it is only
        tried if the first call fails.
        """
        status = self.auth_status()
        submitter_id = user_id or status.get("user_id")
        if not submitter_id:
            raise TronClassError("Cannot submit homework because authenticated user_id is unknown.")
        submission_path = f"/api/course/activities/{activity_id}/students/{submitter_id}/submission"
        current = self.request("GET", submission_path)
        ids = [int(upload_id) for upload_id in upload_ids]
        body = {
            "comment": comment,
            "uploads": ids,
            "slides": [],
            "is_draft": draft,
            "mode": "normal",
            "other_resources": [],
            "uploads_in_rich_text": [],
        }
        result = self.request("POST", f"/api/course/activities/{activity_id}/submissions", json_body=body)
        if not result.get("ok"):
            legacy_body = {"comment": comment, "uploads": [{"id": upload_id} for upload_id in ids], "is_draft": draft}
            legacy = self.request("POST", submission_path, json_body=legacy_body)
            result = {"ok": bool(legacy.get("ok")), "first_attempt": result, "legacy_attempt": legacy}
        verify = self.request("GET", submission_path)
        return {"ok": bool(result.get("ok")), "submission": verify.get("data"), "result": result, "previous": current.get("data")}

    def list_peer_review_todos(self) -> dict[str, Any]:
        """Return todo items that look like peer-review work for the authenticated student."""
        result = self.request("GET", "/api/todos")
        todos = (result.get("data") or {}).get("todo_list") or []
        peer_review_todos = []
        for todo in todos:
            if todo.get("not_scored_num") or "互評" in str(todo.get("title") or ""):
                peer_review_todos.append(todo)
        return {
            "ok": result.get("ok"),
            "status": result.get("status"),
            "count": len(peer_review_todos),
            "items": peer_review_todos,
        }

    def get_peer_submission(self, activity_id: int, submitter_id: int) -> dict[str, Any]:
        """Fetch a submitter's homework submission for peer-review inspection."""
        return self.request("GET", f"/api/course/activities/{activity_id}/students/{submitter_id}/submission")

    def submit_peer_review_score(
        self,
        activity_id: int,
        submitter_id: int,
        score: float,
        comment: str,
        *,
        inter_score_id: Optional[int] = None,
        upload_ids: Optional[list[int]] = None,
        rubric_score: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """Submit/update a student peer-review score and plain-text comment.

        TronClass' web UI sends peer-review marks through the shared homework
        correction endpoint with student_id + reviewer_comment. The endpoint is
        also used by instructor marking, so callers must pass the intended
        submitter_id explicitly and verify the target submission afterward.
        """
        body: dict[str, Any] = {
            "student_id": submitter_id,
            "score": f"{float(score):.1f}",
            "reviewer_comment": comment,
            "uploads": upload_ids or [],
        }
        if rubric_score is not None:
            body["rubric_score"] = rubric_score
        if inter_score_id is not None:
            result = self.request("PUT", f"/api/inter-scores/{inter_score_id}", json_body=body)
        else:
            # Instructor-style fallback retained for older/manual workflows, but student
            # peer review normally requires the assigned inter_score_id endpoint above.
            result = self.request(
                "PUT",
                f"/api/course/activities/{activity_id}/submission/score",
                params={"fields": "id,score,instructor_comment,rubric_score,final_score", "need_submission_correct": "true"},
                json_body={**body, "rubric_score": rubric_score or []},
            )
        verify = self.get_peer_submission(activity_id, submitter_id)
        return {"ok": bool(result.get("ok")), "result": result, "submission": verify.get("data")}

    def download_upload(
        self,
        *,
        upload_id: Optional[int] = None,
        reference_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Download an uploaded file's bytes by upload ID or reference ID."""
        if (upload_id is None) == (reference_id is None):
            raise TronClassError("Pass exactly one of upload_id or reference_id.")
        if upload_id is not None:
            path = f"/api/uploads/{upload_id}/blob"
        else:
            path = f"/api/uploads/reference/{reference_id}/blob"
        return self._download_api_path(path)

    def download_url(self, url: str) -> dict[str, Any]:
        """Download a file from a TronClass link or a signed storage link (e.g. mediaelearn2).

        Only hosts allowed by _download_host_allowed are fetched. TronClass API links are
        fetched with the session; any other host is fetched without TronClass credentials.
        """
        if not _download_host_allowed(url, self.config.base_url):
            raise TronClassError(
                "download_file only fetches TronClass and institution storage links. "
                "Set TRONCLASS_DOWNLOAD_HOSTS to allow other hosts."
            )
        parts = urlsplit(url)
        base_host = (urlsplit(self.config.base_url).hostname or "").lower()
        if (parts.hostname or "").lower() == base_host:
            path = parts.path + (f"?{parts.query}" if parts.query else "")
            if not parts.path.startswith("/api/") or ".." in path or "%2e" in path.lower():
                raise TronClassError("Links on the TronClass host must point at an /api/... file URL.")
            return self._download_api_path(path)
        # Follow redirects by hand so every hop is re-checked against the allowed hosts;
        # an open redirect on an allowed host must not lead to arbitrary or internal addresses.
        current = url
        for _ in range(5):
            response = requests.get(
                current,
                timeout=self.config.request_timeout,
                verify=self.config.verify_tls,
                allow_redirects=False,
            )
            if response.status_code not in (301, 302, 303, 307, 308):
                return self._download_result(response, fallback_name=Path(unquote(urlsplit(current).path)).name or None)
            current = urljoin(current, response.headers.get("Location", ""))
            if not _download_host_allowed(current, self.config.base_url):
                raise TronClassError(f"Refusing to follow a redirect to a host that is not allowed: {urlsplit(current).hostname}")
        raise TronClassError("Too many redirects while downloading the link.")

    def _download_api_path(self, path: str) -> dict[str, Any]:
        self._ensure_logged_in()
        response = self._request_once("GET", path, allow_redirects=False)
        if response.status_code == 401:
            self._ensure_logged_in(force=True)
            response = self._request_once("GET", path, allow_redirects=False)
        fallback_name = None
        if response.status_code in (301, 302, 303, 307, 308):
            # Blobs usually redirect to signed storage URLs; fetch those without the
            # TronClass session headers so the session ID is not sent to another host.
            location = urljoin(self.config.base_url + "/", response.headers.get("Location", ""))
            fallback_name = Path(unquote(urlsplit(location).path)).name or None
            response = requests.get(
                location,
                timeout=self.config.request_timeout,
                verify=self.config.verify_tls,
            )
        return self._download_result(response, fallback_name=fallback_name)

    @staticmethod
    def _download_result(response: requests.Response, *, fallback_name: Optional[str] = None) -> dict[str, Any]:
        if not response.ok:
            return {
                "ok": False,
                "status": response.status_code,
                "text": _html_to_text(response.text or "")[:1000],
            }
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > _MAX_DOWNLOAD_BYTES:
            raise TronClassError(f"File is {declared} bytes; the download limit is {_MAX_DOWNLOAD_BYTES} bytes.")
        content = response.content
        if len(content) > _MAX_DOWNLOAD_BYTES:
            raise TronClassError(
                f"File is {len(content)} bytes; the download limit is {_MAX_DOWNLOAD_BYTES} bytes."
            )
        result = {
            "ok": True,
            "name": _filename_from_disposition(response.headers.get("Content-Disposition", "")) or fallback_name,
            "content_type": response.headers.get("Content-Type", "application/octet-stream"),
            "content": content,
        }
        return result

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Any = None,
        form_body: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        retry_on_auth: bool = True,
    ) -> dict[str, Any]:
        if not path.startswith("/"):
            raise TronClassError("API path must start with '/'.")
        if not path.startswith("/api/") and path != "/api/cas-login":
            raise TronClassError("For safety, raw requests are limited to /api/* paths.")

        self._ensure_logged_in()
        response = self._request_once(
            method,
            path,
            params=params,
            json_body=json_body,
            form_body=form_body,
            headers=headers,
            allow_redirects=False,
        )
        if response.status_code == 401 and retry_on_auth:
            logger.info("Session expired; refreshing TronClass login")
            self._ensure_logged_in(force=True)
            response = self._request_once(
                method,
                path,
                params=params,
                json_body=json_body,
                form_body=form_body,
                headers=headers,
                allow_redirects=False,
            )
        # Follow redirects by hand: requests would resend the x-session-id header to any host
        # a redirect names. Same-host GET redirects are followed; anything else is reported.
        base = urlsplit(self.config.base_url)
        for _ in range(5):
            if response.status_code not in (301, 302, 303, 307, 308):
                break
            location = urljoin(self.config.base_url + "/" + path.lstrip("/"), response.headers.get("Location", ""))
            target = urlsplit(location)
            same_host = (target.scheme, (target.hostname or "").lower(), target.port) == (
                base.scheme, (base.hostname or "").lower(), base.port
            )
            if not same_host or not target.path.startswith("/api/") or method.upper() not in ("GET", "HEAD"):
                return {
                    "status": response.status_code,
                    "ok": False,
                    "redirect": location if not same_host else target.path + (f"?{target.query}" if target.query else ""),
                    "note": "Redirect not followed. For a file link, pass it to download_file(url=...).",
                }
            path = target.path + (f"?{target.query}" if target.query else "")
            response = self._request_once("GET", path, headers=headers, allow_redirects=False)
        return self._normalize_response(response)

    def _request_once(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Any = None,
        form_body: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        allow_redirects: bool = True,
    ) -> requests.Response:
        merged_headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": "capacitor://localhost",
            "User-Agent": self.config.api_user_agent,
            "Accept-Language": "zh-Hant",
            "X-Requested-With": "XMLHttpRequest",
        }
        if self._session_id:
            merged_headers["x-session-id"] = self._session_id
        if headers:
            merged_headers.update(headers)

        response = self.session.request(
            method.upper(),
            urljoin(self.config.base_url + "/", path.lstrip("/")),
            params=params,
            json=json_body,
            data=form_body,
            headers=merged_headers,
            timeout=self.config.request_timeout,
            verify=self.config.verify_tls,
            allow_redirects=allow_redirects,
        )
        rotated = response.headers.get("x-session-id") or response.headers.get("X-SESSION-ID")
        if rotated:
            self._session_id = rotated
        return response

    def _ensure_logged_in(self, force: bool = False) -> None:
        with self._lock:
            if self._session_id and not force:
                return
            self._login_locked()

    def _login_locked(self) -> None:
        self.config.validate_credentials()
        base = self.config.base_url
        login_headers = {
            "Accept": "*/*",
            "User-Agent": self.config.login_user_agent,
            "Accept-Language": "zh-Hant-TW;q=1, en-TW;q=0.9, zh-Hans-TW;q=0.8",
            "Content-Type": "application/x-www-form-urlencoded",
        }

        tgt_response = self.session.post(
            f"{base}/cas/v1/tickets",
            headers=login_headers,
            data={"username": self.config.username, "password": self.config.password},
            allow_redirects=False,
            timeout=self.config.request_timeout,
            verify=self.config.verify_tls,
        )
        if tgt_response.status_code != 201:
            raise TronClassAuthError(
                f"Failed to obtain TGT: HTTP {tgt_response.status_code} {tgt_response.text[:200]}"
            )

        location = tgt_response.headers.get("Location") or tgt_response.headers.get("location")
        if not location:
            raise TronClassAuthError("CAS login succeeded but no TGT location was returned.")
        tgt_url = location.replace("http://", "https://", 1)

        st_response = self.session.post(
            tgt_url,
            headers=login_headers,
            data={"service": f"{base}/api/cas-login"},
            timeout=self.config.request_timeout,
            verify=self.config.verify_tls,
        )
        if st_response.status_code != 200:
            raise TronClassAuthError(
                f"Failed to obtain service ticket: HTTP {st_response.status_code} {st_response.text[:200]}"
            )
        service_ticket = st_response.text.strip()
        if not service_ticket.startswith("ST-"):
            raise TronClassAuthError("CAS returned an unexpected service ticket payload.")

        session_response = self.session.get(
            f"{base}/api/cas-login",
            params={"ticket": service_ticket},
            headers={
                "Origin": "capacitor://localhost",
                "Accept": "application/json, text/plain, */*",
                "User-Agent": self.config.api_user_agent,
                "Accept-Language": "zh-TW,zh-Hant;q=0.9",
            },
            timeout=self.config.request_timeout,
            verify=self.config.verify_tls,
        )
        if session_response.status_code != 200:
            raise TronClassAuthError(
                f"Failed to exchange service ticket for app session: HTTP {session_response.status_code} {session_response.text[:200]}"
            )

        self._session_id = (
            session_response.headers.get("X-SESSION-ID")
            or session_response.headers.get("x-session-id")
        )
        if not self._session_id:
            raise TronClassAuthError("Login succeeded but no X-SESSION-ID was returned.")

        try:
            payload = session_response.json()
        except ValueError as exc:
            raise TronClassAuthError("Login succeeded but session payload was not JSON.") from exc
        self._user_id = payload.get("user_id")

    @staticmethod
    def _normalize_response(response: requests.Response) -> dict[str, Any]:
        # Response headers are deliberately not returned: Set-Cookie and X-SESSION-ID carry the
        # live session token, and nothing else in them is useful to a model.
        content_type = response.headers.get("Content-Type", "")
        result: dict[str, Any] = {
            "status": response.status_code,
            "ok": response.ok,
            "content_type": content_type,
        }
        if "json" in content_type.lower():
            try:
                result["data"] = response.json()
                return result
            except ValueError:
                pass
        if not content_type or "text/" in content_type.lower():
            # Some endpoints send JSON labelled text/html or with no type at all.
            stripped = (response.text or "").lstrip()
            if stripped[:1] in ("{", "["):
                try:
                    result["data"] = json.loads(stripped)
                    return result
                except ValueError:
                    pass
        if _is_textual(content_type) or not content_type:
            text = response.text
            if not response.ok:
                # Error pages are HTML boilerplate; keep the readable part only.
                text = _html_to_text(text)[:_ERROR_TEXT_CHARS]
            result["text"] = text
        else:
            content = getattr(response, "content", b"") or b""
            result["size"] = len(content)
            result["note"] = (
                "Binary response not shown. Use download_file (upload_id, reference_id or url) to read files."
            )
        return result


# ---------------------------------------------------------------------------
# Catalog helpers
# ---------------------------------------------------------------------------


def _flatten_catalog() -> list[dict[str, Any]]:
    flattened: list[dict[str, Any]] = []
    for group, items in TRONCLASS_API_GROUPS.items():
        for item in items:
            flattened.append(
                {
                    "group": group,
                    "url": item.get("url"),
                    "methods": sorted(item.get("methods") or []),
                }
            )
    return flattened


def _catalog_search(
    *,
    search: Optional[str] = None,
    group: Optional[str] = None,
    method: Optional[str] = None,
    limit: int = 100,
) -> dict[str, Any]:
    items = _flatten_catalog()
    if group:
        items = [item for item in items if item["group"].lower() == group.lower()]
    if method:
        needle = method.upper()
        items = [item for item in items if needle in item["methods"]]
    if search:
        needle = search.lower()
        items = [
            item
            for item in items
            if needle in item["group"].lower() or needle in (item["url"] or "").lower()
        ]
    items.sort(key=lambda item: (item["group"], item["url"] or ""))
    return {
        "count": len(items[:limit]),
        "total_matches": len(items),
        "api_count": TRONCLASS_API_COUNT,
        "method_count": TRONCLASS_METHOD_COUNT,
        "items": items[:limit],
    }


def _catalog_group_summary() -> list[dict[str, Any]]:
    summary = []
    for group, items in TRONCLASS_API_GROUPS.items():
        methods = sorted({method for item in items for method in (item.get("methods") or [])})
        summary.append(
            {
                "group": group,
                "endpoint_count": len(items),
                "methods": methods,
                "sample_urls": [item.get("url") for item in items[:3]],
            }
        )
    summary.sort(key=lambda item: item["group"])
    return summary


# ---------------------------------------------------------------------------
# Response shaping helpers
# ---------------------------------------------------------------------------


def _compact_result(result: dict[str, Any], collection_key: Optional[str] = None) -> dict[str, Any]:
    compact = {
        "status": result.get("status"),
        "ok": result.get("ok"),
        "collection_key": collection_key,
    }
    data = result.get("data")
    if not isinstance(data, dict):
        if collection_key:
            compact["count"] = 0
        compact["result"] = result
        return compact

    if collection_key and isinstance(data.get(collection_key), list):
        compact["count"] = len(data[collection_key])
        compact["items"] = data[collection_key]
    elif collection_key and collection_key in data:
        compact["item"] = data[collection_key]
    else:
        for key, value in data.items():
            if isinstance(value, list):
                compact["collection_key"] = key
                compact["count"] = len(value)
                compact["items"] = value
                break
            if isinstance(value, dict):
                compact["collection_key"] = key
                compact["item"] = value
                break
        if "count" not in compact and "item" not in compact:
            compact["data"] = data
    return compact


def _html_to_text(value: Any, max_chars: Optional[int] = None) -> str:
    """Turn a TronClass rich-text field into readable plain text."""
    if not value:
        return ""
    text = str(value)
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)<li\b[^>]*>", "\n- ", text)
    text = re.sub(r"(?i)</(p|div|h[1-6]|tr|ol|ul|blockquote|pre)>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if max_chars is not None and len(text) > max_chars:
        text = text[:max_chars].rstrip() + f"… [{len(text) - max_chars} more chars]"
    return text


def _page(items: list[Any], offset: int, limit: int) -> dict[str, Any]:
    offset = max(0, int(offset))
    limit = max(1, int(limit))
    window = items[offset : offset + limit]
    has_more = offset + len(window) < len(items)
    return {
        "total": len(items),
        "offset": offset,
        "count": len(window),
        "has_more": has_more,
        "next_offset": offset + len(window) if has_more else None,
        "items": window,
    }


def _parse_time(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _local_time(value: Any) -> Optional[str]:
    parsed = _parse_time(value)
    return parsed.astimezone(_LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if parsed else None


def _parse_date(value: Any) -> Optional[date]:
    if not value or not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _name(value: Any) -> Optional[str]:
    return value.get("name") if isinstance(value, dict) else None


def _file_refs(uploads: Any) -> list[dict[str, Any]]:
    """Minimal file descriptors with the exact arguments download_file expects."""
    files = []
    for upload in uploads or []:
        if not isinstance(upload, dict):
            continue
        entry: dict[str, Any] = {"name": upload.get("name"), "type": upload.get("type"), "size": upload.get("size")}
        if upload.get("reference_id"):
            entry["download_file_args"] = {"reference_id": upload["reference_id"]}
        elif upload.get("id"):
            entry["download_file_args"] = {"upload_id": upload["id"]}
        files.append(entry)
    return files


def _filename_from_disposition(disposition: str) -> Optional[str]:
    match = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", disposition, re.IGNORECASE)
    if match:
        return unquote(match.group(1).strip().strip('"'))
    match = re.search(r'filename="?([^";]+)"?', disposition, re.IGNORECASE)
    return unquote(match.group(1)) if match else None


def _collect_uploads(data: Any, found: Optional[dict[Any, dict[str, Any]]] = None) -> list[dict[str, Any]]:
    """Walk a TronClass JSON payload and return every attached upload, de-duplicated."""
    if found is None:
        found = {}
    if isinstance(data, dict):
        for key, value in data.items():
            if key in ("uploads", "attachments") and isinstance(value, list):
                for item in value:
                    if isinstance(item, dict) and ("id" in item or "reference_id" in item):
                        entry = {
                            "upload_id": item.get("id"),
                            "reference_id": item.get("reference_id"),
                            "name": item.get("name"),
                            "size": item.get("size"),
                            "type": item.get("type"),
                            "activity_id": data.get("id") if "title" in data else None,
                            "activity_title": data.get("title"),
                        }
                        # Either id downloads the file; reference_id is preferred when present.
                        if item.get("reference_id"):
                            entry["download_file_args"] = {"reference_id": item["reference_id"]}
                        elif item.get("id"):
                            entry["download_file_args"] = {"upload_id": item["id"]}
                        found.setdefault((item.get("id"), item.get("reference_id")), entry)
            else:
                _collect_uploads(value, found)
    elif isinstance(data, list):
        for item in data:
            _collect_uploads(item, found)
    return list(found.values())


def _slim_course(course: dict[str, Any]) -> dict[str, Any]:
    semester = course.get("semester") or {}
    return {
        "id": course.get("id"),
        "name": course.get("display_name") or course.get("name"),
        "course_code": course.get("course_code"),
        "semester_id": semester.get("id") if isinstance(semester, dict) else None,
        "academic_year": _name(course.get("academic_year")),
        "instructors": [_name(item) for item in course.get("instructors") or [] if _name(item)],
        "department": _name(course.get("department")),
        "start_date": course.get("start_date"),
        "end_date": course.get("end_date"),
    }


def _select_current_courses(courses: list[dict[str, Any]], today: Optional[date] = None) -> list[dict[str, Any]]:
    """Courses running today; if none (e.g. between terms), the most recently started term.

    The semesters API marks the wrong term as is_active on FJU, so dates decide instead.
    """
    today = today or datetime.now(_LOCAL_TZ).date()
    current = []
    for course in courses:
        start, end = _parse_date(course.get("start_date")), _parse_date(course.get("end_date"))
        if start and end and start <= today <= end:
            current.append(course)
    if current:
        return current
    starts = [_parse_date(course.get("start_date")) for course in courses]
    latest = max((start for start in starts if start), default=None)
    if latest is None:
        return list(courses)
    return [course for course, start in zip(courses, starts) if start == latest]


_DUE_TYPES = {"homework", "questionnaire", "forum", "exam", "survey", "vote"}


def _slim_activity(activity: dict[str, Any], *, include_details: bool = False, max_description_chars: int = 1500) -> dict[str, Any]:
    data = activity.get("data") if isinstance(activity.get("data"), dict) else {}
    slim: dict[str, Any] = {
        "id": activity.get("id"),
        "type": activity.get("type"),
        "title": activity.get("title"),
        "start_time": activity.get("start_time"),
        "end_time": activity.get("end_time"),
        "end_time_local": _local_time(activity.get("end_time")),
        "is_closed": activity.get("is_closed"),
        "published": activity.get("published"),
        "module_id": activity.get("module_id"),
    }
    files = _file_refs(activity.get("uploads"))
    if files:
        slim["file_count"] = len(files)
    if activity.get("type") == "exam":
        slim["submitted"] = bool(activity.get("exam_submissions"))
    if activity.get("topic_category_id"):
        slim["forum_category_id"] = activity["topic_category_id"]
    if include_details:
        slim["description"] = _html_to_text(data.get("description") or activity.get("description"), max_description_chars)
        if data.get("link"):
            slim["link"] = data["link"]
        if files:
            slim["files"] = files
        if activity.get("completion_criterion"):
            slim["completion_criterion"] = activity["completion_criterion"]
        if activity.get("score_percentage") not in (None, "0", "0.00"):
            slim["score_percentage"] = activity.get("score_percentage")
    return {key: value for key, value in slim.items() if value is not None}


def _slim_read(read: dict[str, Any]) -> dict[str, Any]:
    kind = "exam" if read.get("activity_type") == "exam_activity" else "activity"
    return {
        "id": read.get("activity_id"),
        "kind": kind,
        "completeness": read.get("completeness"),
        "last_visited_at": read.get("last_visited_at"),
    }


def _read_key(item_type: Optional[str], item_id: Any) -> tuple[str, Any]:
    return ("exam" if item_type == "exam" else "activity", item_id)


def _slim_bulletin(bulletin: dict[str, Any], max_content_chars: int) -> dict[str, Any]:
    slim = {
        "id": bulletin.get("id"),
        "title": bulletin.get("title"),
        "created_at": bulletin.get("created_at"),
        "created_at_local": _local_time(bulletin.get("created_at")),
        "updated_at": bulletin.get("updated_at"),
        "author": _name(bulletin.get("created_by")),
        "content": _html_to_text(bulletin.get("content"), max_content_chars),
    }
    files = _file_refs(bulletin.get("uploads"))
    if files:
        slim["files"] = files
    return {key: value for key, value in slim.items() if value is not None}


def _role_map(enrollments: Any) -> dict[Any, str]:
    roles: dict[Any, str] = {}
    for enrollment in enrollments or []:
        if isinstance(enrollment, dict) and enrollment.get("user_id") is not None:
            names = enrollment.get("roles") or []
            roles[enrollment["user_id"]] = "instructor" if "instructor" in names else (names[0] if names else "")
    return roles


def _slim_post(post: dict[str, Any], roles: dict[Any, str], max_content_chars: int) -> dict[str, Any]:
    author = post.get("created_by") or {}
    slim: dict[str, Any] = {
        "id": post.get("id"),
        "author": author.get("name"),
        "author_id": author.get("id"),
        "created_at": post.get("created_at"),
        "content": _html_to_text(post.get("content"), max_content_chars),
        "like_count": post.get("like_count"),
    }
    role = roles.get(author.get("id"))
    if not role and post.get("enrollments"):
        first = (post.get("enrollments") or [{}])[0]
        role = "instructor" if "instructor" in (first.get("roles") or []) else None
    if role:
        slim["author_role"] = role
    if post.get("title"):
        slim["title"] = post["title"]
    for key in ("reply_count", "unread_reply_count"):
        if post.get(key) is not None:
            slim[key] = post[key]
    files = _file_refs(post.get("uploads"))
    if files:
        slim["files"] = files
    comments = post.get("comments") or []
    if comments:
        slim["comments"] = [_slim_post(comment, roles, max_content_chars) for comment in comments if isinstance(comment, dict)]
    return {key: value for key, value in slim.items() if value is not None}


# ---------------------------------------------------------------------------
# URL resolution
# ---------------------------------------------------------------------------

_URL_ID_PATTERNS = {
    "course_id": [r"/course/(\d+)", r"/courses/(\d+)"],
    "topic_id": [r"topics?/(\d+)"],
    "forum_category_id": [r"(?:topic-)?categor(?:y|ies)/(\d+)"],
    "exam_id": [r"exams?/(\d+)"],
    "upload_id": [r"uploads/(\d+)"],
    "reference_id": [r"reference/(\d+)"],
    "activity_id": [
        r"learning-activity(?:/[a-z-]+)?(?:#|/)+(?:[a-z-]+/)*(\d+)",
        r"activit(?:y|ies)/(\d+)",
        r"homework/(\d+)",
    ],
}


def _parse_tronclass_url(url: str) -> dict[str, Any]:
    """Pull course/activity/topic/exam/file IDs out of a pasted TronClass link (path, fragment and query)."""
    parts = urlsplit(url.strip())
    haystack = f"{parts.path}#{parts.fragment}".lower()
    found: dict[str, Any] = {}
    for key, patterns in _URL_ID_PATTERNS.items():
        for pattern in patterns:
            match = re.search(pattern, haystack)
            if match:
                found[key] = int(match.group(1))
                break
    for source in (parts.query, parts.fragment.split("?", 1)[1] if "?" in parts.fragment else ""):
        for key, values in parse_qs(source).items():
            normalized = {"activity_id": "activity_id", "course_id": "course_id", "topic_id": "topic_id", "exam_id": "exam_id"}.get(key)
            if normalized and values and values[0].isdigit():
                found.setdefault(normalized, int(values[0]))
    if "activity_id" not in found:
        # Fallback: a trailing number in the fragment of a course link is usually the activity.
        match = re.search(r"#.*?/(\d{5,})/?$", f"#{parts.fragment}")
        if match and int(match.group(1)) not in found.values():
            found["activity_id"] = int(match.group(1))
    return {"host": parts.hostname, **found}


# ---------------------------------------------------------------------------
# File content helpers
# ---------------------------------------------------------------------------


def _xml_text(xml: bytes, paragraph_tag: str) -> str:
    """Pull visible text from an Office Open XML part, one line per paragraph."""
    text = re.sub(rf"</{paragraph_tag}>", "\n", xml.decode("utf-8", "replace"))
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def _parse_page_spec(spec: Optional[str], total: int, limit: Optional[int] = None) -> list[int]:
    """Parse "1-3,5" into 1-based page numbers within range."""
    if not spec:
        pages = list(range(1, total + 1))
    else:
        pages = []
        for part in spec.replace(" ", "").split(","):
            if not part:
                continue
            if "-" in part:
                start_text, end_text = part.split("-", 1)
                start = int(start_text) if start_text else 1
                end = int(end_text) if end_text else total
                pages.extend(range(start, end + 1))
            else:
                pages.append(int(part))
        pages = sorted({page for page in pages if 1 <= page <= total})
    return pages[:limit] if limit else pages


def _pptx_slide_names(names: list[str]) -> list[str]:
    return sorted(
        (n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
        key=lambda n: int(re.search(r"\d+", n.rsplit("/", 1)[1]).group()),
    )


def _extract_text(name: str, content_type: str, content: bytes, pages: Optional[str] = None) -> Optional[str]:
    """Best-effort text extraction for common course material formats."""
    suffix = Path(name).suffix.lower()
    if suffix in _TEXT_EXTENSIONS or content_type.startswith("text/"):
        return content.decode("utf-8", "replace")
    if suffix == ".pdf" or content_type == "application/pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(content))
        selected = _parse_page_spec(pages, len(reader.pages))
        return "\n\n".join(f"--- page {index} ---\n{reader.pages[index - 1].extract_text() or ''}" for index in selected)
    if suffix in (".docx", ".pptx", ".xlsx"):
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
            if suffix == ".docx":
                return _xml_text(archive.read("word/document.xml"), "w:p")
            if suffix == ".pptx":
                slides = _pptx_slide_names(names)
                selected = _parse_page_spec(pages, len(slides))
                return "\n\n".join(
                    f"--- slide {index} ---\n{_xml_text(archive.read(slides[index - 1]), 'a:p')}"
                    for index in selected
                )
            if "xl/sharedStrings.xml" in names:
                return _xml_text(archive.read("xl/sharedStrings.xml"), "si")
    return None


def _cell_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _extract_xlsx_rows(content: bytes, *, sheet: Optional[str] = None, max_rows: int = 200) -> dict[str, Any]:
    """Return each worksheet as rows of cell values (computed values, not formulas)."""
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    try:
        sheets = []
        names = workbook.sheetnames
        if sheet is not None and sheet not in names:
            raise TronClassError(f"Sheet {sheet!r} not found. Sheets: {names}")
        for sheet_name in [sheet] if sheet else names:
            worksheet = workbook[sheet_name]
            rows: list[list[Any]] = []
            seen = 0
            last_filled = 0  # sheets often carry formatted-but-empty rows at the end
            for row in worksheet.iter_rows(values_only=True):
                values = [_cell_value(value) for value in row]
                while values and values[-1] in (None, ""):
                    values.pop()
                seen += 1
                if values:
                    last_filled = seen
                if len(rows) < max_rows:
                    rows.append(values)
            rows = rows[:last_filled]
            sheets.append(
                {
                    "name": sheet_name,
                    "total_rows": last_filled,
                    "returned_rows": len(rows),
                    "truncated": last_filled > len(rows),
                    "rows": rows,
                }
            )
        return {"sheet_names": names, "sheets": sheets}
    finally:
        workbook.close()


def _pdf_page_count(content: bytes) -> int:
    from pypdf import PdfReader

    return len(PdfReader(io.BytesIO(content)).pages)


def _render_pdf_pages(content: bytes, pages: list[int], *, max_dimension: int = 1600) -> list[tuple[int, bytes]]:
    """Rasterize PDF pages to JPEG so slides, diagrams and scans are visible."""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(content)
    rendered = []
    try:
        for number in pages:
            page = document[number - 1]
            try:
                width, height = page.get_size()
                scale = min(2.0, max_dimension / max(width, height, 1))
                image = page.render(scale=scale).to_pil().convert("RGB")
                buffer = io.BytesIO()
                image.save(buffer, "JPEG", quality=80, optimize=True)
                rendered.append((number, buffer.getvalue()))
            finally:
                page.close()
    finally:
        document.close()
    return rendered


def _pptx_slide_images(content: bytes, slides: Optional[str], limit: int) -> tuple[list[tuple[int, str, bytes, str]], list[str]]:
    """Return (slide, media name, bytes, mime) for pictures placed on the chosen slides."""
    images: list[tuple[int, str, bytes, str]] = []
    skipped: list[str] = []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = archive.namelist()
        slide_names = _pptx_slide_names(names)
        for number in _parse_page_spec(slides, len(slide_names)):
            slide = slide_names[number - 1]
            rels = f"ppt/slides/_rels/{slide.rsplit('/', 1)[1]}.rels"
            if rels not in names:
                continue
            for target in re.findall(r'Target="\.\./media/([^"]+)"', archive.read(rels).decode("utf-8", "replace")):
                mime = _IMAGE_TYPES.get(Path(target).suffix.lower())
                if not mime:
                    skipped.append(f"slide {number}: {target} (format cannot be displayed)")
                    continue
                if len(images) >= limit:
                    skipped.append(f"slide {number}: {target} (image limit reached)")
                    continue
                images.append((number, target, archive.read(f"ppt/media/{target}"), mime))
    return images, skipped


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def _max_output_chars() -> int:
    try:
        return int(os.getenv("TRONCLASS_MAX_OUTPUT_CHARS", _DEFAULT_MAX_OUTPUT_CHARS))
    except ValueError:
        return _DEFAULT_MAX_OUTPUT_CHARS


def _json(result: Any) -> str:
    """Serialize a tool result, refusing to let a client cut it off silently.

    Clients such as claude.ai truncate tool output around 100k characters without saying so.
    Oversized results are replaced by an explicit, valid-JSON notice with a preview.
    """
    text = json.dumps(result, ensure_ascii=False, indent=1)
    limit = _max_output_chars()
    if len(text) <= limit:
        return text
    compact = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if len(compact) <= limit:
        return compact
    preview_chars = max(1000, limit - 2000)
    return json.dumps(
        {
            "ok": result.get("ok") if isinstance(result, dict) else None,
            "output_truncated": True,
            "total_chars": len(compact),
            "returned_chars": preview_chars,
            "note": (
                "Result too large for one response. Narrow it: use offset/limit, a smaller page, "
                "a filter, or a slimmer tool. The preview below is cut mid-JSON."
            ),
            "preview": compact[:preview_chars],
        },
        ensure_ascii=False,
    )


def _item_path(base_path: str, item_id: int | str) -> str:
    return f"{base_path.rstrip('/')}/{item_id}"


def _tool_call(
    client: TronClassClient,
    method: str,
    path: str,
    *,
    params: Optional[dict[str, Any]] = None,
    body: Optional[dict[str, Any]] = None,
    compact_key: Optional[str] = None,
) -> str:
    result = client.request(method, path, params=params, json_body=body)
    if compact_key is None:
        return _json(result)
    return _json(_compact_result(result, compact_key))


def _get_with_retry(client: TronClassClient, path: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """GET that retries once on 404/5xx, which TronClass returns intermittently for valid course lists."""
    result = client.request("GET", path, params=params)
    if result.get("status") in (404, 500, 502, 503, 504):
        time.sleep(1.0)
        result = client.request("GET", path, params=params)
        result["retried"] = True
    return result


def _error(result: dict[str, Any], path: str, hint: str = "") -> dict[str, Any]:
    message = None
    if isinstance(result.get("data"), dict):
        message = result["data"].get("message")
    error = {
        "ok": False,
        "status": result.get("status"),
        "path": path,
        "message": message or (result.get("text") or "")[:500] or None,
    }
    if result.get("retried"):
        error["retried"] = True
    if hint:
        error["hint"] = hint
    return {key: value for key, value in error.items() if value is not None}


def _resolve_toolset(toolset: Optional[str]) -> str:
    value = (toolset or os.getenv("TRONCLASS_TOOLSET") or DEFAULT_TOOLSET).strip().lower()
    if value not in _TOOLSET_RANK:
        raise TronClassError(f"TRONCLASS_TOOLSET must be one of {', '.join(TOOLSETS)}; got {value!r}.")
    return value


_RAW_API_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
# Account and session endpoints raw_api never calls, whatever the toolset.
_RAW_API_BLOCKED = ("/api/cas-login*", "*password*", "*/logout*", "/api/session*")


def _raw_writes_open(toolset: str) -> bool:
    """student and all may write through raw_api unless TRONCLASS_RAW_API_READ_ONLY is set."""
    if toolset == "read":
        return False
    return not _env_bool("TRONCLASS_RAW_API_READ_ONLY", False)


def _raw_api_target(path: str, base_url: str) -> tuple[str, dict[str, Any]]:
    """Accept '/api/x', 'api/x' or a full URL on the TronClass host; return (path, query params)."""
    path = (path or "").strip()
    query: dict[str, Any] = {}
    if "://" in path or path.startswith("//"):
        parts = urlsplit(path if "://" in path else "https:" + path)
        base = urlsplit(base_url)
        if (parts.hostname or "").lower() != (base.hostname or "").lower():
            raise TronClassError(f"raw_api only calls the TronClass host ({base.hostname}).")
        path = parts.path
        query = {key: values[0] if len(values) == 1 else values for key, values in parse_qs(parts.query).items()}
    else:
        path = path.split("#", 1)[0]
        if "?" in path:
            path, raw_query = path.split("?", 1)
            query = {key: values[0] if len(values) == 1 else values for key, values in parse_qs(raw_query).items()}
        if not path.startswith("/"):
            path = "/" + path
    lowered = path.lower()
    if ".." in path or "%2e" in lowered or "%2f" in lowered or "%5c" in lowered or "\\" in path or "//" in path:
        raise TronClassError("raw_api paths may not contain '..', '//', backslashes or encoded slashes.")
    if not path.startswith("/api/"):
        raise TronClassError("raw_api paths must start with /api/.")
    if any(fnmatch.fnmatchcase(lowered, pattern) for pattern in _RAW_API_BLOCKED):
        raise TronClassError("raw_api does not call login, logout, session or password endpoints.")
    return path, query


def _raw_api_params(params: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """TronClass expects lowercase booleans and JSON-encoded objects (e.g. conditions={...})."""
    if not params:
        return params
    encoded: dict[str, Any] = {}
    for key, value in params.items():
        if isinstance(value, bool):
            encoded[key] = "true" if value else "false"
        elif isinstance(value, dict) or (isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value)):
            encoded[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        elif value is None:
            continue
        else:
            encoded[key] = value
    return encoded


def _raw_write_allowed(method: str, path: str, toolset: str) -> bool:
    if toolset == "all" or _raw_writes_open(toolset):
        return True
    rules = os.getenv("TRONCLASS_RAW_API_WRITE_ALLOW", "")
    target = f"{method.upper()} {path.split('?', 1)[0]}"
    for rule in (item.strip() for item in rules.split(",")):
        if rule and fnmatch.fnmatchcase(target, rule):
            return True
    return False


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------


def create_mcp_server(
    client: Optional[TronClassClient] = None,
    *,
    toolset: Optional[str] = None,
    serve_links: bool = False,
    **settings: Any,
) -> "FastMCP":
    """Build the MCP server.

    toolset (or TRONCLASS_TOOLSET) decides which tools exist:
      read    - read-only tools; raw_api is GET-only (plus TRONCLASS_RAW_API_WRITE_ALLOW).
      student - read + what a student account can do: upload/submit homework, peer review,
                notes, personal calendar events, mark read, and raw_api writes. (default)
      all     - adds instructor/admin tools (create/delete activities, exams, bulletins,
                resource groups, timetables) and unrestricted raw_api methods.

    serve_links adds the HTTP route behind download_file(mode="link"); only the HTTP
    transport sets it, since stdio has no listener to serve the file from.
    """
    if not _MCP_SERVER_AVAILABLE:
        raise ImportError(
            "MCP server requires the 'mcp' package. Install dependencies with: uv sync"
        )
    active_toolset = _resolve_toolset(toolset)

    mcp = FastMCP(
        "tronclass",
        instructions=(
            "Authenticated TronClass (FJU eLearn) MCP server, acting as the configured student. "
            "Start with list_due (what is due soon), list_my_courses (current semester), "
            "list_course_activities (slim; include_details for descriptions), list_course_bulletins, "
            "list_forum_categories / list_forum_topics / get_forum_topic, and download_file. "
            "Paste a TronClass link into resolve_url to get its course/activity IDs. "
            "To hand in a file from a remote client: create_upload_link, send the file to that URL with curl, "
            "then submit_homework_uploads with the returned upload_id. "
            "Times ending in Z are UTC; *_local fields are Taiwan time (UTC+8). "
            "Use raw_api only when no named tool covers the endpoint."
        ),
        **settings,
    )
    tron = client or TronClassClient()
    # Fetched files, so paging through base64 chunks or switching modes does not download
    # the same file again. Cleared after TRONCLASS_DOWNLOAD_CACHE_SECONDS (0 disables).
    download_cache = _ExpiringStore(_env_int("TRONCLASS_DOWNLOAD_CACHE_SECONDS", _DEFAULT_DOWNLOAD_CACHE_SECONDS))
    # Tickets for mode="link". Each holds its own reference to the bytes, so a live link
    # keeps working after the cache drops the file.
    download_links = _ExpiringStore(_env_int("TRONCLASS_DOWNLOAD_LINK_SECONDS", _DEFAULT_DOWNLOAD_LINK_SECONDS))

    # Source -> its live ticket, so asking for a link to the same file again reuses (and
    # extends) one ticket instead of holding another copy against the memory cap.
    link_tickets: dict[tuple[str, Any], str] = {}
    # One-time upload URLs from create_upload_link (HTTP transport only).
    upload_tickets = _UploadTickets(_env_int("TRONCLASS_UPLOAD_LINK_SECONDS", _DEFAULT_UPLOAD_LINK_SECONDS))
    upload_max_bytes = _upload_max_bytes()

    def file_key(upload_id: Optional[int], reference_id: Optional[int], url: Optional[str]) -> tuple[str, Any]:
        if url is not None:
            return ("url", url)
        if upload_id is not None:
            return ("upload", upload_id)
        return ("reference", reference_id)

    def fetch_file(upload_id: Optional[int], reference_id: Optional[int], url: Optional[str]) -> dict[str, Any]:
        key = file_key(upload_id, reference_id, url)
        cached = download_cache.get(key)
        if cached is not None:
            return cached
        if url is not None:
            downloaded = tron.download_url(url)
        else:
            downloaded = tron.download_upload(upload_id=upload_id, reference_id=reference_id)
        if downloaded.get("ok"):
            download_cache.put(key, downloaded, len(downloaded["content"]))
        return downloaded

    if serve_links:
        from starlette.requests import Request
        from starlette.responses import PlainTextResponse, Response

        @mcp.custom_route(_DOWNLOAD_ROUTE_PREFIX + "/{ticket}/{filename:path}", methods=["GET", "HEAD"], include_in_schema=False)
        async def serve_download(request: Request) -> Response:
            entry = download_links.get(request.path_params["ticket"])
            if entry is None:
                return PlainTextResponse("Link not found or expired.", status_code=404, headers={"Cache-Control": "no-store"})
            return Response(
                entry["content"],
                media_type=entry["content_type"],
                headers={
                    "Content-Disposition": _content_disposition(entry["name"]),
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                    "Referrer-Policy": "no-referrer",
                },
            )

        mcp.custom_route(_UPLOAD_ROUTE_PREFIX + "/{ticket}", methods=["PUT", "POST"], include_in_schema=False)(
            _upload_route_handler(upload_tickets, lambda *args, **kwargs: tron.upload_bytes(*args, **kwargs), upload_max_bytes)
        )

    def tool(tier: str = "read") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            if _TOOLSET_RANK[tier] <= _TOOLSET_RANK[active_toolset]:
                return mcp.tool()(fn)
            return fn

        return register

    def fetch_courses() -> list[dict[str, Any]]:
        result = tron.request("GET", "/api/my-courses")
        if not result.get("ok"):
            raise TronClassError(f"Could not list courses: HTTP {result.get('status')}")
        return (result.get("data") or {}).get("courses") or []

    def resolve_course_ids(course_ids: Optional[list[int]]) -> tuple[list[int], dict[Any, str]]:
        courses = fetch_courses()
        names = {course.get("id"): course.get("display_name") or course.get("name") for course in courses}
        if course_ids:
            return list(course_ids), names
        return [course.get("id") for course in _select_current_courses(courses)], names

    # ----- server and discovery -------------------------------------------------

    @tool()
    def server_info() -> str:
        """Return server version, changelog, toolset and configuration status."""
        config = tron.config
        return _json(
            {
                "server": "tronclass",
                "version": __version__,
                "changelog": _CHANGELOG[:3],
                "toolset": active_toolset,
                "tool_count": len(mcp._tool_manager.list_tools()),
                "raw_api_writes": "allowed"
                if active_toolset == "all" or _raw_writes_open(active_toolset)
                else ("allow-list" if os.getenv("TRONCLASS_RAW_API_WRITE_ALLOW") else "blocked (GET only)"),
                "base_url": config.base_url,
                "credentials_configured": bool(config.username and config.password),
                "verify_tls": config.verify_tls,
                "endpoint_catalog": {
                    "api_count": TRONCLASS_API_COUNT,
                    "group_count": len(TRONCLASS_API_GROUPS),
                    "note": "Use endpoint_groups / endpoint_catalog to browse.",
                },
            }
        )

    @tool()
    def auth_status() -> str:
        """Log in if needed and return the current authenticated session summary."""
        return _json(tron.auth_status())

    @tool()
    def endpoint_catalog(
        search: Optional[str] = None,
        group: Optional[str] = None,
        method: Optional[str] = None,
        limit: int = 100,
    ) -> str:
        """Browse the frontend-discovered TronClass API endpoint catalog."""
        return _json(_catalog_search(search=search, group=group, method=method, limit=limit))

    @tool()
    def endpoint_groups(limit: int = _DEFAULT_GROUP_LIMIT) -> str:
        """Summarize discovered endpoint groups with counts and supported methods."""
        groups = _catalog_group_summary()[:limit]
        return _json({"group_count": len(groups), "groups": groups})

    @tool()
    def raw_api(
        path: str,
        method: str = "GET",
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[Any] = None,
        form_body: Optional[dict[str, Any]] = None,
    ) -> str:
        """Call any authenticated TronClass /api endpoint that no named tool covers.

        path: '/api/activities/123', or a full TronClass URL (its query string becomes params).
        method: GET, POST, PUT, PATCH, DELETE (HEAD too). Writes work in the student and all
          toolsets; the read toolset is GET-only unless TRONCLASS_RAW_API_WRITE_ALLOW lists the call.
        params: query string. Booleans become true/false; objects (e.g. conditions) are JSON-encoded.
        json_body: JSON request body, an object or a list. form_body: form fields instead of JSON.
        Use endpoint_catalog to find paths. Homework, exams and other activities are usually
        /api/activities/{id}. The result has status, ok and data (parsed JSON) or text; binary
        files are not decoded, use download_file. Writes act on the real account, so only send
        what the user asked for.
        """
        method = (method or "GET").upper().strip()
        if method not in _RAW_API_METHODS:
            raise TronClassError(f"method must be one of {', '.join(_RAW_API_METHODS)}.")
        path, url_query = _raw_api_target(path, tron.config.base_url)
        if method not in ("GET", "HEAD") and not _raw_write_allowed(method, path, active_toolset):
            raise TronClassError(
                f"raw_api is read-only on this server ({method} {path} refused). "
                "Use a named tool, or ask the server owner to allow it via TRONCLASS_RAW_API_WRITE_ALLOW "
                "(e.g. 'POST /api/topics/*/replies') or the student/all toolset."
            )
        if json_body is not None and form_body is not None:
            raise TronClassError("Pass json_body or form_body, not both.")
        if isinstance(json_body, str):
            try:
                json_body = json.loads(json_body)
            except ValueError as exc:
                raise TronClassError(f"json_body is a string that is not valid JSON: {exc}") from exc
        merged = {**url_query, **(params or {})} or None
        result = tron.request(method, path, params=_raw_api_params(merged), json_body=json_body, form_body=form_body)
        if isinstance(result, dict) and result.get("status") == 404:
            result.setdefault(
                "hint",
                "Not found. Check the path with endpoint_catalog; many items (homework, exams) live at /api/activities/{id}.",
            )
        return _json(result)

    @tool()
    def resolve_url(url: str) -> str:
        """Turn a pasted TronClass link into IDs (course, activity, forum topic, exam, file) and look them up."""
        parsed = _parse_tronclass_url(url)
        resolved: dict[str, Any] = {}
        if parsed.get("activity_id"):
            result = tron.request("GET", _item_path("/api/activities", parsed["activity_id"]))
            if result.get("ok") and isinstance(result.get("data"), dict):
                activity = result["data"]
                resolved["activity"] = _slim_activity(activity)
                parsed.setdefault("course_id", activity.get("course_id"))
            else:
                resolved["activity_error"] = _error(result, f"/api/activities/{parsed['activity_id']}")
        if parsed.get("topic_id"):
            result = tron.request("GET", _item_path("/api/topics", parsed["topic_id"]))
            if result.get("ok") and isinstance(result.get("data"), dict):
                topic = result["data"]
                resolved["topic"] = {
                    "id": topic.get("id"),
                    "title": topic.get("title"),
                    "forum_category_id": topic.get("category_id"),
                    "activity_id": topic.get("activity_id"),
                    "reply_count": topic.get("reply_count"),
                }
            else:
                resolved["topic_error"] = _error(result, f"/api/topics/{parsed['topic_id']}")
        if parsed.get("course_id"):
            result = tron.request("GET", _item_path("/api/courses", parsed["course_id"]))
            if result.get("ok") and isinstance(result.get("data"), dict):
                resolved["course"] = _slim_course(result["data"])
            else:
                resolved["course_error"] = _error(result, f"/api/courses/{parsed['course_id']}")
        next_tools = []
        if parsed.get("activity_id"):
            next_tools += ["get_activity", "list_activity_files"]
        if parsed.get("topic_id"):
            next_tools.append("get_forum_topic")
        if parsed.get("forum_category_id"):
            next_tools.append("list_forum_topics")
        if parsed.get("course_id"):
            next_tools += ["list_course_activities", "list_course_bulletins"]
        if parsed.get("upload_id") or parsed.get("reference_id"):
            next_tools.append("download_file")
        return _json({"ok": bool(len(parsed) > 1), "parsed": parsed, "resolved": resolved, "next_tools": next_tools})

    # ----- courses, todos, due dates ----------------------------------------------

    @tool()
    def list_todos(exclude_course_ids: Optional[list[int]] = None) -> str:
        """Return TronClass' own todo list (mostly unsubmitted homework). For forums, questionnaires and exams as well, use list_due."""
        result = tron.request("GET", "/api/todos")
        if not result.get("ok"):
            return _json(_error(result, "/api/todos"))
        excluded = set(exclude_course_ids or [])
        items = []
        for todo in (result.get("data") or {}).get("todo_list") or []:
            if todo.get("course_id") in excluded:
                continue
            item = {
                "id": todo.get("id"),
                "type": todo.get("type"),
                "title": todo.get("title"),
                "course_id": todo.get("course_id"),
                "course_name": todo.get("course_name"),
                "start_time": todo.get("start_time"),
                "end_time": todo.get("end_time"),
                "end_time_local": _local_time(todo.get("end_time")),
                "is_locked": todo.get("is_locked"),
            }
            if todo.get("not_scored_num"):
                item["peer_reviews_pending"] = todo["not_scored_num"]
            items.append(item)
        items.sort(key=lambda item: item.get("end_time") or "9999")
        return _json({"ok": True, "count": len(items), "items": items})

    @tool()
    def list_due(
        days: int = 14,
        course_ids: Optional[list[int]] = None,
        exclude_course_ids: Optional[list[int]] = None,
        include_undated: bool = False,
        include_done: bool = False,
    ) -> str:
        """What is due in the next `days` days across current-semester courses.

        Merges TronClass' todo list with each course's homework, questionnaires, forums and exams
        (the todo list alone misses forums, questionnaires and exams). status is one of:
        todo (on TronClass' todo list), overdue (still on the todo list after its deadline),
        partial (opened but not completed), open (no completion record), done.
        Forums and questionnaires often have no deadline: those published in the last `days` days
        that you have not completed are listed separately under undated_open. include_undated lists
        every undated item regardless of age (this includes standing boards such as feedback forums).
        """
        now = datetime.now(timezone.utc)
        horizon = now + timedelta(days=max(0, days))
        recent = now - timedelta(days=max(0, days))
        ids, names = resolve_course_ids(course_ids)
        excluded = set(exclude_course_ids or [])
        ids = [course_id for course_id in ids if course_id not in excluded]

        todos_result = tron.request("GET", "/api/todos")
        todos = ((todos_result.get("data") or {}).get("todo_list") or []) if todos_result.get("ok") else []
        todo_index = {(todo.get("type"), todo.get("id")): todo for todo in todos}

        def load(course_id: int) -> dict[str, Any]:
            activities = _get_with_retry(tron, f"/api/courses/{course_id}/activities")
            exams = tron.request("GET", f"/api/courses/{course_id}/exams")
            reads = tron.request("GET", f"/api/course/{course_id}/activity-reads-for-user")
            return {"course_id": course_id, "activities": activities, "exams": exams, "reads": reads}

        with ThreadPoolExecutor(max_workers=4) as pool:
            loaded = list(pool.map(load, ids))

        warnings = []
        if not todos_result.get("ok"):
            warnings.append(_error(todos_result, "/api/todos"))
        items: dict[tuple[Any, Any], dict[str, Any]] = {}
        undated: dict[tuple[Any, Any], dict[str, Any]] = {}

        def entry_for(course_id: Any, course_name: Any, source: dict[str, Any], item_type: Any, status: str) -> dict[str, Any]:
            entry = {
                "course_id": course_id,
                "course_name": course_name,
                "id": source.get("id"),
                "type": item_type,
                "title": source.get("title"),
                "end_time": source.get("end_time"),
                "end_time_local": _local_time(source.get("end_time")),
                "status": status,
            }
            todo = todo_index.get((item_type, source.get("id")))
            if todo and todo.get("not_scored_num"):
                entry["peer_reviews_pending"] = todo["not_scored_num"]
            return {key: value for key, value in entry.items() if value is not None}

        def consider(course_id: int, activity: dict[str, Any], reads: dict[tuple[str, Any], dict[str, Any]]) -> None:
            item_type = activity.get("type")
            if item_type not in _DUE_TYPES:
                return
            key = (item_type, activity.get("id"))
            on_todo_list = key in todo_index
            if on_todo_list and todo_index[key].get("end_time"):
                # The todo carries the deadline of the pending step (e.g. the peer-review period),
                # which can be later than the activity's own submission deadline.
                activity = activity | {"end_time": todo_index[key]["end_time"]}
            read = reads.get(_read_key(item_type, activity.get("id")))
            if on_todo_list:
                status = "todo"
            elif item_type == "exam" and activity.get("exam_submissions"):
                status = "done"
            elif read and read.get("completeness") == "full":
                status = "done"
            elif read and read.get("completeness") == "part":
                status = "partial"
            else:
                status = "open"
            if status == "done" and not include_done:
                return
            end = _parse_time(activity.get("end_time"))
            if end is None:
                if activity.get("is_closed") or activity.get("is_started") is False:
                    return
                entry = entry_for(course_id, names.get(course_id), activity, item_type, status)
                if include_undated:
                    items[key] = entry
                    return
                data = activity.get("data") if isinstance(activity.get("data"), dict) else {}
                published = _parse_time(data.get("publish_time") or activity.get("created_at"))
                if published and published >= recent and status != "done":
                    entry["published_local"] = _local_time(data.get("publish_time") or activity.get("created_at"))
                    undated[key] = entry
                return
            if end < now:
                if on_todo_list:
                    items[key] = entry_for(course_id, names.get(course_id), activity, item_type, "overdue")
                return
            if end <= horizon:
                items[key] = entry_for(course_id, names.get(course_id), activity, item_type, status)

        for loaded_course in loaded:
            course_id = loaded_course["course_id"]
            reads = {}
            if loaded_course["reads"].get("ok"):
                for read in (loaded_course["reads"].get("data") or {}).get("activity_reads") or []:
                    slim = _slim_read(read)
                    reads[(slim["kind"], slim["id"])] = slim
            else:
                warnings.append({"course_id": course_id, **_error(loaded_course["reads"], f"/api/course/{course_id}/activity-reads-for-user")})
            for key in ("activities", "exams"):
                result = loaded_course[key]
                if not result.get("ok"):
                    warnings.append({"course_id": course_id, **_error(result, f"/api/courses/{course_id}/{key}")})
                    continue
                for activity in (result.get("data") or {}).get(key) or []:
                    consider(course_id, activity | {"type": "exam"} if key == "exams" else activity, reads)

        # Todo items the per-course lists did not cover (e.g. a course outside the current term).
        for todo in todos:
            key = (todo.get("type"), todo.get("id"))
            if key in items or key in undated or todo.get("course_id") in excluded:
                continue
            if course_ids and todo.get("course_id") not in course_ids:
                continue
            end = _parse_time(todo.get("end_time"))
            if end is None:
                if include_undated:
                    items[key] = entry_for(todo.get("course_id"), todo.get("course_name"), todo, todo.get("type"), "todo")
                continue
            if end <= horizon:
                status = "overdue" if end < now else "todo"
                items[key] = entry_for(todo.get("course_id"), todo.get("course_name"), todo, todo.get("type"), status)

        ordered = sorted(items.values(), key=lambda item: item.get("end_time") or "9999")
        undated_list = sorted(undated.values(), key=lambda item: item.get("published_local") or "", reverse=True)
        return _json(
            {
                "ok": True,
                "now_local": now.astimezone(_LOCAL_TZ).strftime("%Y-%m-%d %H:%M"),
                "window_days": days,
                "courses_checked": len(ids),
                "count": len(ordered),
                "items": ordered,
                "undated_open": undated_list or None,
                "warnings": warnings or None,
            }
        )

    @tool()
    def list_my_courses(all_semesters: bool = False, semester_id: Optional[int] = None) -> str:
        """List your courses, by default only the current semester (courses running today).

        all_semesters=True returns every enrolled course; semester_id filters to one term.
        """
        courses = fetch_courses()
        if semester_id is not None:
            selected = [course for course in courses if (course.get("semester") or {}).get("id") == semester_id]
            scope = f"semester_id={semester_id}"
        elif all_semesters:
            selected = courses
            scope = "all semesters"
        else:
            selected = _select_current_courses(courses)
            scope = "current semester (start_date <= today <= end_date)"
        return _json(
            {
                "ok": True,
                "scope": scope,
                "count": len(selected),
                "total_enrolled": len(courses),
                "courses": [_slim_course(course) for course in selected],
            }
        )

    @tool("all")
    def list_courses_page(page: int = 1, body: Optional[dict[str, Any]] = None) -> str:
        """Query the paginated /api/courses search (admin/instructor) with an optional body payload."""
        payload = dict(body or {})
        payload.setdefault("page", page)
        return _tool_call(tron, "POST", "/api/courses", body=payload)

    @tool()
    def get_course(course_id: int) -> str:
        """Fetch a course by ID (modules/syllabus, instructors, dates)."""
        return _tool_call(tron, "GET", _item_path("/api/course", course_id))

    @tool()
    def list_recently_visited_courses() -> str:
        """Return recently visited courses for the authenticated user."""
        return _tool_call(tron, "GET", "/api/user/recently-visited-courses", compact_key="visited_courses")

    @tool()
    def list_semesters() -> str:
        """Return semester metadata. Note: is_active is unreliable on FJU; list_my_courses picks the current term by dates."""
        return _tool_call(tron, "GET", "/api/my-semesters", compact_key="semesters")

    # ----- calendar ---------------------------------------------------------------

    @tool()
    def list_calendar_events(params: Optional[dict[str, Any]] = None) -> str:
        """Return personal calendar events. TronClass does not expose the class timetable to students; use list_due for deadlines."""
        return _tool_call(tron, "GET", "/api/calendar-events", params=params, compact_key="events")

    @tool("student")
    def create_calendar_event(body: dict[str, Any]) -> str:
        """Create a personal calendar event via /api/calendar-events."""
        return _tool_call(tron, "POST", "/api/calendar-events", body=body)

    @tool("student")
    def update_calendar_event(event_id: int, body: dict[str, Any]) -> str:
        """Update a personal calendar event by ID."""
        return _tool_call(tron, "PUT", _item_path("/api/calendar-events", event_id), body=body)

    @tool("student")
    def delete_calendar_event(event_id: int) -> str:
        """Delete a personal calendar event by ID."""
        return _tool_call(tron, "DELETE", _item_path("/api/calendar-events", event_id))

    @tool("all")
    def list_calendar_timetables(params: Optional[dict[str, Any]] = None) -> str:
        """List calendar timetables (returns 404 for FJU student accounts)."""
        return _tool_call(tron, "GET", "/api/calendar-timetables", params=params)

    @tool("all")
    def create_calendar_timetable(body: dict[str, Any]) -> str:
        """Create a calendar timetable."""
        return _tool_call(tron, "POST", "/api/calendar-timetables", body=body)

    @tool("all")
    def update_calendar_timetable(timetable_id: int, body: dict[str, Any]) -> str:
        """Update a calendar timetable by ID."""
        return _tool_call(tron, "PUT", _item_path("/api/calendar-timetables", timetable_id), body=body)

    # ----- activities -------------------------------------------------------------

    @tool()
    def list_course_activities(
        course_id: int,
        types: Optional[list[str]] = None,
        include_exams: bool = True,
        include_details: bool = False,
        include_read_status: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> str:
        """List a course's activities, slim by default (id, type, title, dates, file count).

        Exams live in a separate TronClass list and are merged in (type "exam"; their IDs are exam IDs,
        not activity IDs). types filters, e.g. ["homework", "forum", "material", "exam"].
        include_details adds plain-text descriptions, links and files; include_read_status adds
        your completeness (full/part) per item. Paginate with offset/limit.
        The `id` of a non-exam item is the activity_id used by get_activity, list_activity_files and
        submit_homework_uploads; forum items carry forum_category_id for list_forum_topics.
        """
        path = f"/api/courses/{course_id}/activities"
        result = _get_with_retry(tron, path)
        if not result.get("ok"):
            return _json(
                _error(
                    result,
                    path,
                    "TronClass has intermittently answered 404 for valid courses. Check the id with "
                    "list_my_courses (all_semesters=True for old terms) and retry later.",
                )
            )
        activities = list((result.get("data") or {}).get("activities") or [])
        warnings = []
        if include_exams and (not types or "exam" in types):
            exams = tron.request("GET", f"/api/courses/{course_id}/exams")
            if exams.get("ok"):
                activities += [exam | {"type": "exam"} for exam in (exams.get("data") or {}).get("exams") or []]
            else:
                warnings.append(_error(exams, f"/api/courses/{course_id}/exams"))
        if types:
            wanted = {item.lower() for item in types}
            activities = [activity for activity in activities if str(activity.get("type")).lower() in wanted]
        activities.sort(key=lambda item: (item.get("start_time") or item.get("created_at") or "", item.get("id") or 0))
        slim = [_slim_activity(activity, include_details=include_details) for activity in activities]
        if include_read_status:
            reads = tron.request("GET", f"/api/course/{course_id}/activity-reads-for-user")
            if reads.get("ok"):
                index = {}
                for read in (reads.get("data") or {}).get("activity_reads") or []:
                    item = _slim_read(read)
                    index[(item["kind"], item["id"])] = item
                for item in slim:
                    read = index.get(_read_key(item.get("type"), item.get("id")))
                    item["completeness"] = read.get("completeness") if read else "none"
            else:
                warnings.append(_error(reads, f"/api/course/{course_id}/activity-reads-for-user"))
        page = _page(slim, offset, limit)
        counts: dict[str, int] = {}
        for item in slim:
            counts[str(item.get("type"))] = counts.get(str(item.get("type")), 0) + 1
        return _json({"ok": True, "course_id": course_id, "type_counts": counts, **page, "warnings": warnings or None})

    @tool()
    def get_activity(activity_id: int) -> str:
        """Fetch one activity's full record by activity ID (any type: homework, material, forum, ...)."""
        return _tool_call(tron, "GET", _item_path("/api/activities", activity_id))

    @tool()
    def list_activity_reads(course_id: int) -> str:
        """Your read/completion status per activity in a course (completeness: full or part; missing = never opened)."""
        path = f"/api/course/{course_id}/activity-reads-for-user"
        result = tron.request("GET", path)
        if not result.get("ok"):
            return _json(_error(result, path))
        reads = [_slim_read(read) for read in (result.get("data") or {}).get("activity_reads") or []]
        return _json({"ok": True, "course_id": course_id, "count": len(reads), "items": reads})

    @tool("all")
    def create_activity(body: dict[str, Any]) -> str:
        """Create an activity (instructor)."""
        return _tool_call(tron, "POST", "/api/activities/", body=body)

    @tool("all")
    def update_activity(activity_id: int, body: dict[str, Any]) -> str:
        """Update an activity by ID (instructor)."""
        return _tool_call(tron, "PUT", _item_path("/api/activities", activity_id), body=body)

    @tool("all")
    def delete_activity(activity_id: int) -> str:
        """Delete an activity by ID (instructor)."""
        return _tool_call(tron, "DELETE", _item_path("/api/activities", activity_id))

    @tool("all")
    def check_activity_delete(activity_id: int) -> str:
        """Check whether an activity can be deleted (instructor)."""
        return _tool_call(
            tron,
            "GET",
            "/api/activities/delete-check",
            params={"activity_id": activity_id},
        )

    @tool("all")
    def get_activity_dependencies(activity_id: int) -> str:
        """Inspect whether an activity has dependent records (instructor)."""
        return _tool_call(
            tron,
            "GET",
            "/api/activities/have-dependents",
            params={"activity_id": activity_id},
        )

    @tool("student")
    def mark_activity_read(course_id: int, activity_ids: list[int], body: Optional[dict[str, Any]] = None) -> str:
        """Mark one or more course activities as read."""
        payload = {"course_id": course_id, "activity_ids": activity_ids}
        if body:
            payload.update(body)
        return _tool_call(tron, "POST", "/api/course/activities-read/", body=payload)

    @tool()
    def get_homework(homework_id: int) -> str:
        """Fetch homework details by ID (the homework's activity ID works)."""
        result = tron.request("GET", _item_path("/api/homework", homework_id))
        if result.get("status") == 404:
            # On FJU the homework ID shown in lists is the activity ID; /api/homework/{id} 404s for it.
            fallback = tron.request("GET", _item_path("/api/activities", homework_id))
            if fallback.get("ok"):
                return _json({**fallback, "source": f"/api/activities/{homework_id}"})
        return _json(result)

    @tool("all")
    def update_homework(homework_id: int, body: dict[str, Any]) -> str:
        """Update homework by ID (instructor)."""
        return _tool_call(tron, "PUT", _item_path("/api/homework", homework_id), body=body)

    @tool()
    def list_exams(course_id: Optional[int] = None, params: Optional[dict[str, Any]] = None) -> str:
        """List a course's exams/quizzes (slim) with course_id; without it, the generic /api/exams/ list."""
        if course_id is None:
            return _tool_call(tron, "GET", "/api/exams/", params=params)
        path = f"/api/courses/{course_id}/exams"
        result = tron.request("GET", path, params=params)
        if not result.get("ok"):
            return _json(_error(result, path))
        exams = [_slim_activity(exam | {"type": "exam"}) for exam in (result.get("data") or {}).get("exams") or []]
        return _json({"ok": True, "course_id": course_id, "count": len(exams), "items": exams})

    @tool("all")
    def create_exam(body: dict[str, Any]) -> str:
        """Create an exam (instructor)."""
        return _tool_call(tron, "POST", "/api/exams/", body=body)

    @tool("all")
    def delete_exam(exam_id: int) -> str:
        """Delete an exam by ID (instructor)."""
        return _tool_call(tron, "DELETE", _item_path("/api/exams", exam_id))

    @tool("all")
    def batch_delete_exams(exam_ids: list[int]) -> str:
        """Delete multiple exams in one request (instructor)."""
        return _tool_call(tron, "DELETE", "/api/exams/batch_delete", body={"exam_ids": exam_ids})

    @tool()
    def list_questionnaires(params: Optional[dict[str, Any]] = None) -> str:
        """List questionnaires."""
        return _tool_call(tron, "GET", "/api/questionnaires/", params=params)

    @tool()
    def list_submissions(params: Optional[dict[str, Any]] = None) -> str:
        """List submissions."""
        return _tool_call(tron, "GET", "/api/submissions/", params=params)

    @tool("all")
    def create_submission(body: dict[str, Any]) -> str:
        """Create a raw submission record. Students should use submit_homework_uploads instead."""
        return _tool_call(tron, "POST", "/api/submissions/", body=body)

    # ----- bulletins and forums -----------------------------------------------------

    @tool()
    def list_course_bulletins(
        course_id: Optional[int] = None,
        days: Optional[int] = None,
        offset: int = 0,
        limit: int = 20,
        max_content_chars: int = 1500,
    ) -> str:
        """Course announcements (公告), newest first, as plain text with attachment download args.

        Without course_id, gathers bulletins from every current-semester course. days limits to
        bulletins created in the last N days.
        """
        if course_id is not None:
            ids, names = [course_id], {}
        else:
            ids, names = resolve_course_ids(None)

        def load(cid: int) -> tuple[int, dict[str, Any]]:
            return cid, tron.request("GET", f"/api/courses/{cid}/bulletins")

        with ThreadPoolExecutor(max_workers=4) as pool:
            loaded = list(pool.map(load, ids))
        cutoff = datetime.now(timezone.utc) - timedelta(days=days) if days else None
        bulletins, warnings = [], []
        for cid, result in loaded:
            if not result.get("ok"):
                warnings.append({"course_id": cid, **_error(result, f"/api/courses/{cid}/bulletins")})
                continue
            for bulletin in (result.get("data") or {}).get("bulletins") or []:
                created = _parse_time(bulletin.get("updated_at") or bulletin.get("created_at"))
                if cutoff and created and created < cutoff:
                    continue
                slim = _slim_bulletin(bulletin, max_content_chars)
                slim["course_id"] = cid
                if names.get(cid):
                    slim["course_name"] = names[cid]
                bulletins.append(slim)
        bulletins.sort(key=lambda item: item.get("updated_at") or item.get("created_at") or "", reverse=True)
        return _json({"ok": True, **_page(bulletins, offset, limit), "warnings": warnings or None})

    @tool()
    def list_forum_categories(course_id: int) -> str:
        """List a course's discussion boards (討論區): one category per forum activity, with topic IDs and reply counts."""
        path = f"/api/courses/{course_id}/topic-categories"
        result = tron.request("GET", path)
        if not result.get("ok"):
            return _json(_error(result, path))
        categories = []
        for category in (result.get("data") or {}).get("topic_categories") or []:
            activity = category.get("activity") or {}
            topics = category.get("topics") or []
            categories.append(
                {
                    "category_id": category.get("id"),
                    "activity_id": category.get("activity_id") or None,
                    "title": category.get("title") or "(course discussion board)",
                    "topic_count": len(topics),
                    "reply_count": sum(topic.get("reply_count") or 0 for topic in topics),
                    "topic_ids": [topic.get("id") for topic in topics],
                    "is_closed": activity.get("is_closed"),
                    "end_time": activity.get("end_time"),
                }
            )
        return _json({"ok": True, "course_id": course_id, "count": len(categories), "items": categories})

    @tool()
    def list_forum_topics(category_id: int, page: int = 1, page_size: int = 20, max_content_chars: int = 600) -> str:
        """List topics (posts) in a forum category with plain-text content and reply/unread counts."""
        path = f"/api/forum/categories/{category_id}"
        result = tron.request("GET", path, params={"page": page, "page_size": page_size})
        if not result.get("ok"):
            return _json(_error(result, path))
        data = result.get("data") or {}
        listing = data.get("result") or {}
        topics = [_slim_post(topic, {}, max_content_chars) for topic in listing.get("topics") or []]
        return _json(
            {
                "ok": True,
                "category_id": category_id,
                "activity_id": data.get("activity_id"),
                "page": listing.get("page", page),
                "pages": listing.get("pages"),
                "total": listing.get("total"),
                "count": len(topics),
                "items": topics,
            }
        )

    @tool()
    def get_forum_topic(
        topic_id: int,
        reply_offset: int = 0,
        reply_limit: int = 30,
        max_content_chars: int = 1500,
        newest_first: bool = False,
    ) -> str:
        """Read a forum topic and a page of its replies as plain text (author, role, time, attachments).

        Replies are paginated with reply_offset/reply_limit; the class roster TronClass attaches is dropped.
        """
        path = _item_path("/api/topics", topic_id)
        result = tron.request("GET", path)
        if not result.get("ok"):
            return _json(_error(result, path))
        topic = result.get("data") or {}
        roles = _role_map(topic.get("enrollments"))
        replies = [reply for reply in topic.get("replies") or [] if isinstance(reply, dict)]
        replies.sort(key=lambda reply: reply.get("created_at") or "", reverse=newest_first)
        slim_replies = [_slim_post(reply, roles, max_content_chars) for reply in replies]
        header = _slim_post(topic, roles, max_content_chars * 2)
        header.update(
            {
                "forum_category_id": topic.get("category_id"),
                "activity_id": topic.get("activity_id"),
                "is_closed": topic.get("is_closed"),
            }
        )
        return _json({"ok": True, "topic": header, "replies": _page(slim_replies, reply_offset, reply_limit)})

    # ----- peer review --------------------------------------------------------------

    @tool()
    def list_peer_review_todos() -> str:
        """List pending TronClass peer-review / mutual-evaluation todos for the authenticated student."""
        return _json(tron.list_peer_review_todos())

    @tool()
    def get_peer_submission(activity_id: int, submitter_id: int) -> str:
        """Fetch a peer submitter's homework submission, including upload/document metadata when visible."""
        return _json(tron.get_peer_submission(activity_id, submitter_id))

    @tool("student")
    def submit_peer_review_score(
        activity_id: int,
        submitter_id: int,
        score: float,
        comment: str,
        inter_score_id: Optional[int] = None,
        upload_ids: Optional[list[int]] = None,
        rubric_score: Optional[list[dict[str, Any]]] = None,
    ) -> str:
        """Submit/update a plain-text student peer-review score and comment for a target submission."""
        return _json(
            tron.submit_peer_review_score(
                activity_id,
                submitter_id,
                score,
                comment,
                inter_score_id=inter_score_id,
                upload_ids=upload_ids,
                rubric_score=rubric_score,
            )
        )

    # ----- uploads, files and submission ------------------------------------------

    @tool("student")
    def upload_file(
        file_path: str,
        name: Optional[str] = None,
        parent_type: Optional[str] = None,
        parent_id: int = 0,
        source: str = "",
    ) -> str:
        """Upload a file that is on the server's own disk into TronClass storage. Returns the upload ID for later submission.

        Only works when the server runs on the same machine as the file (stdio / local setups).
        A remote client should call create_upload_link and send the file to the returned URL.
        """
        return _json(
            tron.upload_file(
                file_path,
                name=name,
                parent_type=parent_type,
                parent_id=parent_id,
                source=source,
            )
        )

    @tool("student")
    def upload_file_content(
        name: str,
        content_base64: str,
        parent_type: Optional[str] = None,
        parent_id: int = 0,
        source: str = "",
    ) -> str:
        """Upload small base64-encoded file content into TronClass storage. Returns the upload ID for later submission.

        Meant for small files (a few KB) that fit in a tool call. For anything larger with a remote
        server, use create_upload_link and send the file with curl instead.
        """
        try:
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise TronClassError(f"content_base64 is not valid base64: {exc}") from exc
        return _json(
            tron.upload_bytes(
                content,
                name,
                parent_type=parent_type,
                parent_id=parent_id,
                source=source,
            )
        )

    @tool("student")
    def create_upload_link(
        name: str,
        parent_type: Optional[str] = None,
        parent_id: int = 0,
        source: str = "",
        ctx: Optional[Context] = None,
    ) -> str:
        """Get a one-time URL to upload a file of any size into TronClass storage (HTTP transport only).

        Use this when the file is on the client's machine and too big for upload_file_content.
        Send the raw file as the request body, then pass upload_id to submit_homework_uploads:
            curl --fail-with-body -T ./answer.pdf "<upload_url>"
        (PUT; --data-binary @file with POST also works; multipart -F is refused.) The response is
        JSON with upload_id. The name given here is the name stored in TronClass. The link works
        once, expires after a few minutes, and only stores the file: it never submits anything.
        If the response is lost, get_upload_link_status returns the result.
        """
        if not serve_links:
            raise TronClassError(
                "create_upload_link needs the HTTP transport (--transport http). With a local server use upload_file."
            )
        if not name or not name.strip():
            raise TronClassError("name is required (the file name TronClass will show).")
        base = _public_base_url(ctx)
        ticket, entry = upload_tickets.create(
            {"name": name.strip(), "parent_type": parent_type, "parent_id": parent_id, "source": source}
        )
        url = f"{base}{_UPLOAD_ROUTE_PREFIX}/{ticket}"
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=upload_tickets.ttl)
        return _json(
            {
                "ok": True,
                "upload_url": url,
                "method": "PUT",
                "name": name.strip(),
                "max_bytes": upload_max_bytes,
                "expires_in_seconds": upload_tickets.ttl,
                "expires_at": expires_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "example": f'curl --fail-with-body -T ./FILE "{url}"',
                "next": "Pass the upload_id from the response to submit_homework_uploads.",
                "note": "One upload per link. Anyone with this URL can store one file in your TronClass storage until it is used or expires.",
            }
        )

    @tool("student")
    def get_upload_link_status(upload_url: str) -> str:
        """Check a create_upload_link URL: pending, uploading, or done with the TronClass upload ID."""
        ticket = urlsplit(upload_url).path.rstrip("/").rsplit("/", 1)[-1] if "/" in upload_url else upload_url
        status = upload_tickets.status(ticket)
        if status is None:
            return _json({"ok": False, "state": "missing", "error": "Upload link not found or expired."})
        upload = (status.get("result") or {}).get("upload") or {}
        return _json({"ok": True, **status, "upload_id": upload.get("id")})

    @tool()
    def list_activity_files(activity_id: int) -> str:
        """List files attached to an activity (materials, homework instructions). Pass an entry's download_file_args to download_file."""
        result = tron.request("GET", _item_path("/api/activities", activity_id))
        if not result.get("ok"):
            return _json(_error(result, f"/api/activities/{activity_id}"))
        files = _collect_uploads(result.get("data"))
        return _json({"ok": True, "activity_id": activity_id, "count": len(files), "files": files})

    @tool()
    def list_course_files(course_id: int, offset: int = 0, limit: int = 100) -> str:
        """List files attached to every activity in a course. Pass an entry's download_file_args to download_file."""
        path = f"/api/courses/{course_id}/activities"
        result = _get_with_retry(tron, path)
        if not result.get("ok"):
            return _json(_error(result, path))
        files = _collect_uploads(result.get("data"))
        return _json({"ok": True, "course_id": course_id, **_page(files, offset, limit)})

    @tool()
    def download_file(
        upload_id: Optional[int] = None,
        reference_id: Optional[int] = None,
        url: Optional[str] = None,
        mode: str = "auto",
        pages: Optional[str] = None,
        max_chars: int = 60_000,
        sheet: Optional[str] = None,
        max_rows: int = 200,
        byte_offset: int = 0,
        byte_length: int = _DEFAULT_BASE64_CHUNK,
        save_to_download_dir: bool = False,
        ctx: Optional[Context] = None,
    ):
        """Fetch a TronClass file; the server downloads the bytes itself (no signed-link fetching needed).

        Identify the file with exactly one of: reference_id or upload_id (from download_file_args in
        list_activity_files / list_course_files / bulletins / forum posts), or url (a TronClass /api file
        link or a signed storage link such as mediaelearn2.fju.edu.tw).

        mode:
          auto   - text files, PDF, DOCX, PPTX: extracted text; XLSX: rows per sheet; images: the image.
          text   - extracted text only.
          pages  - PDF: render pages as images (diagrams, scans, slides); PPTX: the pictures on the slides.
                   Up to 8 per call; choose with pages, e.g. "1-4" or "2,5".
          base64 - raw bytes as base64 in chunks: byte_offset/byte_length, follow next_offset.
          link   - a temporary URL that serves the raw, unmodified file (HTTP transport only).
                   Anyone with the URL can download the file until it expires; fetch it with
                   curl/wget or open it in a browser. Best for large or binary files.
        Fetched files are cached for a few minutes, so later chunks or modes do not download again.
        pages also limits text extraction for PDF/PPTX. save_to_download_dir writes the file into
        TRONCLASS_DOWNLOAD_DIR on the server machine.
        """
        given = [value is not None for value in (upload_id, reference_id, url)]
        if sum(given) != 1:
            raise TronClassError("Pass exactly one of upload_id, reference_id or url.")
        mode = mode.lower().strip()
        if mode not in ("auto", "text", "pages", "base64", "link"):
            raise TronClassError("mode must be auto, text, pages, base64 or link.")
        if mode == "link" and not serve_links:
            raise TronClassError(
                "mode='link' needs the HTTP transport (--transport http). Use mode='base64', "
                "or save_to_download_dir=True when the server runs on your machine."
            )
        link_base = _public_base_url(ctx) if mode == "link" else None
        downloaded = fetch_file(upload_id, reference_id, url)
        if not downloaded.get("ok"):
            return _json(downloaded)
        content: bytes = downloaded["content"]
        name = downloaded.get("name") or f"upload-{upload_id or reference_id or 'file'}"
        content_type = downloaded["content_type"].split(";")[0].strip()
        suffix = Path(name).suffix.lower()
        info: dict[str, Any] = {
            "ok": True,
            "name": name,
            "content_type": content_type,
            "size": len(content),
        }

        if save_to_download_dir:
            download_dir = os.getenv("TRONCLASS_DOWNLOAD_DIR")
            if not download_dir:
                raise TronClassError("Set TRONCLASS_DOWNLOAD_DIR to enable saving downloads.")
            target_dir = Path(download_dir).expanduser().resolve()
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / _safe_filename(name)
            target.write_bytes(content)
            info["saved_to"] = str(target)

        if mode == "link":
            source = file_key(upload_id, reference_id, url)
            ticket = link_tickets.get(source)
            if ticket is None or download_links.get(ticket) is None:
                ticket = secrets.token_urlsafe(32)
                if len(link_tickets) > 1000:  # only forgets reuse; issued links stay valid
                    link_tickets.clear()
                link_tickets[source] = ticket
            entry = {"name": name, "content_type": content_type or "application/octet-stream", "content": content}
            if not download_links.put(ticket, entry, len(content)):
                raise TronClassError("Download links are disabled (TRONCLASS_DOWNLOAD_LINK_SECONDS is 0).")
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=download_links.ttl)
            info.update(
                {
                    "url": f"{link_base}{_DOWNLOAD_ROUTE_PREFIX}/{ticket}/{quote(_safe_filename(name), safe='')}",
                    "expires_in_seconds": download_links.ttl,
                    "expires_at": expires_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "note": "Anyone with this URL can download the file until it expires.",
                }
            )
            return _json(info)

        if mode == "base64":
            start = max(0, byte_offset)
            length = max(1, min(byte_length, _DEFAULT_BASE64_CHUNK))
            chunk = content[start : start + length]
            end = start + len(chunk)
            info.update(
                {
                    "byte_offset": start,
                    "byte_length": len(chunk),
                    "next_offset": end if end < len(content) else None,
                    "complete": start == 0 and end >= len(content),
                    "content_base64": base64.b64encode(chunk).decode("ascii"),
                }
            )
            return _json(info)

        is_pdf = suffix == ".pdf" or content_type == "application/pdf"
        if mode == "pages":
            if is_pdf:
                total = _pdf_page_count(content)
                selected = _parse_page_spec(pages, total)
                chosen = selected[:_MAX_PAGE_IMAGES]
                rendered = _render_pdf_pages(content, chosen)
                info.update({"page_count": total, "rendered_pages": chosen})
                if len(selected) > len(chosen):
                    info["note"] = f"Rendered the first {len(chosen)} requested pages; ask for the next range with pages."
                blocks: list[Any] = [TextContent(type="text", text=_json(info))]
                for number, data in rendered:
                    blocks.append(TextContent(type="text", text=f"page {number}"))
                    blocks.append(ImageContent(type="image", data=base64.b64encode(data).decode(), mimeType="image/jpeg"))
                return blocks
            if suffix == ".pptx":
                images, skipped = _pptx_slide_images(content, pages, _MAX_PAGE_IMAGES)
                info.update({"image_count": len(images), "skipped": skipped or None})
                info["text"] = (_extract_text(name, content_type, content, pages) or "")[:max_chars]
                blocks = [TextContent(type="text", text=_json(info))]
                for number, media, data, mime in images:
                    blocks.append(TextContent(type="text", text=f"slide {number}: {media}"))
                    blocks.append(ImageContent(type="image", data=base64.b64encode(data).decode(), mimeType=mime))
                return blocks
            raise TronClassError("mode='pages' supports PDF and PPTX files. Use mode='base64' or 'link' for other binaries.")

        image_type = _IMAGE_TYPES.get(suffix) or (content_type if content_type.startswith("image/") else None)
        if image_type and mode == "auto":
            return [
                TextContent(type="text", text=_json(info)),
                ImageContent(type="image", data=base64.b64encode(content).decode(), mimeType=image_type),
            ]

        if suffix in (".xlsx", ".xlsm") and mode == "auto":
            try:
                info.update(_extract_xlsx_rows(content, sheet=sheet, max_rows=max(1, max_rows)))
                return _json(info)
            except TronClassError:
                raise
            except Exception as exc:  # fall back to shared-strings text below
                info["extract_error"] = f"{type(exc).__name__}: {exc}"

        try:
            text = _extract_text(name, content_type, content, pages)
        except Exception as exc:  # corrupt or unusual files should still return metadata
            info["extract_error"] = f"{type(exc).__name__}: {exc}"
            text = None
        if text is not None:
            info["chars"] = len(text)
            info["truncated"] = len(text) > max_chars
            info["text"] = text[:max_chars]
            if is_pdf:
                info["hint"] = "Diagrams and images are not in the text; call again with mode='pages' to see pages."
        else:
            info["note"] = "No text extraction for this format. Use mode='base64' or 'link' to get the bytes."
        return _json(info)

    @tool("student")
    def submit_homework_uploads(
        activity_id: int,
        upload_ids: list[int],
        comment: str = "",
        draft: bool = False,
        user_id: Optional[int] = None,
    ) -> str:
        """Submit uploaded file IDs (upload.id from upload_file*) to a homework activity (its activity ID)."""
        return _json(
            tron.submit_homework_uploads(
                activity_id,
                upload_ids,
                comment=comment,
                draft=draft,
                user_id=user_id,
            )
        )

    # ----- notes, grades, org bulletins, resources --------------------------------

    @tool()
    def list_notes(course_id: Optional[int] = None) -> str:
        """Return notes, optionally filtered by course ID."""
        params = {"course_id": course_id} if course_id is not None else None
        return _tool_call(tron, "GET", "/api/notes", params=params, compact_key="notes")

    @tool("student")
    def create_note(body: dict[str, Any]) -> str:
        """Create a note."""
        return _tool_call(tron, "POST", "/api/notes", body=body)

    @tool("student")
    def update_note(note_id: int, body: dict[str, Any]) -> str:
        """Update a note by ID."""
        return _tool_call(tron, "PUT", _item_path("/api/notes", note_id), body=body)

    @tool("student")
    def delete_note(note_id: int) -> str:
        """Delete a note by ID."""
        return _tool_call(tron, "DELETE", _item_path("/api/notes", note_id))

    @tool()
    def list_grades(course_id: Optional[int] = None, org_id: Optional[int] = None) -> str:
        """Return grades, optionally filtered by course_id or org_id."""
        params: dict[str, Any] = {}
        if course_id is not None:
            params["course_id"] = course_id
        if org_id is not None:
            params["org_id"] = org_id
        return _tool_call(tron, "GET", "/api/grades", params=params or None)

    @tool()
    def list_org_bulletins(params: Optional[dict[str, Any]] = None) -> str:
        """List organization-wide bulletins. For course announcements use list_course_bulletins."""
        return _tool_call(tron, "GET", "/api/org-bulletin/bulletins", params=params)

    @tool("all")
    def create_org_bulletin(body: dict[str, Any]) -> str:
        """Create an organization bulletin (admin)."""
        return _tool_call(tron, "POST", "/api/org-bulletin/bulletins", body=body)

    @tool("all")
    def update_org_bulletin(bulletin_id: int, body: dict[str, Any]) -> str:
        """Update an organization bulletin by ID (admin)."""
        return _tool_call(tron, "PUT", _item_path("/api/org-bulletin/bulletins", bulletin_id), body=body)

    @tool("all")
    def delete_org_bulletin(bulletin_id: int) -> str:
        """Delete an organization bulletin by ID (admin)."""
        return _tool_call(tron, "DELETE", _item_path("/api/org-bulletin/bulletins", bulletin_id))

    @tool()
    def list_org_bulletin_classifications() -> str:
        """List organization bulletin classifications."""
        return _tool_call(tron, "GET", "/api/org-bulletin/classifications")

    @tool()
    def list_resource_groups(course_id: Optional[int] = None, params: Optional[dict[str, Any]] = None) -> str:
        """List resource groups, optionally filtered by course ID."""
        merged = dict(params or {})
        if course_id is not None:
            merged["course_id"] = course_id
        return _tool_call(tron, "GET", "/api/resource-groups", params=merged or None)

    @tool()
    def get_resource_group(group_id: int) -> str:
        """Fetch a resource group by ID."""
        return _tool_call(tron, "GET", _item_path("/api/resource-groups", group_id))

    @tool("all")
    def create_resource_group(body: dict[str, Any]) -> str:
        """Create a resource group (instructor)."""
        return _tool_call(tron, "POST", "/api/resource-groups/", body=body)

    @tool("all")
    def update_resource_group(group_id: int, body: dict[str, Any]) -> str:
        """Update a resource group by ID (instructor)."""
        return _tool_call(tron, "PUT", _item_path("/api/resource-groups", group_id), body=body)

    @tool("all")
    def delete_resource_group(group_id: int) -> str:
        """Delete a resource group by ID (instructor)."""
        return _tool_call(tron, "DELETE", _item_path("/api/resource-groups", group_id))

    @tool()
    def list_resource_group_folders(group_id: Optional[int] = None, params: Optional[dict[str, Any]] = None) -> str:
        """List resource group folders, optionally scoped by group ID."""
        merged = dict(params or {})
        if group_id is not None:
            merged["group_id"] = group_id
        return _tool_call(tron, "GET", "/api/resource-groups/folders", params=merged or None)

    @tool()
    def list_resource_group_resources(group_id: Optional[int] = None, params: Optional[dict[str, Any]] = None) -> str:
        """List resources inside resource groups, optionally scoped by group ID."""
        merged = dict(params or {})
        if group_id is not None:
            merged["group_id"] = group_id
        return _tool_call(tron, "GET", "/api/resource-groups/resources", params=merged or None)

    @tool()
    def list_entries(params: Optional[dict[str, Any]] = None) -> str:
        """List entry records."""
        return _tool_call(tron, "GET", "/api/entries", params=params)

    return mcp


def run_mcp_server(
    verbose: bool = False,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
    token: Optional[str] = None,
) -> None:
    if not _MCP_SERVER_AVAILABLE:
        print(
            "Error: MCP server requires the 'mcp' package.\n"
            "Install dependencies with: uv sync",
            file=sys.stderr,
        )
        sys.exit(1)

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        stream=sys.stderr,
    )
    if transport == "stdio":
        server = create_mcp_server()
        asyncio.run(server.run_stdio_async())
        return

    # Remote clients such as claude.ai reach the server through a public URL, and every tool
    # acts with the configured TronClass account, so the endpoint path carries a secret token.
    if not token:
        print(
            "Error: HTTP transport requires a secret token. Set TRONCLASS_MCP_TOKEN or pass --token.\n"
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\"",
            file=sys.stderr,
        )
        sys.exit(1)
    from mcp.server.transport_security import TransportSecuritySettings

    server = create_mcp_server(
        host=host,
        port=port,
        streamable_http_path=f"/{token}/mcp",
        serve_links=True,
        stateless_http=True,
        # The public hostname of a tunnel or reverse proxy is not known ahead of time;
        # the secret path is what guards the endpoint.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    print(f"TronClass MCP {__version__} listening on http://{host}:{port}/<token>/mcp", file=sys.stderr)
    server.run(transport="streamable-http")


def main() -> None:
    load_dotenv(Path.cwd() / ".env", Path(__file__).resolve().parent / ".env")
    parser = argparse.ArgumentParser(description="Run the TronClass MCP server.")
    parser.add_argument("--version", action="version", version=f"tronclass-mcp {__version__}")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging to stderr.")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default=os.getenv("TRONCLASS_MCP_TRANSPORT", "stdio"),
        help="stdio for local clients, http (Streamable HTTP) for remote clients such as claude.ai.",
    )
    parser.add_argument("--host", default=os.getenv("TRONCLASS_MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("TRONCLASS_MCP_PORT", "8000")))
    parser.add_argument(
        "--token",
        default=os.getenv("TRONCLASS_MCP_TOKEN"),
        help="Secret path segment for the HTTP endpoint (prefer the TRONCLASS_MCP_TOKEN env var).",
    )
    parser.add_argument(
        "--toolset",
        choices=list(TOOLSETS),
        default=None,
        help="Which tools to expose: read, student (default) or all. Overrides TRONCLASS_TOOLSET.",
    )
    args = parser.parse_args()
    if args.toolset:
        os.environ["TRONCLASS_TOOLSET"] = args.toolset
    _resolve_toolset(None)  # fail fast on a bad TRONCLASS_TOOLSET
    run_mcp_server(
        verbose=args.verbose,
        transport=args.transport,
        host=args.host,
        port=args.port,
        token=args.token,
    )


if __name__ == "__main__":
    main()
