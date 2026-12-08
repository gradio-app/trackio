"""The main API layer for the Trackio UI."""

import asyncio
import base64
import hashlib
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import warnings
from collections import deque
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, TypedDict, cast
from urllib.parse import urlencode

import httpx2
import huggingface_hub as hf
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Route

import trackio.cas as cas
import trackio.references as references
import trackio.utils as utils
from trackio.asgi_app import (
    cleanup_uploaded_temp_file,
    consume_uploaded_temp_file,
    create_trackio_starlette_app,
)
from trackio.console import DEFAULT_MAX_CHARS, read_console_output
from trackio.exceptions import TrackioAPIError
from trackio.media import get_project_media_path
from trackio.registry_bucket import BucketRegistryStorage
from trackio.registry_storage import RegistryStorage, validate_registry_name
from trackio.sqlite_storage import SQLiteStorage
from trackio.typehints import (
    AlertEntry,
    ArtifactBlobUploadEntry,
    LogEntry,
    Manifest,
    Sha256Digest,
    SystemLogEntry,
    UploadEntry,
)
from trackio.utils import canonical_project_name, on_spaces


class _MetricBatch(TypedDict):
    metrics: list[dict[str, Any]]
    steps: list[int | None]
    log_ids: list[str | None]
    config: dict[str, Any] | None


class _SystemMetricBatch(TypedDict):
    metrics: list[dict[str, Any]]
    timestamps: list[str | None]
    log_ids: list[str | None]


class _AlertBatch(TypedDict):
    titles: list[str]
    texts: list[str | None]
    levels: list[str]
    steps: list[int | None]
    timestamps: list[str | None]
    alert_ids: list[str | None]


class _BulkLogPayload(TypedDict):
    project: str
    run: str
    run_id: str | None
    metrics_list: list[dict[str, Any]]
    steps: list[int | None]
    config: dict[str, Any] | None
    log_ids: list[str | None] | None


class _BulkLogSystemPayload(TypedDict):
    project: str
    run: str
    run_id: str | None
    metrics_list: list[dict[str, Any]]
    timestamps: list[str]
    log_ids: list[str | None] | None


class _BulkAlertPayload(TypedDict):
    project: str
    run: str
    run_id: str | None
    titles: list[str]
    texts: list[str | None]
    levels: list[str]
    steps: list[int | None]
    timestamps: list[str]
    alert_ids: list[str | None] | None


def _validate_sha256_digest(digest: Any) -> Sha256Digest:
    try:
        return cas.validate_digest(digest)
    except ValueError as err:
        raise TrackioAPIError(f"Invalid sha256 digest: {digest!r}") from err


def _validate_project_name(project: Any) -> str:
    if not isinstance(project, str):
        raise TrackioAPIError(f"Invalid project name: {project!r}")
    return canonical_project_name(project)


HfApi = hf.HfApi()

logger = logging.getLogger("trackio")

_write_queue: deque[tuple[str, Any]] = deque()
_flush_thread: threading.Thread | None = None
_flush_lock = threading.Lock()
_FLUSH_INTERVAL = 2.0
_MAX_RETRIES = 30

_LOGS_BATCH_MAX_RUNS = 64
_LOGS_BATCH_MAX_POINTS = 10_000

_inbox_poller_thread: threading.Thread | None = None
_inbox_poller_lock = threading.Lock()


def import_inbox_once() -> int:
    from trackio import fragments  # noqa: PLC0415

    imported = fragments.import_inbox_dir()
    bucket_id = os.environ.get("TRACKIO_BUCKET_ID")
    if bucket_id:
        imported += fragments.import_inbox_from_bucket(bucket_id)
    return imported


def _inbox_poll_loop() -> None:
    while True:
        try:
            imported = import_inbox_once()
            if imported:
                logger.info("imported %d records from inbox fragments", imported)
        except Exception as e:
            logger.warning("inbox fragment import failed: %s", e)
        interval = utils.get_inbox_poll_interval()
        time.sleep(interval)


def start_inbox_poller() -> None:
    global _inbox_poller_thread
    if utils.writes_paused():
        return
    with _inbox_poller_lock:
        if _inbox_poller_thread is not None and _inbox_poller_thread.is_alive():
            return
        _inbox_poller_thread = threading.Thread(target=_inbox_poll_loop, daemon=True)
        _inbox_poller_thread.start()


def _normalize_logs_batch_runs(runs: Any) -> list[dict[str, Any]]:
    if not isinstance(runs, list):
        raise TrackioAPIError("runs must be a list")
    if len(runs) > _LOGS_BATCH_MAX_RUNS:
        raise TrackioAPIError(
            f"runs cannot contain more than {_LOGS_BATCH_MAX_RUNS} entries"
        )
    out: list[dict[str, Any]] = []
    for i, r in enumerate(runs):
        if not isinstance(r, dict):
            raise TrackioAPIError(f"runs[{i}] must be an object")
        out.append({"run": r.get("run"), "run_id": r.get("run_id")})
    return out


def _normalize_logs_batch_max_points(max_points: Any) -> int:
    if max_points is None:
        return 3000
    if isinstance(max_points, bool):
        raise TrackioAPIError("max_points must be a number or null")
    if isinstance(max_points, float):
        if not max_points.is_integer():
            raise TrackioAPIError("max_points must be a whole number")
        max_points = int(max_points)
    if not isinstance(max_points, int):
        raise TrackioAPIError("max_points must be an integer or null")
    if max_points < 1:
        return 3000
    return min(max_points, _LOGS_BATCH_MAX_POINTS)


def _normalize_bool_param(value: Any, name: str) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off", ""}:
            return False
    raise TrackioAPIError(f"{name} must be a boolean")


def _enqueue_write(kind: str, payload: Any) -> None:
    _write_queue.append((kind, payload))
    _ensure_flush_thread()


def _ensure_flush_thread() -> None:
    global _flush_thread
    with _flush_lock:
        if _flush_thread is not None and _flush_thread.is_alive():
            return
        _flush_thread = threading.Thread(target=_flush_loop, daemon=True)
        _flush_thread.start()


def _flush_loop() -> None:
    retries = 0
    while _write_queue and retries < _MAX_RETRIES:
        kind, payload = _write_queue[0]
        try:
            if kind == "bulk_log":
                SQLiteStorage.bulk_log(**payload)
            elif kind == "bulk_log_system":
                SQLiteStorage.bulk_log_system(**payload)
            elif kind == "bulk_alert":
                SQLiteStorage.bulk_alert(**payload)
            _write_queue.popleft()
            retries = 0
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if "disk i/o error" in msg or "readonly" in msg:
                retries += 1
                logger.warning(
                    "write queue: flush failed (%s), retry %d/%d",
                    e,
                    retries,
                    _MAX_RETRIES,
                )
                time.sleep(min(_FLUSH_INTERVAL * retries, 15.0))
            else:
                logger.error("write queue: non-retryable error (%s), dropping entry", e)
                _write_queue.popleft()
                retries = 0
    if _write_queue:
        logger.error(
            "write queue: giving up after %d retries, %d entries dropped",
            _MAX_RETRIES,
            len(_write_queue),
        )
        _write_queue.clear()


write_token = os.environ.get("TRACKIO_WRITE_TOKEN") or secrets.token_urlsafe(32)

OAUTH_CALLBACK_PATH = "/login/callback"
OAUTH_START_PATH = "/oauth/hf/start"


def _hf_access_token(request: Request) -> str | None:
    session_id = None
    try:
        session_id = request.headers.get("x-trackio-oauth-session")
    except (AttributeError, TypeError):
        pass
    if session_id and session_id in _oauth_sessions:
        token, created = _oauth_sessions[session_id]
        if time.monotonic() - created <= _OAUTH_SESSION_TTL:
            return token
        del _oauth_sessions[session_id]
    cookie_header = ""
    try:
        cookie_header = request.headers.get("cookie", "")
    except (AttributeError, TypeError):
        pass
    if cookie_header:
        for cookie in cookie_header.split(";"):
            parts = cookie.strip().split("=", 1)
            if len(parts) == 2 and parts[0] == "trackio_hf_access_token":
                return parts[1] or None
    return None


def _authorization_bearer_token(request: Request) -> str | None:
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    if not auth:
        return None
    parts = auth.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _root_path(request: Request) -> str:
    return request.scope.get("root_path", "")


def _oauth_redirect_uri(request: Request) -> str:
    space_host = os.getenv("SPACE_HOST")
    if space_host:
        space_host = space_host.split(",")[0]
        return f"https://{space_host}{OAUTH_CALLBACK_PATH}"
    return str(request.base_url).rstrip("/") + OAUTH_CALLBACK_PATH


_OAUTH_STATE_TTL = 86400
_OAUTH_SESSION_TTL = 86400 * 30
_pending_oauth_states: dict[str, float] = {}
_oauth_sessions: dict[str, tuple[str, float]] = {}


def _evict_expired_oauth():
    now = time.monotonic()
    expired_states = [
        k for k, t in _pending_oauth_states.items() if now - t > _OAUTH_STATE_TTL
    ]
    for k in expired_states:
        del _pending_oauth_states[k]
    expired_sessions = [
        k for k, (_, t) in _oauth_sessions.items() if now - t > _OAUTH_SESSION_TTL
    ]
    for k in expired_sessions:
        del _oauth_sessions[k]


def oauth_hf_start(request: Request):
    client_id = os.getenv("OAUTH_CLIENT_ID")
    if not client_id:
        return RedirectResponse(url=f"{_root_path(request)}/", status_code=302)
    _evict_expired_oauth()
    state = secrets.token_urlsafe(32)
    _pending_oauth_states[state] = time.monotonic()
    redirect_uri = _oauth_redirect_uri(request)
    scope = os.getenv("OAUTH_SCOPES", "openid profile").strip()
    url = "https://huggingface.co/oauth/authorize?" + urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
            "state": state,
        }
    )
    return RedirectResponse(url=url, status_code=302)


def oauth_hf_callback(request: Request):
    client_id = os.getenv("OAUTH_CLIENT_ID")
    client_secret = os.getenv("OAUTH_CLIENT_SECRET")
    err = f"{_root_path(request)}/?oauth_error=1"
    if not client_id or not client_secret:
        return RedirectResponse(url=err, status_code=302)
    got_state = request.query_params.get("state")
    code = request.query_params.get("code")
    if not got_state or got_state not in _pending_oauth_states or not code:
        return RedirectResponse(url=err, status_code=302)
    state_created = _pending_oauth_states.pop(got_state)
    if time.monotonic() - state_created > _OAUTH_STATE_TTL:
        return RedirectResponse(url=err, status_code=302)
    redirect_uri = _oauth_redirect_uri(request)
    auth_b64 = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    try:
        with httpx2.Client() as client:
            token_resp = client.post(
                "https://huggingface.co/oauth/token",
                headers={"Authorization": f"Basic {auth_b64}"},
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": client_id,
                },
            )
            token_resp.raise_for_status()
        access_token = token_resp.json()["access_token"]
    except Exception:
        return RedirectResponse(url=err, status_code=302)
    session_id = secrets.token_urlsafe(32)
    _oauth_sessions[session_id] = (access_token, time.monotonic())
    _on_spaces = on_spaces()
    resp = RedirectResponse(
        url=f"{_root_path(request)}/?oauth_session={session_id}", status_code=302
    )
    resp.set_cookie(
        key="trackio_hf_access_token",
        value=access_token,
        httponly=True,
        samesite="none" if _on_spaces else "lax",
        max_age=86400 * 30,
        path="/",
        secure=_on_spaces,
    )
    return resp


def oauth_logout(request: Request):
    _on_spaces = on_spaces()
    resp = RedirectResponse(url=f"{_root_path(request)}/", status_code=302)
    resp.delete_cookie(
        "trackio_hf_access_token",
        path="/",
        samesite="none" if _on_spaces else "lax",
        secure=_on_spaces,
    )
    return resp


@lru_cache(maxsize=256)
def check_hf_token_has_write_access(hf_token: str | None) -> None:
    """
    Checks if the provided hf_token has write access to the space. If it does not
    have write access, a PermissionError is raised. Otherwise, the function returns None.

    The result is cached to avoid repeated Hub permission checks for the same token.
    """
    if on_spaces():
        if hf_token is None:
            raise PermissionError(
                "Expected a HF_TOKEN to be provided when logging to a Space"
            )
        space_token = os.getenv("HF_TOKEN")
        if space_token and hf_token == space_token:
            return
        owner_name = os.getenv("SPACE_AUTHOR_NAME")
        repo_name = os.getenv("SPACE_REPO_NAME")
        try:
            HfApi.auth_check(
                f"{owner_name}/{repo_name}",
                repo_type="space",
                token=hf_token,
                write=True,
            )
        except hf.errors.HfHubHTTPError as e:
            status_code = e.response.status_code if e.response is not None else None
            if status_code not in (401, 403, 404):
                raise
            raise PermissionError(
                "Expected the provided hf_token to provide write access to the space"
            ) from e


_oauth_write_cache: dict[str, tuple[bool, float]] = {}
_OAUTH_WRITE_CACHE_TTL = 300
_ORG_ROLES_WITH_WRITE_ACCESS = frozenset({"write", "admin"})


class OAuthTokenInvalidError(PermissionError):
    pass


def check_oauth_token_has_write_access(oauth_token: str | None) -> None:
    if not on_spaces():
        return
    if oauth_token is None:
        raise PermissionError(
            "Expected an oauth to be provided when logging to a Space"
        )
    now = time.monotonic()
    cached = _oauth_write_cache.get(oauth_token)
    if cached is not None:
        allowed, ts = cached
        if now - ts < _OAUTH_WRITE_CACHE_TTL:
            if not allowed:
                raise PermissionError(
                    "Expected the oauth token to be the user owner of the space, or be a member of the org owner of the space"
                )
            return
    try:
        who = HfApi.whoami(oauth_token, cache=True)
    except hf.errors.HfHubHTTPError as e:
        status_code = e.response.status_code if e.response is not None else None
        if status_code not in (401, 403):
            raise
        raise OAuthTokenInvalidError(
            "Your Hugging Face sign-in has expired or was revoked. Sign in with Hugging Face again."
        ) from e
    user_name = who["name"]
    owner_name = os.getenv("SPACE_AUTHOR_NAME")
    if user_name == owner_name:
        _oauth_write_cache[oauth_token] = (True, now)
        return
    for org in who["orgs"]:
        if (
            org.get("name") == owner_name
            and org.get("roleInOrg") in _ORG_ROLES_WITH_WRITE_ACCESS
        ):
            _oauth_write_cache[oauth_token] = (True, now)
            return
    _oauth_write_cache[oauth_token] = (False, now)
    raise PermissionError(
        "Expected the oauth token to be the user owner of the space, or be a member of the org owner of the space"
    )


def _provided_write_token(request: Request) -> str | None:
    hdr = request.headers.get("x-trackio-write-token")
    if hdr is not None:
        return hdr
    cookies = request.headers.get("cookie", "")
    if cookies:
        for cookie in cookies.split(";"):
            parts = cookie.strip().split("=", 1)
            if len(parts) == 2 and parts[0] == "trackio_write_token":
                return parts[1]
    if hasattr(request, "query_params") and request.query_params:
        return request.query_params.get("write_token")
    return None


def check_write_access(request: Request, token: str) -> bool:
    """
    Checks a write token from the request against the server's token. Tokens are
    compared as SHA-256 digests in constant time, so neither the content nor the
    length of the expected token leaks through timing.
    """
    provided = _provided_write_token(request)
    if not provided:
        return False
    return secrets.compare_digest(
        hashlib.sha256(provided.encode()).digest(),
        hashlib.sha256((token or "").encode()).digest(),
    )


def assert_can_write_metrics(request: Request, hf_token: str | None) -> None:
    if on_spaces():
        check_hf_token_has_write_access(hf_token)
    else:
        if check_write_access(request, write_token):
            return
        raise TrackioAPIError(
            "A write_token is required to log metrics or upload to this server. "
            "Use the write-access URL from trackio.show(), set TRACKIO_WRITE_TOKEN, "
            "or send header X-Trackio-Write-Token."
        )


def _space_write_auth(
    request: Request,
) -> tuple[str | None, dict[str, PermissionError]]:
    """
    Resolves which credential on the request grants write access to this Space.
    Credentials are tried in order: write_token, Authorization Bearer token,
    then Hugging Face sign-in. The write_token is checked first because it is
    verified locally, so a valid one grants access without any request to the
    Hub and keeps working when the Hub is unreachable. A credential without
    write access does not block a later one that has it, but a Hub check that
    fails for any other reason propagates and the request is rejected.

    Returns the name of the first credential that grants access (or None), and
    the PermissionError raised by each credential that was tried and failed.
    """
    errors: dict[str, PermissionError] = {}
    if check_write_access(request, write_token):
        return "write_token", errors
    bearer_token = _authorization_bearer_token(request)
    if bearer_token is not None:
        try:
            check_hf_token_has_write_access(bearer_token)
            return "hf_token", errors
        except PermissionError as e:
            errors["hf_token"] = e
    oauth_token = _hf_access_token(request)
    if oauth_token is not None:
        try:
            check_oauth_token_has_write_access(oauth_token)
            return "oauth", errors
        except PermissionError as e:
            errors["oauth"] = e
    return None, errors


def _assert_space_write_auth(request: Request, missing_message: str) -> None:
    auth, errors = _space_write_auth(request)
    if auth is not None:
        return
    for error in errors.values():
        raise TrackioAPIError(str(error)) from error
    raise TrackioAPIError(missing_message)


def assert_can_stage_upload(request: Request) -> None:
    if not on_spaces():
        if check_write_access(request, write_token):
            return
        raise TrackioAPIError(
            "A write_token is required to upload files to this server. "
            "Use the write-access URL from trackio.show(), set TRACKIO_WRITE_TOKEN, "
            "or send header X-Trackio-Write-Token."
        )
    _assert_space_write_auth(
        request,
        "Sign in with Hugging Face to upload files, or use a link that includes the write_token query parameter.",
    )


def assert_can_mutate_runs(request: Request) -> None:
    if not on_spaces():
        if check_write_access(request, write_token):
            return
        raise TrackioAPIError(
            "A write_token is required to delete or rename runs. "
            "Open the dashboard using the link that includes the write_token query parameter."
        )
    _assert_space_write_auth(
        request,
        "Sign in with Hugging Face to delete or rename runs. You need write access to this Space, "
        "pass a Hugging Face token with write access as an Authorization: Bearer header, "
        "or open the dashboard using a link that includes the write_token query parameter.",
    )


def get_run_mutation_status(request: Request) -> dict[str, Any]:
    if not on_spaces():
        if check_write_access(request, write_token):
            return {"spaces": False, "allowed": True, "auth": "local"}
        return {"spaces": False, "allowed": False, "auth": "none"}
    auth, errors = _space_write_auth(request)
    if auth is not None:
        return {"spaces": True, "allowed": True, "auth": auth}
    oauth_error = errors.get("oauth")
    if isinstance(oauth_error, OAuthTokenInvalidError):
        return {"spaces": True, "allowed": False, "auth": "oauth_invalid"}
    if oauth_error is not None:
        return {"spaces": True, "allowed": False, "auth": "oauth_insufficient"}
    return {"spaces": True, "allowed": False, "auth": "none"}


def upload_db_to_space(
    request: Request,
    project: str,
    uploaded_db: dict,
    hf_token: str | None,
) -> None:
    assert_can_write_metrics(request, hf_token)
    uploaded_path = consume_uploaded_temp_file(request, uploaded_db)
    try:
        db_project_path = SQLiteStorage.get_project_db_path(project)
        os.makedirs(os.path.dirname(db_project_path), exist_ok=True)
        shutil.copy(uploaded_path, db_project_path)
    finally:
        cleanup_uploaded_temp_file(uploaded_path)


def _bulk_upload(
    request: Request,
    uploads: list[Any],
    write: Callable[[Any, Path], None],
) -> None:
    """Consume every uploaded temp file, write each via `write`, then clean them
    all up. Consuming up front keeps cleanup in one place regardless of which
    write fails.
    """
    consumed: list[Path] = []
    try:
        for upload in uploads:
            consumed.append(
                consume_uploaded_temp_file(request, upload["uploaded_file"])
            )
        for upload, uploaded_path in zip(uploads, consumed):
            write(upload, uploaded_path)
    finally:
        for path in consumed:
            cleanup_uploaded_temp_file(path)


def _uploaded_file_media_basename(upload: UploadEntry, fallback: str) -> str:
    """Return the client-side Trackio media basename for a staged upload.

    Run media is serialized in metrics using the basename from the local
    Trackio media file. The server must store the uploaded bytes under that
    basename so `/file` lookups match the logged `file_path`.

    The name is client-supplied, so separators of either platform are stripped
    and relative components are rejected to keep the write inside `media_path`.
    """
    uploaded_file = upload.get("uploaded_file")
    raw_name = (
        uploaded_file.get("orig_name") if isinstance(uploaded_file, dict) else None
    )
    if not isinstance(raw_name, str) or not raw_name:
        return fallback

    name = PurePosixPath(raw_name.replace("\\", "/")).name
    if name in ("", ".", ".."):
        return fallback
    return name


def bulk_upload_media(
    request: Request,
    uploads: list[UploadEntry],
    hf_token: str | None,
) -> None:
    assert_can_write_metrics(request, hf_token)

    def _write(upload: UploadEntry, src: Path) -> None:
        try:
            media_path = get_project_media_path(
                project=upload["project"],
                run=upload["run"],
                step=upload["step"],
                relative_path=upload["relative_path"],
            )
            filename = (
                _uploaded_file_media_basename(upload, src.name)
                if upload["run"]
                else src.name
            )
            destination = utils.resolve_media_path(
                upload["project"],
                media_path.relative_to(utils.project_media_dir(upload["project"])),
                filename,
            )
            if destination.is_dir():
                raise ValueError("Media destination must not be a directory")
        except ValueError as e:
            raise TrackioAPIError(str(e)) from e
        shutil.copyfile(src, destination)
        shutil.copymode(src, destination)

    _bulk_upload(request, uploads, _write)


def check_artifact_blobs(
    request: Request,
    project: str,
    digests: list[str],
    hf_token: str | None = None,
) -> dict[str, list[str]]:
    assert_can_write_metrics(request, hf_token)
    project = _validate_project_name(project)
    validated = [_validate_sha256_digest(d) for d in digests]
    present = SQLiteStorage.list_artifact_blobs_present(project, validated)
    return {"present": [d for d in validated if d in present]}


def bulk_upload_artifact_blob(
    request: Request,
    project: str,
    uploads: list[ArtifactBlobUploadEntry],
    hf_token: str | None,
) -> None:
    assert_can_write_metrics(request, hf_token)
    project = _validate_project_name(project)

    def _write(upload: ArtifactBlobUploadEntry, src: Path) -> None:
        digest = _validate_sha256_digest(upload["digest"])
        target = cas.blob_path(project, digest)
        try:
            cas.stage_blob_from_file(src, digest, target)
        except ValueError as e:
            raise TrackioAPIError(str(e)) from e

    _bulk_upload(request, uploads, _write)


def artifact_log(
    request: Request,
    project: str,
    name: str,
    type: str,
    description: str | None,
    metadata: dict | None,
    manifest: list[dict],
    aliases: list[str] | None,
    run_name: str | None,
    run_id: str | None,
    hf_token: str | None,
    overwrite: bool = False,
) -> dict[str, Any]:
    assert_can_write_metrics(request, hf_token)
    project = _validate_project_name(project)
    try:
        cas.validate_artifact_name(name)
    except ValueError as err:
        raise TrackioAPIError(str(err)) from err
    if not isinstance(type, str) or not type:
        raise TrackioAPIError(f"Artifact type must be a non-empty string, got {type!r}")
    if not isinstance(overwrite, bool):
        raise TrackioAPIError(
            f"Artifact overwrite must be a boolean, got {overwrite!r}"
        )
    try:
        aliases = cas.validate_aliases(aliases)
    except ValueError as err:
        raise TrackioAPIError(str(err)) from err
    if not isinstance(manifest, list) or not manifest:
        raise TrackioAPIError("Artifact manifest must be a non-empty list of entries.")
    file_digests = []
    paths = []
    for e in manifest:
        if not isinstance(e, dict):
            raise TrackioAPIError(f"Invalid artifact manifest entry: {e!r}")
        try:
            paths.append(cas.validate_logical_path(e.get("path")))
        except ValueError as err:
            raise TrackioAPIError(str(err)) from err
        size = e.get("size")
        if not isinstance(size, int) or size < 0:
            raise TrackioAPIError(f"Artifact manifest entry has invalid size: {size!r}")
        if references.is_reference_entry(e):
            try:
                references.validate_reference_uri(e.get("ref"))
            except ValueError as err:
                raise TrackioAPIError(str(err)) from err
            digest = e.get("digest")
            if not isinstance(digest, str) or not digest:
                raise TrackioAPIError(
                    f"Artifact reference entry must carry a string digest, got {digest!r}"
                )
        else:
            file_digests.append(_validate_sha256_digest(e.get("digest")))
    try:
        cas.assert_manifest_paths_compatible(paths)
    except ValueError as err:
        raise TrackioAPIError(str(err)) from err
    present = SQLiteStorage.list_artifact_blobs_present(project, file_digests)
    missing = [d for d in file_digests if d not in present]
    if missing:
        preview = missing[:5]
        suffix = "..." if len(missing) > 5 else ""
        raise TrackioAPIError(
            f"Manifest references blobs not on server: {preview}{suffix}"
        )

    return SQLiteStorage.commit_artifact_version(
        project=project,
        name=name,
        type=type,
        description=description,
        manifest=cast(Manifest, manifest),
        metadata=metadata,
        aliases=aliases,
        run_name=run_name,
        run_id=run_id,
        overwrite=overwrite,
    )


def get_artifact_manifest(
    project: str,
    name: str,
    spec: str | None,
) -> dict | None:
    project = _validate_project_name(project)
    return SQLiteStorage.get_artifact_manifest(project, name, spec)


def get_artifacts(project: str) -> list[dict]:
    project = _validate_project_name(project)
    return SQLiteStorage.get_artifacts(project)


def list_artifacts(project: str) -> list[dict]:
    project = _validate_project_name(project)
    return SQLiteStorage.list_artifacts(project)


def get_run_artifacts(
    project: str,
    run: str | None = None,
    run_id: str | None = None,
) -> dict[str, list[dict]]:
    project = _validate_project_name(project)
    return SQLiteStorage.get_run_artifacts(project, run_name=run, run_id=run_id)


def get_run_artifact_counts(project: str) -> list[dict]:
    project = _validate_project_name(project)
    return SQLiteStorage.get_run_artifact_counts(project)


def get_artifact_consumers(project: str, version_id: int) -> list[dict]:
    project = _validate_project_name(project)
    return SQLiteStorage.get_artifact_consumers(project, version_id)


def get_artifact_lineage(project: str, version_id: int) -> dict:
    project = _validate_project_name(project)
    return SQLiteStorage.get_artifact_lineage(project, version_id)


def log_artifact_use(
    request: Request,
    project: str,
    version_id: int,
    run_name: str | None,
    run_id: str | None,
    hf_token: str | None,
) -> None:
    assert_can_write_metrics(request, hf_token)
    project = _validate_project_name(project)
    SQLiteStorage.insert_run_artifact_link(
        project=project,
        run_name=run_name,
        run_id=run_id,
        version_id=version_id,
        direction="input",
    )


def log(
    request: Request,
    project: str,
    run: str,
    metrics: dict[str, Any],
    step: int | None,
    hf_token: str | None,
    run_id: str | None = None,
) -> None:
    assert_can_write_metrics(request, hf_token)
    SQLiteStorage.log(
        project=project, run=run, run_id=run_id, metrics=metrics, step=step
    )


def bulk_log(
    request: Request,
    logs: list[LogEntry],
    hf_token: str | None,
) -> None:
    assert_can_write_metrics(request, hf_token)

    logs_by_run: dict[tuple[str, str, str | None], _MetricBatch] = {}
    for log_entry in logs:
        key = (log_entry["project"], log_entry["run"], log_entry.get("run_id"))
        if key not in logs_by_run:
            logs_by_run[key] = {
                "metrics": [],
                "steps": [],
                "log_ids": [],
                "config": None,
            }
        logs_by_run[key]["metrics"].append(log_entry["metrics"])
        logs_by_run[key]["steps"].append(log_entry.get("step"))
        logs_by_run[key]["log_ids"].append(log_entry.get("log_id"))
        if log_entry.get("config") and logs_by_run[key]["config"] is None:
            logs_by_run[key]["config"] = log_entry["config"]

    for (project, run, run_id), data in logs_by_run.items():
        has_log_ids = any(lid is not None for lid in data["log_ids"])
        payload = _BulkLogPayload(
            project=project,
            run=run,
            run_id=run_id,
            metrics_list=data["metrics"],
            steps=data["steps"],
            config=data["config"],
            log_ids=data["log_ids"] if has_log_ids else None,
        )
        try:
            SQLiteStorage.bulk_log(**payload)
        except sqlite3.OperationalError:
            _enqueue_write("bulk_log", payload)


def bulk_log_system(
    request: Request,
    logs: list[SystemLogEntry],
    hf_token: str | None,
) -> None:
    assert_can_write_metrics(request, hf_token)

    logs_by_run: dict[tuple[str, str, str | None], _SystemMetricBatch] = {}
    for log_entry in logs:
        key = (log_entry["project"], log_entry["run"], log_entry.get("run_id"))
        if key not in logs_by_run:
            logs_by_run[key] = {"metrics": [], "timestamps": [], "log_ids": []}
        logs_by_run[key]["metrics"].append(log_entry["metrics"])
        logs_by_run[key]["timestamps"].append(log_entry.get("timestamp"))
        logs_by_run[key]["log_ids"].append(log_entry.get("log_id"))

    for (project, run, run_id), data in logs_by_run.items():
        has_log_ids = any(lid is not None for lid in data["log_ids"])
        payload = _BulkLogSystemPayload(
            project=project,
            run=run,
            run_id=run_id,
            metrics_list=data["metrics"],
            timestamps=data["timestamps"],
            log_ids=data["log_ids"] if has_log_ids else None,
        )
        try:
            SQLiteStorage.bulk_log_system(**payload)
        except sqlite3.OperationalError:
            _enqueue_write("bulk_log_system", payload)


def bulk_alert(
    request: Request,
    alerts: list[AlertEntry],
    hf_token: str | None,
) -> None:
    assert_can_write_metrics(request, hf_token)

    alerts_by_run: dict[tuple[str, str, str | None], _AlertBatch] = {}
    for entry in alerts:
        key = (entry["project"], entry["run"], entry.get("run_id"))
        if key not in alerts_by_run:
            alerts_by_run[key] = {
                "titles": [],
                "texts": [],
                "levels": [],
                "steps": [],
                "timestamps": [],
                "alert_ids": [],
            }
        alerts_by_run[key]["titles"].append(entry["title"])
        alerts_by_run[key]["texts"].append(entry.get("text"))
        alerts_by_run[key]["levels"].append(entry["level"])
        alerts_by_run[key]["steps"].append(entry.get("step"))
        alerts_by_run[key]["timestamps"].append(entry.get("timestamp"))
        alerts_by_run[key]["alert_ids"].append(entry.get("alert_id"))

    for (project, run, run_id), data in alerts_by_run.items():
        has_alert_ids = any(aid is not None for aid in data["alert_ids"])
        payload = _BulkAlertPayload(
            project=project,
            run=run,
            run_id=run_id,
            titles=data["titles"],
            texts=data["texts"],
            levels=data["levels"],
            steps=data["steps"],
            timestamps=data["timestamps"],
            alert_ids=data["alert_ids"] if has_alert_ids else None,
        )
        try:
            SQLiteStorage.bulk_alert(**payload)
        except sqlite3.OperationalError:
            _enqueue_write("bulk_alert", payload)


def get_alerts(
    project: str,
    run: str | None = None,
    run_id: str | None = None,
    level: str | None = None,
    since: str | None = None,
) -> list[dict[str, Any]]:
    return SQLiteStorage.get_alerts(
        project, run_name=run, run_id=run_id, level=level, since=since
    )


def get_metric_values(
    project: str,
    run: str | None,
    metric_name: str,
    step: int | None = None,
    around_step: int | None = None,
    at_time: str | None = None,
    window: int | None = None,
    run_id: str | None = None,
    max_points: int | None = None,
) -> list[dict[str, Any]]:
    return SQLiteStorage.get_metric_values(
        project,
        run,
        metric_name,
        step=step,
        around_step=around_step,
        at_time=at_time,
        window=window,
        run_id=run_id,
        max_points=max_points,
    )


def get_runs_for_project(project: str) -> list[dict[str, Any]]:
    return SQLiteStorage.get_run_records(project)


def get_run_configs(project: str) -> dict[str, Any]:
    return SQLiteStorage.get_all_run_configs(project)


def get_metrics_for_run(
    project: str, run: str | None = None, run_id: str | None = None
) -> list[str]:
    return SQLiteStorage.get_all_metrics_for_run(project, run, run_id=run_id)


def filter_metrics_by_regex(metrics: list[str], filter_pattern: str) -> list[str]:
    if not filter_pattern.strip():
        return metrics
    try:
        pattern = re.compile(filter_pattern, re.IGNORECASE)
        return [metric for metric in metrics if pattern.search(metric)]
    except re.error:
        return [
            metric for metric in metrics if filter_pattern.lower() in metric.lower()
        ]


def get_all_projects() -> list[str]:
    return SQLiteStorage.get_projects()


def get_project_summary(project: str) -> dict[str, Any]:
    runs = SQLiteStorage.get_run_records(project)
    if not runs:
        return {"project": project, "num_runs": 0, "runs": [], "last_activity": None}

    last_steps = SQLiteStorage.get_max_steps_for_runs(project)

    return {
        "project": project,
        "num_runs": len(runs),
        "runs": runs,
        "last_activity": max(last_steps.values()) if last_steps else None,
    }


def get_run_summary(
    project: str, run: str | None = None, run_id: str | None = None
) -> dict[str, Any]:
    if run_id is not None:
        record = next(
            (
                record
                for record in SQLiteStorage.get_run_records(project)
                if record["id"] == run_id
            ),
            None,
        )
        if record is not None:
            run = record["name"]

    num_logs = SQLiteStorage.get_log_count(project, run, run_id=run_id)
    if num_logs == 0:
        return {
            "project": project,
            "run": run,
            "run_id": run_id,
            "num_logs": 0,
            "metrics": [],
            "config": None,
            "last_step": None,
        }

    metrics = SQLiteStorage.get_all_metrics_for_run(project, run, run_id=run_id)
    config = SQLiteStorage.get_run_config(project, run, run_id=run_id)
    last_step = SQLiteStorage.get_last_step(project, run, run_id=run_id)

    return {
        "project": project,
        "run": run,
        "run_id": run_id,
        "num_logs": num_logs,
        "metrics": metrics,
        "config": config,
        "last_step": last_step,
    }


def get_console_output(
    project: str,
    run: str | None = None,
    run_id: str | None = None,
    max_chars: int | None = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    records = SQLiteStorage.get_run_records(project)
    record = next(
        (
            record
            for record in reversed(records)
            if (record["id"] == run_id if run_id is not None else record["name"] == run)
        ),
        None,
    )
    if record is not None:
        run, run_id = record["name"], record["id"]
    if not run:
        return {"enabled": False, "text": "", "truncated": False}
    return read_console_output(project, run, run_id, max_chars=max_chars)


def get_system_metrics_for_run(
    project: str, run: str | None = None, run_id: str | None = None
) -> list[str]:
    return SQLiteStorage.get_all_system_metrics_for_run(project, run, run_id=run_id)


def get_system_logs(
    project: str, run: str | None = None, run_id: str | None = None
) -> list[dict[str, Any]]:
    return SQLiteStorage.get_system_logs(project, run, run_id=run_id, max_points=3000)


def get_system_logs_batch(
    project: str,
    runs: list[dict[str, Any]],
    max_points: int | None = 3000,
) -> list[dict[str, Any]]:
    runs_clean = _normalize_logs_batch_runs(runs)
    mp = _normalize_logs_batch_max_points(max_points)
    return SQLiteStorage.get_system_logs_batch(project, runs_clean, max_points=mp)


def get_snapshot(
    project: str,
    run: str | None = None,
    run_id: str | None = None,
    step: int | None = None,
    around_step: int | None = None,
    at_time: str | None = None,
    window: int | None = None,
) -> dict[str, Any]:
    return SQLiteStorage.get_snapshot(
        project,
        run,
        run_id=run_id,
        step=step,
        around_step=around_step,
        at_time=at_time,
        window=window,
    )


def get_logs(
    project: str,
    run: str | None = None,
    run_id: str | None = None,
    scalar_only: bool = False,
) -> list[dict[str, Any]]:
    return SQLiteStorage.get_logs(
        project,
        run,
        max_points=3000,
        run_id=run_id,
        scalar_only=_normalize_bool_param(scalar_only, "scalar_only"),
    )


def get_logs_batch(
    project: str,
    runs: list[dict[str, Any]],
    max_points: int | None = 3000,
    scalar_only: bool = False,
) -> list[dict[str, Any]]:
    runs_clean = _normalize_logs_batch_runs(runs)
    mp = _normalize_logs_batch_max_points(max_points)
    return SQLiteStorage.get_logs_batch(
        project,
        runs_clean,
        max_points=mp,
        scalar_only=_normalize_bool_param(scalar_only, "scalar_only"),
    )


_ALLOWED_TRACE_SORTS = {
    "request_time_desc",
    "request_time_asc",
    "step_asc",
    "step_desc",
}


def get_traces(
    project: str,
    run: str | None = None,
    run_id: str | None = None,
    search: str | None = None,
    sort: str | None = None,
    limit: int | None = None,
    offset: int | None = 0,
    step: int | None = None,
) -> list[dict[str, Any]]:
    try:
        normalized_offset = max(0, int(offset)) if offset is not None else 0
    except (TypeError, ValueError):
        normalized_offset = 0
    normalized_limit: int | None
    if limit is None:
        normalized_limit = None
    else:
        try:
            normalized_limit = max(0, int(limit))
        except (TypeError, ValueError):
            normalized_limit = None
    normalized_step: int | None
    if step is None:
        normalized_step = None
    else:
        try:
            normalized_step = int(step)
        except (TypeError, ValueError):
            normalized_step = None
    normalized_sort = sort if sort in _ALLOWED_TRACE_SORTS else None
    return SQLiteStorage.get_traces(
        project,
        run,
        search=search,
        sort=normalized_sort,
        limit=normalized_limit,
        offset=normalized_offset,
        run_id=run_id,
        step=normalized_step,
    )


def get_trace_steps(
    project: str,
    run: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    return SQLiteStorage.get_trace_steps(project, run, run_id=run_id)


def query_project(project: str, query: str) -> dict[str, Any]:
    return SQLiteStorage.query_project(project, query)


def get_settings() -> dict[str, Any]:
    return {
        "logo_urls": utils.get_logo_urls(),
        "color_palette": utils.get_color_palette(),
        "plot_order": [
            item.strip()
            for item in os.environ.get("TRACKIO_PLOT_ORDER", "").split(",")
            if item.strip()
        ],
        "table_truncate_length": int(
            os.environ.get("TRACKIO_TABLE_TRUNCATE_LENGTH", "250")
        ),
        "media_dir": str(utils.MEDIA_DIR),
        "space_id": os.getenv("SPACE_ID"),
    }


def _registry_read_token(request: Request) -> str | bool | None:
    """Credential used for read-only registry bucket access.

    A Space uses the signed-in viewer's OAuth token. A self-hosted dashboard
    only uses its saved token for viewers with the write-access cookie, so a
    public read-only URL cannot expose buckets through a server credential.
    """
    if on_spaces():
        return _hf_access_token(request) or False
    if check_write_access(request, write_token):
        return hf.utils.get_token() or False
    return False


def _get_registry_buckets(request: Request) -> dict[str, Any]:
    token = _registry_read_token(request)
    default_bucket_id = utils.resolve_registry_bucket_id(None)
    bucket_ids = {default_bucket_id} if default_bucket_id else set()
    if token:
        try:
            who = HfApi.whoami(token=token)
            namespaces = [
                "me",
                *(
                    org["name"] if isinstance(org, dict) else org
                    for org in who.get("orgs", [])
                ),
            ]
            for namespace in namespaces:
                for bucket in HfApi.list_buckets(namespace=namespace, token=token):
                    bucket_ids.add(bucket.id)
        except Exception as e:
            logger.info("could not list registry buckets: %s", e)
    return {
        "buckets": sorted(bucket_ids),
        "default_bucket_id": default_bucket_id,
    }


async def get_registry_buckets(request: Request) -> dict[str, Any]:
    """List bucket choices available to the current dashboard viewer."""
    return await asyncio.to_thread(_get_registry_buckets, request)


def get_registries(
    bucket_id: str | None = None, *, request: Request
) -> list[dict[str, Any]]:
    """List registries stored locally or in ``bucket_id``."""
    if bucket_id is None:
        return RegistryStorage.list_registries()
    return BucketRegistryStorage(
        bucket_id, token=_registry_read_token(request)
    ).list_registries()


def get_registry_details(
    registry: str, bucket_id: str | None = None, *, request: Request
) -> dict[str, Any]:
    """Return one registry, its collections, and its audit history."""
    try:
        registry = validate_registry_name(registry)
    except ValueError as e:
        raise TrackioAPIError(str(e)) from e
    storage = (
        RegistryStorage
        if bucket_id is None
        else BucketRegistryStorage(bucket_id, token=_registry_read_token(request))
    )
    record = storage.get_registry(registry)
    if record is None:
        where = " locally" if bucket_id is None else f" in bucket {bucket_id!r}"
        raise TrackioAPIError(f"Registry {registry!r} does not exist{where}.")
    return {
        **record,
        "bucket_id": bucket_id,
        "collections": storage.list_collections(registry),
        "events": storage.get_events(registry),
    }


def get_project_files(project: str) -> list[dict[str, Any]]:
    files_dir = utils.project_media_dir(project) / "files"
    if not files_dir.exists():
        return []
    results = []
    for file_path in sorted(files_dir.rglob("*")):
        if file_path.is_file():
            relative = file_path.relative_to(files_dir)
            results.append(
                {
                    "name": str(relative),
                    "path": str(file_path),
                    "size": file_path.stat().st_size,
                }
            )
    return results


def _project_has_files(project: str) -> bool:
    files_dir = utils.project_media_dir(project) / "files"
    if not files_dir.exists():
        return False
    for entry in files_dir.rglob("*"):
        if entry.is_file():
            return True
    return False


def get_tab_availability(project: str) -> dict[str, bool]:
    flags = SQLiteStorage.get_tab_availability_flags(project)
    return {
        "metrics": flags["metrics"],
        "system": flags["system"],
        "traces": flags["traces"],
        "media": flags["media"],
        "reports": flags["reports"] or flags["alerts"],
        "files": _project_has_files(project),
        "artifacts": flags["artifacts"],
    }


def delete_run(
    request: Request,
    project: str,
    run: str | None = None,
    run_id: str | None = None,
) -> bool:
    assert_can_mutate_runs(request)
    return SQLiteStorage.delete_run(project, run, run_id=run_id)


def rename_run(
    request: Request,
    project: str,
    old_name: str,
    new_name: str,
    run_id: str | None = None,
) -> bool:
    assert_can_mutate_runs(request)
    SQLiteStorage.rename_run(project, old_name, new_name, run_id=run_id)
    return True


def assert_can_force_sync(request: Request, hf_token: str | None) -> None:
    if not on_spaces():
        if check_write_access(request, write_token):
            return
        raise TrackioAPIError(
            "A write_token is required to trigger a sync on this server. "
            "Use the write-access URL from trackio.show(), set TRACKIO_WRITE_TOKEN, "
            "or send header X-Trackio-Write-Token."
        )
    if hf_token:
        try:
            check_hf_token_has_write_access(hf_token)
        except PermissionError as e:
            raise TrackioAPIError(str(e)) from e
        return
    oauth_token = _hf_access_token(request)
    if oauth_token is not None:
        try:
            check_oauth_token_has_write_access(oauth_token)
        except PermissionError as e:
            raise TrackioAPIError(str(e)) from e
        return
    if check_write_access(request, write_token):
        return
    raise TrackioAPIError(
        "Write access to this Space is required to trigger a sync. Pass a Hugging "
        "Face token with write access, or sign in with Hugging Face."
    )


def force_sync(request: Request, hf_token: str | None = None) -> bool:
    assert_can_force_sync(request, hf_token)
    return run_force_sync()


def run_force_sync() -> bool:
    try:
        import_inbox_once()
    except Exception as e:
        logger.warning("inbox fragment import during force_sync failed: %s", e)
    if os.environ.get("TRACKIO_BUCKET_ID"):
        return True
    SQLiteStorage._ensure_hub_loaded()
    SQLiteStorage.export_to_parquet()
    scheduler = SQLiteStorage.get_scheduler()
    scheduler.trigger().result()
    return True


CSS = ""
HEAD = ""


WRITE_APIS = frozenset(
    {
        "upload_db_to_space",
        "bulk_upload_media",
        "bulk_upload_artifact_blob",
        "artifact_log",
        "log_artifact_use",
        "log",
        "bulk_log",
        "bulk_log_system",
        "bulk_alert",
        "delete_run",
        "rename_run",
        "force_sync",
    }
)


def _api_registry() -> dict[str, Any]:
    return {
        "get_run_mutation_status": get_run_mutation_status,
        "upload_db_to_space": upload_db_to_space,
        "bulk_upload_media": bulk_upload_media,
        "check_artifact_blobs": check_artifact_blobs,
        "bulk_upload_artifact_blob": bulk_upload_artifact_blob,
        "artifact_log": artifact_log,
        "get_artifact_manifest": get_artifact_manifest,
        "get_artifacts": get_artifacts,
        "list_artifacts": list_artifacts,
        "get_run_artifacts": get_run_artifacts,
        "get_run_artifact_counts": get_run_artifact_counts,
        "get_artifact_consumers": get_artifact_consumers,
        "get_artifact_lineage": get_artifact_lineage,
        "log_artifact_use": log_artifact_use,
        "log": log,
        "bulk_log": bulk_log,
        "bulk_log_system": bulk_log_system,
        "bulk_alert": bulk_alert,
        "get_alerts": get_alerts,
        "get_metric_values": get_metric_values,
        "get_runs_for_project": get_runs_for_project,
        "get_run_configs": get_run_configs,
        "get_metrics_for_run": get_metrics_for_run,
        "get_all_projects": get_all_projects,
        "get_project_summary": get_project_summary,
        "get_run_summary": get_run_summary,
        "get_console_output": get_console_output,
        "get_system_metrics_for_run": get_system_metrics_for_run,
        "get_system_logs": get_system_logs,
        "get_system_logs_batch": get_system_logs_batch,
        "get_snapshot": get_snapshot,
        "get_logs": get_logs,
        "get_logs_batch": get_logs_batch,
        "get_traces": get_traces,
        "get_trace_steps": get_trace_steps,
        "query_project": query_project,
        "get_settings": get_settings,
        "get_registry_buckets": get_registry_buckets,
        "get_registries": get_registries,
        "get_registry_details": get_registry_details,
        "get_project_files": get_project_files,
        "get_tab_availability": get_tab_availability,
        "delete_run": delete_run,
        "rename_run": rename_run,
        "force_sync": force_sync,
    }


class TrackioDashboardApp:
    def __init__(self, starlette_app, uvicorn_server: Any, write_token: str) -> None:
        self.app = starlette_app
        self._uvicorn_server = uvicorn_server
        self.write_token = write_token

    def close(self, verbose: bool = True) -> None:
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True


def build_starlette_app_only(
    mcp_server: bool = False,
    frontend_dir: str | None = None,
) -> tuple[Any, str]:
    oauth_routes = [
        Route(OAUTH_START_PATH, oauth_hf_start, methods=["GET"]),
        Route(OAUTH_CALLBACK_PATH, oauth_hf_callback, methods=["GET"]),
        Route("/oauth/logout", oauth_logout, methods=["GET"]),
    ]
    mcp_lifespan = None
    mcp_routes: list[Any] = []
    mcp_enabled = False
    if mcp_server:
        try:
            from trackio.mcp_setup import create_mcp_integration  # noqa: PLC0415

            mcp_routes, mcp_lifespan = create_mcp_integration()
            mcp_enabled = True
        except ImportError:
            warnings.warn(
                "MCP support requested, but the optional `mcp` package is not installed. "
                "Install `trackio[mcp]` to expose `/mcp`.",
                UserWarning,
                stacklevel=2,
            )
    starlette_app = create_trackio_starlette_app(
        oauth_routes,
        _api_registry(),
        extra_routes=mcp_routes,
        write_apis=WRITE_APIS,
        mcp_lifespan=mcp_lifespan,
        mcp_enabled=mcp_enabled,
        allowed_file_roots=[
            utils.MEDIA_DIR,
            utils.TRACKIO_LOGO_DIR,
        ],
        upload_authorizer=assert_can_stage_upload,
    )
    from trackio.compression import CompressionMiddleware  # noqa: PLC0415
    from trackio.frontend_config import resolve_frontend_dir  # noqa: PLC0415
    from trackio.frontend_server import mount_frontend  # noqa: PLC0415

    resolved_frontend = resolve_frontend_dir(frontend_dir)
    mount_frontend(starlette_app, frontend_dir=resolved_frontend.path)
    starlette_app.add_middleware(CompressionMiddleware)
    SQLiteStorage.migrate_all_projects()
    start_inbox_poller()
    return starlette_app, write_token


def make_trackio_server(
    mcp_server: bool = False,
    frontend_dir: str | None = None,
) -> TrackioDashboardApp:
    app, wt = build_starlette_app_only(
        mcp_server=mcp_server,
        frontend_dir=frontend_dir,
    )
    return TrackioDashboardApp(app, None, wt)
