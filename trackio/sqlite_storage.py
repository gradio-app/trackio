import atexit
import hashlib
import json as json_mod
import os
import shutil
import sqlite3
import sys
import time
import uuid
from array import array
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import chain
from operator import itemgetter
from pathlib import Path
from threading import Lock, local
from typing import Any, cast

try:
    import fcntl
except ImportError:
    fcntl = None

if sys.platform == "win32":
    import msvcrt as _msvcrt
else:
    _msvcrt = None

import huggingface_hub as hf
import orjson

from trackio import cas, references
from trackio.commit_scheduler import CommitScheduler
from trackio.dummy_commit_scheduler import DummyCommitScheduler
from trackio.typehints import (
    ARTIFACT_BLOB_UPLOAD_KIND,
    MEDIA_UPLOAD_KIND,
    Manifest,
    ManifestEntry,
    Sha256Digest,
)
from trackio.utils import (
    REGISTRY_PROJECT_PREFIX,
    TRACKIO_DIR,
    _emit_nonfatal_warning,
    canonical_project_name,
    deserialize_values,
    get_color_palette,
    on_spaces,
    project_media_dir,
    project_trace_sessions_dir,
    resolve_media_path,
    serialize_values,
    warn_dataset_persistence_deprecated,
)

DB_EXT = ".db"

_JOURNAL_MODE_WHITELIST = frozenset(
    {"wal", "delete", "truncate", "persist", "memory", "off"}
)
_SYNCHRONOUS_WHITELIST = frozenset({"off", "normal", "full", "extra"})
_LOCKING_MODE_WHITELIST = frozenset({"normal", "exclusive"})
_TEMP_STORE_WHITELIST = frozenset({"default", "file", "memory"})
_READ_ONLY_QUERY_PREFIXES = ("select", "with", "pragma")
_QUERY_MAX_ROWS = 10_000
# Rows within ±window seconds of an ISO timestamp. SQLite applies the offsets
# on its integer-millisecond clock, so rows exactly at either edge are kept. The
# date() bounds are a coarse prefilter that lets idx_metrics_run_timestamp narrow
# the scan: an ISO timestamp inside the window starts with a date at most one day
# from the window's UTC dates, whatever UTC offset it was written with.
_AT_TIME_WINDOW_SQL = (
    " AND timestamp >= date(?, ?, '-1 days')"
    " AND timestamp < date(?, ?, '+2 days')"
    " AND julianday(timestamp) >= julianday(?, ?)"
    " AND julianday(timestamp) <= julianday(?, ?)"
)
_MAX_LINEAGE_NODES = 1000
_MAX_LINEAGE_EDGES = 5000
_MAX_LINEAGE_LINK_ROWS = 10_000
_SQL_IN_CHUNK = 500
_READ_ONLY_PRAGMAS = frozenset(
    {"table_info", "table_xinfo", "index_list", "index_info", "index_xinfo"}
)
_READ_ONLY_VALUE_PRAGMAS = frozenset({"user_version"})
SEARCHABLE_SPAN_FIELDS = ("id", "name", "kind", "model", "status", "error", "metadata")
TRACE_PAYLOAD_TYPE = "trackio.trace"


def _at_time_window_params(at_time: str, window: int | float) -> list[str]:
    seconds = int(window)
    start, end = f"{-seconds:+d} seconds", f"{seconds:+d} seconds"
    return [at_time, start, at_time, end, at_time, start, at_time, end]


def _env_pragma_choice(name: str, whitelist: frozenset[str]) -> str | None:
    value = os.environ.get(name, "").strip().lower()
    if value in whitelist:
        return value.upper()
    return None


def _env_pragma_int(name: str) -> int | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _configure_sqlite_pragmas(conn: sqlite3.Connection) -> None:
    override = os.environ.get("TRACKIO_SQLITE_JOURNAL_MODE", "").strip().lower()
    if override in _JOURNAL_MODE_WHITELIST:
        journal = override.upper()
    elif on_spaces():
        journal = "DELETE"
    else:
        journal = "WAL"
    conn.execute(f"PRAGMA journal_mode = {journal}")
    synchronous = (
        _env_pragma_choice("TRACKIO_SQLITE_SYNCHRONOUS", _SYNCHRONOUS_WHITELIST)
        or "NORMAL"
    )
    conn.execute(f"PRAGMA synchronous = {synchronous}")
    temp_store = (
        _env_pragma_choice("TRACKIO_SQLITE_TEMP_STORE", _TEMP_STORE_WHITELIST)
        or "MEMORY"
    )
    conn.execute(f"PRAGMA temp_store = {temp_store}")
    conn.execute("PRAGMA cache_size = -20000")
    mmap_size = _env_pragma_int("TRACKIO_SQLITE_MMAP_SIZE")
    conn.execute(f"PRAGMA mmap_size = {0 if mmap_size is None else mmap_size}")
    locking_mode = _env_pragma_choice(
        "TRACKIO_SQLITE_LOCKING_MODE", _LOCKING_MODE_WHITELIST
    )
    if locking_mode is not None:
        conn.execute(f"PRAGMA locking_mode = {locking_mode}")
    elif on_spaces():
        conn.execute("PRAGMA locking_mode = EXCLUSIVE")


_persistent_connections: dict[str, sqlite3.Connection] = {}
_persistent_lock = Lock()
_db_access_locks: dict[str, Lock] = {}


def _get_db_access_lock(db_path: Path) -> Lock:
    key = str(db_path)
    with _persistent_lock:
        if key not in _db_access_locks:
            _db_access_locks[key] = Lock()
        return _db_access_locks[key]


def _get_or_create_persistent_conn(
    db_path: Path, timeout: float = 30.0
) -> sqlite3.Connection:
    key = str(db_path)
    with _persistent_lock:
        conn = _persistent_connections.get(key)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.Error:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                _persistent_connections.pop(key, None)
        conn = sqlite3.connect(str(db_path), timeout=timeout, check_same_thread=False)
        _configure_sqlite_pragmas(conn)
        conn.execute("SELECT 1")
        _persistent_connections[key] = conn
        return conn


def _close_all_persistent_connections() -> None:
    with _persistent_lock:
        for conn in _persistent_connections.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass
        _persistent_connections.clear()


atexit.register(_close_all_persistent_connections)


class ProcessLock:
    """Lock used to coordinate database access.

    Normally uses file-based locking for cross-process coordination. When running
    on a bucket-mounted filesystem where file locks are unreliable,
    falls back to an in-memory threading Lock (single-process only)."""

    _thread_locks: dict[str, Lock] = {}
    _meta_lock = Lock()

    def __init__(self, lockfile_path: Path):
        self.lockfile_path = lockfile_path
        self.lockfile = None
        self._use_thread_lock = on_spaces()
        if self._use_thread_lock:
            key = str(lockfile_path)
            with ProcessLock._meta_lock:
                if key not in ProcessLock._thread_locks:
                    ProcessLock._thread_locks[key] = Lock()
                self._thread_lock = ProcessLock._thread_locks[key]

    def __enter__(self):
        if self._use_thread_lock:
            self._thread_lock.acquire()
            return self
        if fcntl is None and _msvcrt is None:
            return self
        self.lockfile_path.parent.mkdir(parents=True, exist_ok=True)
        self.lockfile = open(self.lockfile_path, "w")

        max_retries = 100
        for attempt in range(max_retries):
            try:
                if fcntl is not None:
                    fcntl.flock(self.lockfile.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif _msvcrt is not None:
                    _msvcrt.locking(self.lockfile.fileno(), _msvcrt.LK_NBLCK, 1)
                return self
            except (IOError, OSError):
                if attempt < max_retries - 1:
                    time.sleep(0.1)
                else:
                    raise IOError("Could not acquire database lock after 10 seconds")

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._use_thread_lock:
            self._thread_lock.release()
            return
        if self.lockfile:
            try:
                if fcntl is not None:
                    fcntl.flock(self.lockfile.fileno(), fcntl.LOCK_UN)
                elif _msvcrt is not None:
                    _msvcrt.locking(self.lockfile.fileno(), _msvcrt.LK_UNLCK, 1)
            except (IOError, OSError):
                pass
            self.lockfile.close()


_LOGS_READ_CACHE: dict[
    tuple[Any, ...], tuple[tuple[int, int], list[dict[str, Any]]]
] = {}
_LOGS_READ_CACHE_LOCK = Lock()
_DB_WRITE_GENERATIONS: dict[str, int] = {}
_LOGS_READ_CACHE_MAX_KEYS = 512
_LOGS_READ_CACHE_MAX_ROWS_PER_ENTRY = 4000
_METRIC_BUDGET_REFINEMENT_PASSES = 4
_METRIC_ROW_FETCH_CHUNK_SIZE = 500
_METRIC_ROW_ID = itemgetter("id")


def _spaces_logs_read_cache_enabled() -> bool:
    if not on_spaces():
        return False
    v = os.environ.get("TRACKIO_DISABLE_LOGS_CACHE", "").strip().lower()
    return v not in ("1", "true", "yes")


def _sqlite_db_invalidation_mtime_ns(db_path: Path) -> int | None:
    try:
        m = db_path.stat().st_mtime_ns
    except OSError:
        return None
    wal_path = db_path.with_name(db_path.name + "-wal")
    if wal_path.is_file():
        try:
            m = max(m, wal_path.stat().st_mtime_ns)
        except OSError:
            pass
    return m


def _bump_db_write_generation(db_path: Path) -> None:
    key = str(db_path)
    with _LOGS_READ_CACHE_LOCK:
        _DB_WRITE_GENERATIONS[key] = _DB_WRITE_GENERATIONS.get(key, 0) + 1


def _logs_read_cache_token(db_path: Path) -> tuple[int, int] | None:
    mtime_ns = _sqlite_db_invalidation_mtime_ns(db_path)
    if mtime_ns is None:
        return None
    with _LOGS_READ_CACHE_LOCK:
        return mtime_ns, _DB_WRITE_GENERATIONS.get(str(db_path), 0)


def _logs_read_cache_key(
    project: str,
    run: str | None,
    run_id: str | None,
    max_points: int | None,
    *,
    scalar_only: bool = False,
) -> tuple[Any, ...]:
    return (
        project,
        run or "",
        run_id or "",
        max_points if max_points is not None else -1,
        bool(scalar_only),
    )


def _logs_read_cache_get(
    db_path: Path, key: tuple[Any, ...]
) -> list[dict[str, Any]] | None:
    if not _spaces_logs_read_cache_enabled():
        return None
    token = _logs_read_cache_token(db_path)
    if token is None:
        return None
    with _LOGS_READ_CACHE_LOCK:
        item = _LOGS_READ_CACHE.get(key)
        if item is None:
            return None
        cached_token, logs = item
        if cached_token != token:
            del _LOGS_READ_CACHE[key]
            return None
    return [{**d} for d in logs]


def _logs_read_cache_put(
    db_path: Path, key: tuple[Any, ...], logs: list[dict[str, Any]]
) -> None:
    if not _spaces_logs_read_cache_enabled():
        return
    if len(logs) > _LOGS_READ_CACHE_MAX_ROWS_PER_ENTRY:
        return
    token = _logs_read_cache_token(db_path)
    if token is None:
        return
    snapshot = [{**d} for d in logs]
    with _LOGS_READ_CACHE_LOCK:
        while len(_LOGS_READ_CACHE) >= _LOGS_READ_CACHE_MAX_KEYS:
            _LOGS_READ_CACHE.pop(next(iter(_LOGS_READ_CACHE)))
        _LOGS_READ_CACHE[key] = (token, snapshot)


_LOCAL_LOGS_READ_CACHE: dict[
    tuple[str, tuple[Any, ...]], tuple[tuple[Any, ...], list[dict[str, Any]]]
] = {}


def _local_logs_read_cache_enabled() -> bool:
    if on_spaces():
        return False
    v = os.environ.get("TRACKIO_DISABLE_LOGS_CACHE", "").strip().lower()
    return v not in ("1", "true", "yes")


def _local_logs_read_cache_get(
    db_path: Path, key: tuple[Any, ...], fingerprint: tuple[Any, ...]
) -> list[dict[str, Any]] | None:
    with _LOGS_READ_CACHE_LOCK:
        item = _LOCAL_LOGS_READ_CACHE.get((str(db_path), key))
        if item is None or item[0] != fingerprint:
            return None
        return item[1]


def _local_logs_read_cache_put(
    db_path: Path,
    key: tuple[Any, ...],
    fingerprint: tuple[Any, ...],
    logs: list[dict[str, Any]],
) -> None:
    cache_key = (str(db_path), key)
    with _LOGS_READ_CACHE_LOCK:
        _LOCAL_LOGS_READ_CACHE.pop(cache_key, None)
        if len(logs) > _LOGS_READ_CACHE_MAX_ROWS_PER_ENTRY:
            return
        while len(_LOCAL_LOGS_READ_CACHE) >= _LOGS_READ_CACHE_MAX_KEYS:
            _LOCAL_LOGS_READ_CACHE.pop(next(iter(_LOCAL_LOGS_READ_CACHE)))
        _LOCAL_LOGS_READ_CACHE[cache_key] = (fingerprint, logs)


def _local_logs_read_cache_clear(db_path: Path) -> None:
    db_key = str(db_path)
    with _LOGS_READ_CACHE_LOCK:
        for cache_key in [k for k in _LOCAL_LOGS_READ_CACHE if k[0] == db_key]:
            del _LOCAL_LOGS_READ_CACHE[cache_key]


_SYSTEM_LOGS_READ_CACHE: dict[
    tuple[Any, ...], tuple[tuple[int, int], list[dict[str, Any]]]
] = {}


def _system_logs_read_cache_key(
    project: str,
    run: str | None,
    run_id: str | None,
    max_points: int | None = None,
) -> tuple[Any, ...]:
    return (
        "system_logs",
        project,
        run or "",
        run_id or "",
        max_points if max_points is not None else -1,
    )


def _system_logs_read_cache_get(
    db_path: Path, key: tuple[Any, ...]
) -> list[dict[str, Any]] | None:
    if not _spaces_logs_read_cache_enabled():
        return None
    token = _logs_read_cache_token(db_path)
    if token is None:
        return None
    with _LOGS_READ_CACHE_LOCK:
        item = _SYSTEM_LOGS_READ_CACHE.get(key)
        if item is None:
            return None
        cached_token, logs = item
        if cached_token != token:
            del _SYSTEM_LOGS_READ_CACHE[key]
            return None
    return [{**d} for d in logs]


def _system_logs_read_cache_put(
    db_path: Path, key: tuple[Any, ...], logs: list[dict[str, Any]]
) -> None:
    if not _spaces_logs_read_cache_enabled():
        return
    if len(logs) > _LOGS_READ_CACHE_MAX_ROWS_PER_ENTRY:
        return
    token = _logs_read_cache_token(db_path)
    if token is None:
        return
    snapshot = [{**d} for d in logs]
    with _LOGS_READ_CACHE_LOCK:
        while len(_SYSTEM_LOGS_READ_CACHE) >= _LOGS_READ_CACHE_MAX_KEYS:
            _SYSTEM_LOGS_READ_CACHE.pop(next(iter(_SYSTEM_LOGS_READ_CACHE)))
        _SYSTEM_LOGS_READ_CACHE[key] = (token, snapshot)


_RUN_ID_TABLES = {
    "metrics": (
        """
        CREATE TABLE metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            run_name TEXT NOT NULL,
            step INTEGER NOT NULL,
            metrics TEXT NOT NULL,
            log_id TEXT,
            space_id TEXT
        )
        """,
        (
            "CREATE INDEX idx_metrics_run_step ON metrics(run_id, step)",
            "CREATE INDEX idx_metrics_run_timestamp ON metrics(run_id, timestamp)",
            "CREATE UNIQUE INDEX idx_metrics_log_id ON metrics(log_id) "
            "WHERE log_id IS NOT NULL",
            "CREATE INDEX idx_metrics_pending ON metrics(space_id) "
            "WHERE space_id IS NOT NULL",
        ),
    ),
    "configs": (
        """
        CREATE TABLE configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            run_name TEXT NOT NULL,
            config TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(run_id)
        )
        """,
        ("CREATE INDEX idx_configs_run_name ON configs(run_name)",),
    ),
    "system_metrics": (
        """
        CREATE TABLE system_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            run_name TEXT NOT NULL,
            metrics TEXT NOT NULL,
            log_id TEXT,
            space_id TEXT
        )
        """,
        (
            "CREATE INDEX idx_system_metrics_run_timestamp "
            "ON system_metrics(run_id, timestamp)",
            "CREATE UNIQUE INDEX idx_system_metrics_log_id ON system_metrics(log_id) "
            "WHERE log_id IS NOT NULL",
            "CREATE INDEX idx_system_metrics_pending ON system_metrics(space_id) "
            "WHERE space_id IS NOT NULL",
        ),
    ),
    "alerts": (
        """
        CREATE TABLE alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            run_name TEXT NOT NULL,
            title TEXT NOT NULL,
            text TEXT,
            level TEXT NOT NULL DEFAULT 'warn',
            step INTEGER,
            alert_id TEXT,
            space_id TEXT
        )
        """,
        (
            "CREATE INDEX idx_alerts_run ON alerts(run_id)",
            "CREATE INDEX idx_alerts_timestamp ON alerts(timestamp)",
            "CREATE UNIQUE INDEX idx_alerts_alert_id ON alerts(alert_id) "
            "WHERE alert_id IS NOT NULL",
            "CREATE INDEX idx_alerts_pending ON alerts(space_id) "
            "WHERE space_id IS NOT NULL",
        ),
    ),
}


def _migrate_add_run_ids(cursor: sqlite3.Cursor) -> None:
    """
    Schema version 2: gives databases written before Trackio 0.24 a `run_id` on
    every run-scoped table. Those versions identified a run only by its name, so
    each distinct run name becomes one run with a new id, shared across tables.
    Tables that lack `run_id` are rebuilt with their version 2 definition and
    indexes, keeping every row and its original primary key.
    """
    legacy = [
        table
        for table in (*_RUN_ID_TABLES, "pending_uploads")
        if (columns := SQLiteStorage._table_columns(cursor.connection, table))
        and "run_id" not in columns
    ]
    if not legacy:
        return

    cursor.execute(
        "CREATE TEMP TABLE trackio_run_ids (run_name TEXT PRIMARY KEY, run_id TEXT)"
    )
    for table in _RUN_ID_TABLES:
        columns = SQLiteStorage._table_columns(cursor.connection, table)
        if table in legacy or not columns:
            continue
        order = " ORDER BY timestamp DESC" if "timestamp" in columns else ""
        cursor.execute(
            "INSERT OR IGNORE INTO trackio_run_ids "
            f"SELECT run_name, run_id FROM {table}{order}"
        )
    for table in legacy:
        for (run_name,) in cursor.execute(
            f"SELECT DISTINCT run_name FROM {table} WHERE run_name IS NOT NULL"
        ).fetchall():
            cursor.execute(
                "INSERT OR IGNORE INTO trackio_run_ids VALUES (?, ?)",
                (run_name, uuid.uuid4().hex),
            )

    for table in legacy:
        if table == "pending_uploads":
            cursor.execute("ALTER TABLE pending_uploads ADD COLUMN run_id TEXT")
            cursor.execute(
                "UPDATE pending_uploads SET run_id = (SELECT run_id FROM "
                "trackio_run_ids WHERE trackio_run_ids.run_name = "
                "pending_uploads.run_name)"
            )
            continue
        create_table, indexes = _RUN_ID_TABLES[table]
        cursor.execute(f"ALTER TABLE {table} RENAME TO trackio_legacy_{table}")
        cursor.execute(create_table)
        copied = sorted(
            SQLiteStorage._table_columns(cursor.connection, f"trackio_legacy_{table}")
            & SQLiteStorage._table_columns(cursor.connection, table)
        )
        column_list = ", ".join(copied)
        source_list = ", ".join(f"legacy.{column}" for column in copied)
        cursor.execute(
            f"INSERT INTO {table} ({column_list}, run_id) "
            f"SELECT {source_list}, ids.run_id FROM trackio_legacy_{table} AS legacy "
            "JOIN trackio_run_ids AS ids ON ids.run_name = legacy.run_name"
        )
        cursor.execute(f"DROP TABLE trackio_legacy_{table}")
        for index in indexes:
            cursor.execute(index)
    cursor.execute("DROP TABLE trackio_run_ids")


SCHEMA_VERSION = 2
_SCHEMA_MIGRATIONS: dict[int, Callable[[sqlite3.Cursor], None]] = {
    2: _migrate_add_run_ids,
}


class SQLiteStorage:
    _dataset_import_attempted = False
    _dataset_import_pending = False
    _dataset_remote_synced = False
    _dataset_loading = local()
    _current_scheduler: CommitScheduler | DummyCommitScheduler | None = None
    _scheduler_lock = Lock()

    _PARQUET_METADATA_KEY = b"trackio"
    _PARQUET_IMPORT_BATCH_ROWS = 1024
    _PARQUET_KEY_PREFIX = "__trackio_key__"
    _PARQUET_NULL_KEYS_COLUMN = "__trackio_null_keys__"
    _PARQUET_JSON_COLUMNS: dict[str, str] = {
        "metrics": "metrics",
        "system_metrics": "metrics",
        "configs": "config",
    }
    _PARQUET_STRUCTURAL_COLUMNS: dict[str, list[str]] = {
        "metrics": [
            "id",
            "run_id",
            "timestamp",
            "run_name",
            "step",
            "log_id",
            "space_id",
        ],
        "system_metrics": [
            "id",
            "run_id",
            "timestamp",
            "run_name",
            "log_id",
            "space_id",
        ],
        "configs": ["id", "run_id", "run_name", "created_at"],
    }
    _ARTIFACT_PARQUET_TABLES: dict[str, list[str]] = {
        "artifacts": ["id", "name", "type", "description", "created_at"],
        "artifact_versions": [
            "id",
            "artifact_id",
            "version",
            "manifest_digest",
            "manifest",
            "metadata",
            "size_bytes",
            "producer_run_id",
            "producer_run_name",
            "created_at",
        ],
        "artifact_aliases": ["artifact_id", "alias", "artifact_version_id"],
        "run_artifact_links": [
            "id",
            "run_id",
            "run_name",
            "run_project",
            "artifact_version_id",
            "direction",
            "created_at",
        ],
        "external_run_artifact_links": [
            "id",
            "run_id",
            "run_name",
            "source_project",
            "source_version_id",
            "source_artifact",
            "source_type",
            "source_version",
            "source_size_bytes",
            "direction",
            "created_at",
        ],
    }

    @staticmethod
    @contextmanager
    def _get_connection(
        db_path: Path,
        *,
        timeout: float = 30.0,
        configure_pragmas: bool = True,
        row_factory=sqlite3.Row,
    ) -> Generator[sqlite3.Connection, None, None]:
        if on_spaces():
            # On Spaces, all callers share a single persistent connection
            # that is pragma-configured at creation time. The `configure_pragmas`
            # flag is intentionally ignored here — the pragmas (journal mode,
            # synchronous, locking mode) don't affect query semantics.
            access_lock = _get_db_access_lock(db_path)
            access_lock.acquire()
            try:
                conn = _get_or_create_persistent_conn(db_path, timeout=timeout)
                conn.row_factory = row_factory
                changes_before = conn.total_changes
                try:
                    with conn:
                        yield conn
                finally:
                    if conn.total_changes != changes_before:
                        _bump_db_write_generation(db_path)
            finally:
                access_lock.release()
        else:
            conn = sqlite3.connect(str(db_path), timeout=timeout)
            try:
                if configure_pragmas:
                    _configure_sqlite_pragmas(conn)
                if row_factory is not None:
                    conn.row_factory = row_factory
                with conn:
                    yield conn
            finally:
                conn.close()

    @staticmethod
    def _get_process_lock(project: str) -> ProcessLock:
        lockfile_path = TRACKIO_DIR / f"{canonical_project_name(project)}.lock"
        return ProcessLock(lockfile_path)

    @staticmethod
    def get_project_db_filename(project: str) -> str:
        """Get the database filename for a specific project."""
        return f"{canonical_project_name(project)}{DB_EXT}"

    @staticmethod
    def get_project_db_path(project: str) -> Path:
        """Get the database path for a specific project."""
        filename = SQLiteStorage.get_project_db_filename(project)
        return TRACKIO_DIR / filename

    @staticmethod
    def validate_project_name(project: str) -> None:
        """Reject project names whose canonical on-disk identity would collide
        with another project's files: the ``registry-`` prefix is reserved for
        registry databases (see `Api.create_registry`), and a name ending
        with a reserved suffix would share a parquet sidecar file with another
        project's metrics/artifact tables (e.g. a project ``model_artifacts``
        shares the file ``model_artifacts.parquet`` with project ``model``'s
        artifacts sidecar)."""
        canonical = canonical_project_name(project)
        if canonical.startswith(REGISTRY_PROJECT_PREFIX):
            raise ValueError(
                f"Project name {project!r} is not allowed: names beginning "
                f"with {REGISTRY_PROJECT_PREFIX!r} are reserved for trackio "
                "registries (see trackio.Api().create_registry and "
                "Run.link_artifact)."
            )
        reserved = tuple(
            f"_{table}"
            for table in (
                "system",
                "configs",
                "traces",
                *SQLiteStorage._ARTIFACT_PARQUET_TABLES,
            )
        )
        for suffix in reserved:
            if len(canonical) > len(suffix) and canonical.endswith(suffix):
                sibling = canonical[: -len(suffix)]
                raise ValueError(
                    f"Project name {project!r} is not allowed: its on-disk name "
                    f"{canonical!r} ends with the reserved suffix {suffix!r}, which "
                    f"collides with the parquet sidecar files trackio writes for a "
                    f"project named {sibling!r}. Choose a different project name."
                )

    @staticmethod
    def init_db(project: str) -> Path:
        """
        Initialize the SQLite database with required tables.
        Returns the database path.
        """
        SQLiteStorage._ensure_hub_loaded()
        db_path = SQLiteStorage.get_project_db_path(project)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path, row_factory=None) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS metrics (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        timestamp TEXT NOT NULL,
                        run_name TEXT NOT NULL,
                        step INTEGER NOT NULL,
                        metrics TEXT NOT NULL
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS configs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        run_name TEXT NOT NULL,
                        config TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE(run_id)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS system_metrics (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        timestamp TEXT NOT NULL,
                        run_name TEXT NOT NULL,
                        metrics TEXT NOT NULL
                    )
                    """
                )

                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS traces (
                        id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        timestamp TEXT NOT NULL,
                        run_name TEXT NOT NULL,
                        step INTEGER NOT NULL,
                        key TEXT NOT NULL,
                        trace_index INTEGER,
                        messages TEXT NOT NULL,
                        metadata TEXT NOT NULL,
                        search_text TEXT NOT NULL,
                        log_id TEXT,
                        space_id TEXT,
                        spans TEXT NOT NULL DEFAULT '[]'
                    )
                    """
                )

                try:
                    cursor.execute(
                        "ALTER TABLE traces ADD COLUMN spans TEXT NOT NULL DEFAULT '[]'"
                    )
                except sqlite3.OperationalError:
                    pass

                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS project_metadata (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )

                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pending_uploads (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        space_id TEXT NOT NULL,
                        run_id TEXT,
                        run_name TEXT,
                        step INTEGER,
                        file_path TEXT NOT NULL,
                        relative_path TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )

                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS alerts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        timestamp TEXT NOT NULL,
                        run_name TEXT NOT NULL,
                        title TEXT NOT NULL,
                        text TEXT,
                        level TEXT NOT NULL DEFAULT 'warn',
                        step INTEGER,
                        alert_id TEXT,
                        space_id TEXT
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS artifacts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL UNIQUE,
                        type TEXT NOT NULL,
                        description TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS artifact_versions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        artifact_id INTEGER NOT NULL REFERENCES artifacts(id),
                        version INTEGER NOT NULL,
                        manifest_digest TEXT NOT NULL,
                        manifest TEXT NOT NULL,
                        metadata TEXT,
                        size_bytes INTEGER NOT NULL,
                        producer_run_id TEXT,
                        producer_run_name TEXT,
                        created_at TEXT NOT NULL,
                        UNIQUE(artifact_id, version),
                        UNIQUE(artifact_id, manifest_digest)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS artifact_aliases (
                        artifact_id INTEGER NOT NULL REFERENCES artifacts(id),
                        alias TEXT NOT NULL,
                        artifact_version_id INTEGER NOT NULL REFERENCES artifact_versions(id),
                        PRIMARY KEY (artifact_id, alias)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS run_artifact_links (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT,
                        run_name TEXT,
                        run_project TEXT,
                        artifact_version_id INTEGER NOT NULL REFERENCES artifact_versions(id),
                        direction TEXT NOT NULL CHECK(direction IN ('input', 'output')),
                        created_at TEXT NOT NULL
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS external_run_artifact_links (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT,
                        run_name TEXT,
                        source_project TEXT NOT NULL,
                        source_version_id INTEGER NOT NULL,
                        source_artifact TEXT NOT NULL,
                        source_type TEXT NOT NULL,
                        source_version INTEGER NOT NULL,
                        source_size_bytes INTEGER NOT NULL,
                        direction TEXT NOT NULL CHECK(direction IN ('input', 'output')),
                        created_at TEXT NOT NULL
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_run_artifact_links_run
                    ON run_artifact_links(run_id, run_name)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_run_artifact_links_name
                    ON run_artifact_links(run_name, run_id)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_run_artifact_links_version
                    ON run_artifact_links(artifact_version_id)
                    """
                )
                try:
                    cursor.execute(
                        "ALTER TABLE run_artifact_links ADD COLUMN run_project TEXT"
                    )
                except sqlite3.OperationalError:
                    pass
                cursor.execute("DROP INDEX IF EXISTS idx_run_artifact_links_unique")
                cursor.execute(
                    """CREATE UNIQUE INDEX IF NOT EXISTS
                    idx_run_artifact_links_unique
                    ON run_artifact_links(
                        COALESCE(run_project, ''), COALESCE(run_id, ''),
                        COALESCE(run_name, ''), artifact_version_id, direction
                    )"""
                )
                cursor.execute(
                    """CREATE INDEX IF NOT EXISTS idx_run_artifact_links_project_run
                    ON run_artifact_links(run_project, run_id, run_name)"""
                )
                cursor.execute(
                    """CREATE INDEX IF NOT EXISTS idx_external_artifact_links_run
                    ON external_run_artifact_links(run_id, run_name)"""
                )
                cursor.execute(
                    """CREATE UNIQUE INDEX IF NOT EXISTS
                    idx_external_artifact_links_unique
                    ON external_run_artifact_links(
                        COALESCE(run_id, ''), COALESCE(run_name, ''),
                        source_project, source_version_id, direction
                    )"""
                )
                for col in (
                    f"kind TEXT NOT NULL DEFAULT '{MEDIA_UPLOAD_KIND}'",
                    "digest TEXT",
                ):
                    try:
                        cursor.execute(f"ALTER TABLE pending_uploads ADD COLUMN {col}")
                    except sqlite3.OperationalError:
                        pass
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_pending_uploads_kind
                    ON pending_uploads(kind)
                    """
                )
                metrics_cols = SQLiteStorage._table_columns(conn, "metrics")
                metrics_run_key = "run_id" if "run_id" in metrics_cols else "run_name"
                cursor.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS idx_metrics_run_step
                    ON metrics({metrics_run_key}, step)
                    """
                )
                cursor.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS idx_metrics_run_timestamp
                    ON metrics({metrics_run_key}, timestamp)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_configs_run_name
                    ON configs(run_name)
                    """
                )
                system_cols = SQLiteStorage._table_columns(conn, "system_metrics")
                system_run_key = "run_id" if "run_id" in system_cols else "run_name"
                cursor.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS idx_system_metrics_run_timestamp
                    ON system_metrics({system_run_key}, timestamp)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_traces_run_step
                    ON traces(run_id, step)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_traces_run_timestamp
                    ON traces(run_id, timestamp)
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_traces_search
                    ON traces(search_text)
                    """
                )
                alerts_cols = SQLiteStorage._table_columns(conn, "alerts")
                alerts_run_key = "run_id" if "run_id" in alerts_cols else "run_name"
                cursor.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS idx_alerts_run
                    ON alerts({alerts_run_key})
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_alerts_timestamp
                    ON alerts(timestamp)
                    """
                )
                cursor.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_alerts_alert_id
                    ON alerts(alert_id) WHERE alert_id IS NOT NULL
                    """
                )
                if "space_id" not in alerts_cols:
                    cursor.execute("ALTER TABLE alerts ADD COLUMN space_id TEXT")
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_alerts_pending
                    ON alerts(space_id) WHERE space_id IS NOT NULL
                    """
                )

                for table in ("metrics", "system_metrics"):
                    for col in ("log_id TEXT", "space_id TEXT"):
                        try:
                            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
                        except sqlite3.OperationalError:
                            pass
                    cursor.execute(
                        f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_log_id
                        ON {table}(log_id) WHERE log_id IS NOT NULL"""
                    )
                    cursor.execute(
                        f"""CREATE INDEX IF NOT EXISTS idx_{table}_pending
                        ON {table}(space_id) WHERE space_id IS NOT NULL"""
                    )

                SQLiteStorage._apply_schema_migrations(cursor)
                if SQLiteStorage._supports_run_ids(conn):
                    cursor.execute(
                        """CREATE INDEX IF NOT EXISTS idx_metrics_run_record
                        ON metrics(run_id, run_name, timestamp)"""
                    )

                conn.commit()
        return db_path

    @staticmethod
    def _apply_schema_migrations(cursor: sqlite3.Cursor) -> None:
        """
        Upgrades a database to `SCHEMA_VERSION`, recorded in `PRAGMA user_version`.

        Version 1 is the schema `init_db()` creates; databases written before
        versioning existed report version 0 and reach version 1 through the
        idempotent statements above. `_SCHEMA_MIGRATIONS[n]` upgrades a database
        from version `n - 1` to `n`, for every `n` from 2 to `SCHEMA_VERSION`. Each
        step runs in its own savepoint together with its version bump, so a failed
        step leaves the database at the last version that completed. Databases
        already at a newer version than this Trackio knows are left untouched.
        """
        version = cursor.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            return
        if version < 1:
            cursor.execute("PRAGMA user_version = 1")
            version = 1
        for target in range(version + 1, SCHEMA_VERSION + 1):
            cursor.execute("SAVEPOINT trackio_schema_migration")
            try:
                _SCHEMA_MIGRATIONS[target](cursor)
                cursor.execute(f"PRAGMA user_version = {target}")
            except BaseException:
                cursor.execute("ROLLBACK TO trackio_schema_migration")
                cursor.execute("RELEASE trackio_schema_migration")
                raise
            cursor.execute("RELEASE trackio_schema_migration")

    @staticmethod
    def migrate_all_projects() -> None:
        """
        Brings every project database in `TRACKIO_DIR` to `SCHEMA_VERSION`, so a
        server never reads a project in an older schema, even one nobody writes to.
        Raises if any project cannot be migrated, so the server does not start.
        """
        for project in SQLiteStorage.get_projects():
            try:
                SQLiteStorage.init_db(project)
            except Exception as e:
                raise RuntimeError(
                    f"Could not migrate project '{project}' to schema version "
                    f"{SCHEMA_VERSION}: {e}"
                ) from e

    @staticmethod
    def _require_pyarrow():
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError as e:
            raise ImportError(
                "Parquet import/export requires `trackio[spaces]`."
            ) from e
        return pa, pq

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
        cursor = conn.cursor()
        try:
            cursor.execute(f"PRAGMA table_info({table})")
        except sqlite3.OperationalError:
            return set()
        return {row[1] for row in cursor.fetchall()}

    @staticmethod
    def _supports_run_ids(conn: sqlite3.Connection, table: str = "metrics") -> bool:
        return "run_id" in SQLiteStorage._table_columns(conn, table)

    @staticmethod
    def _resolve_run_identity(
        conn: sqlite3.Connection,
        run_name: str | None = None,
        run_id: str | None = None,
        *,
        table: str = "metrics",
    ) -> tuple[str, str] | None:
        supports_run_ids = SQLiteStorage._supports_run_ids(conn, table)
        if supports_run_ids:
            if run_id is not None:
                return ("run_id", run_id)
            if run_name is None:
                return None
            source_table = (
                table
                if "timestamp" in SQLiteStorage._table_columns(conn, table)
                else "metrics"
            )
            cursor = conn.cursor()
            cursor.execute(
                f"""
                SELECT run_id
                FROM {source_table}
                WHERE run_name = ?
                GROUP BY run_id
                ORDER BY MIN(timestamp) DESC
                LIMIT 1
                """,
                (run_name,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return ("run_id", row[0])

        resolved = run_name if run_name is not None else run_id
        if resolved is None:
            return None
        return ("run_name", resolved)

    @staticmethod
    def _query_run_records(
        conn: sqlite3.Connection, project: str
    ) -> list[dict[str, str | None]]:
        cursor = conn.cursor()
        link_columns = SQLiteStorage._table_columns(conn, "run_artifact_links")
        has_links = (
            bool(link_columns)
            and cursor.execute("SELECT 1 FROM run_artifact_links LIMIT 1").fetchone()
            is not None
        )
        has_run_project = "run_project" in link_columns
        local_link_scope = (
            "(l.run_project IS NULL OR l.run_project = :run_project)"
            if has_run_project
            else "1 = 1"
        )
        local_link_scope_unaliased = (
            "(run_project IS NULL OR run_project = :run_project)"
            if has_run_project
            else "1 = 1"
        )
        query_params = (
            {"run_project": canonical_project_name(project)} if has_run_project else {}
        )
        external_records = []
        if SQLiteStorage._table_columns(conn, "external_run_artifact_links"):
            external_records = [
                {
                    "id": row["run_id"] or row["run_name"],
                    "name": row["run_name"],
                    "created_at": row["created_at"],
                }
                for row in cursor.execute(
                    """SELECT run_id, run_name,
                        MIN(created_at) AS created_at
                    FROM external_run_artifact_links
                    WHERE run_name IS NOT NULL
                    GROUP BY run_id, run_name"""
                ).fetchall()
            ]
        if SQLiteStorage._supports_run_ids(conn):
            # Seek to the first metric of each run instead of aggregating
            # every logged value. Keep the scan fallback for downloaded or
            # read-only databases that have not passed through init_db.
            has_record_index = cursor.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' "
                "AND name = 'idx_metrics_run_record'"
            ).fetchone()
            metric_runs = "SELECT run_id, run_name, timestamp FROM metrics"
            if has_record_index:
                metric_runs = """
                    SELECT run_id, run_name, timestamp FROM metrics
                    WHERE id = (
                        SELECT id FROM metrics
                        ORDER BY run_id, run_name, timestamp LIMIT 1
                    )
                    UNION ALL
                    SELECT m.run_id, m.run_name, m.timestamp
                    FROM metric_runs AS previous
                    JOIN metrics AS m ON m.id = COALESCE(
                        (SELECT id FROM metrics
                         WHERE run_id = previous.run_id
                           AND run_name > previous.run_name
                         ORDER BY run_name, timestamp LIMIT 1),
                        (SELECT id FROM metrics
                         WHERE run_id > previous.run_id
                         ORDER BY run_id, run_name, timestamp LIMIT 1)
                    )
                """
            sources = [
                "SELECT run_id, run_name, timestamp AS created_at FROM metric_runs"
            ]
            if has_links:
                sources.append(
                    """
                    SELECT run_id, run_name, created_at
                    FROM run_artifact_links AS l
                    WHERE {local_link_scope}
                      AND run_name IS NOT NULL
                      AND l.run_name NOT IN (
                        SELECT run_name FROM metric_runs
                        WHERE run_name IS NOT NULL
                      )
                      AND (l.run_id IS NULL OR NOT EXISTS (
                        SELECT 1 FROM metric_runs m
                        WHERE m.run_id = l.run_id
                      ))
                      AND (l.run_id IS NOT NULL OR l.run_name NOT IN (
                        SELECT run_name FROM run_artifact_links
                        WHERE run_id IS NOT NULL
                          AND run_name IS NOT NULL
                          AND {local_link_scope_unaliased}
                      ))
                    """.format(
                        local_link_scope=local_link_scope,
                        local_link_scope_unaliased=local_link_scope_unaliased,
                    )
                )
            cursor.execute(
                f"""
                WITH RECURSIVE metric_runs AS ({metric_runs})
                SELECT run_id, run_name, MIN(created_at) AS created_at
                FROM ({" UNION ALL ".join(sources)})
                GROUP BY run_id, run_name
                ORDER BY created_at ASC
                """,
                query_params,
            )
            records = [
                {
                    "id": row["run_id"],
                    "name": row["run_name"],
                    "created_at": row["created_at"],
                }
                for row in cursor.fetchall()
            ]
        else:
            sources = ["SELECT run_name, timestamp AS created_at FROM metrics"]
            if has_links:
                sources.append(
                    "SELECT run_name, created_at FROM run_artifact_links AS l "
                    f"WHERE run_name IS NOT NULL AND {local_link_scope}"
                )
            cursor.execute(
                f"""
                SELECT run_name, MIN(created_at) AS created_at
                FROM ({" UNION ALL ".join(sources)})
                GROUP BY run_name
                ORDER BY created_at ASC
                """,
                query_params,
            )
            records = [
                {
                    "id": row["run_name"],
                    "name": row["run_name"],
                    "created_at": row["created_at"],
                }
                for row in cursor.fetchall()
            ]
        known_ids = {record["id"] for record in records if record["id"] is not None}
        known_names = {
            record["name"] for record in records if record["name"] is not None
        }
        for record in external_records:
            if record["id"] in known_ids or record["name"] in known_names:
                continue
            records.append(record)
            if record["id"] is not None:
                known_ids.add(record["id"])
            if record["name"] is not None:
                known_names.add(record["name"])
        records.sort(key=lambda record: record["created_at"] or "")
        return records

    @staticmethod
    def get_run_records(project: str) -> list[dict[str, str | None]]:
        """Every run in `project`, from metrics plus artifact link rows,
        including links to artifacts owned by another local project.

        Link rows carry caller-supplied identities, so they only add a run
        entry when they introduce a run unknown to metrics: rows whose run_id
        or run_name is already known to metrics (under any identity) are
        ignored, and rows with a NULL run_id count only when no run_id-bearing
        link row shares their name.
        """
        SQLiteStorage._ensure_hub_loaded()
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []

        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                return SQLiteStorage._query_run_records(conn, project)
        except sqlite3.OperationalError as e:
            if "no such table: metrics" in str(e):
                return []
            raise

    @staticmethod
    def get_latest_run_record_by_name(
        project: str, run_name: str
    ) -> dict[str, str | None] | None:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None

        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            if SQLiteStorage._supports_run_ids(conn):
                cursor.execute(
                    """
                    SELECT run_id, run_name, MIN(timestamp) as created_at
                    FROM metrics
                    WHERE run_name = ?
                    GROUP BY run_id, run_name
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (run_name,),
                )
                row = cursor.fetchone()
                if row is None:
                    return None
                return {
                    "id": row["run_id"],
                    "name": row["run_name"],
                    "created_at": row["created_at"],
                }

            cursor.execute(
                """
                SELECT run_name, MIN(timestamp) as created_at
                FROM metrics
                WHERE run_name = ?
                GROUP BY run_name
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (run_name,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return {
                "id": row["run_name"],
                "name": row["run_name"],
                "created_at": row["created_at"],
            }

    @staticmethod
    def _normalize_trace_rows_for_parquet(
        rows: list[dict[str, object]],
    ) -> list[dict[str, object]]:
        normalized: list[dict[str, object]] = []
        for row in rows:
            new_row = dict(row)
            for col in ("messages", "metadata", "spans"):
                value = new_row.get(col)
                if value is None:
                    continue
                if isinstance(value, memoryview):
                    value = value.tobytes()
                if isinstance(value, (bytes, bytearray)):
                    new_row[col] = bytes(value).decode("utf-8")
                elif not isinstance(value, str):
                    new_row[col] = orjson.dumps(value).decode("utf-8")
            normalized.append(new_row)
        return normalized

    @staticmethod
    def _try_read_table_rows(
        db_path: Path, table: str
    ) -> list[dict[str, object]] | None:
        try:
            with SQLiteStorage._get_connection(
                db_path, timeout=5.0, configure_pragmas=False
            ) as conn:
                cursor = conn.cursor()
                cursor.execute(f"SELECT * FROM {table}")
                return [dict(row) for row in cursor.fetchall()]
        except Exception:
            return None

    @staticmethod
    def _read_table_rows(db_path: Path, table: str) -> list[dict[str, object]]:
        return SQLiteStorage._try_read_table_rows(db_path, table) or []

    @staticmethod
    def _decode_json_blob(
        value: str | bytes | bytearray | memoryview | None,
    ) -> dict[str, object]:
        if value is None:
            return {}
        if isinstance(value, memoryview):
            value = value.tobytes()
        return deserialize_values(orjson.loads(value))

    @staticmethod
    def _flatten_json_rows(
        rows: list[dict[str, object]], table: str
    ) -> tuple[list[dict[str, object]], dict[str, Any]]:
        json_col = SQLiteStorage._PARQUET_JSON_COLUMNS[table]
        reserved = set(SQLiteStorage._PARQUET_STRUCTURAL_COLUMNS[table])
        reserved.add(json_col)
        for row in rows:
            reserved.update(row)
        decoded_rows = [
            SQLiteStorage._decode_json_blob(
                cast("str | bytes | None", row.get(json_col))
            )
            for row in rows
        ]
        keys: dict[str, None] = {}
        for decoded in decoded_rows:
            for key in decoded:
                keys.setdefault(str(key), None)
        key_to_column: dict[str, str] = {}
        for key in keys:
            if key not in reserved:
                key_to_column[key] = key
        taken = reserved | set(key_to_column)
        for key in keys:
            if key in key_to_column:
                continue
            column = f"{SQLiteStorage._PARQUET_KEY_PREFIX}{key}"
            while column in taken:
                column += "_"
            taken.add(column)
            key_to_column[key] = column
        null_keys_column = SQLiteStorage._PARQUET_NULL_KEYS_COLUMN
        while null_keys_column in taken:
            null_keys_column += "_"
        has_null_keys = False
        flattened_rows = []
        for row, decoded in zip(rows, decoded_rows):
            flat_row = {key: value for key, value in row.items() if key != json_col}
            null_keys = []
            for key, value in decoded.items():
                if value is None:
                    null_keys.append(str(key))
                else:
                    flat_row[key_to_column[str(key)]] = value
            if null_keys:
                flat_row[null_keys_column] = null_keys
                has_null_keys = True
            flattened_rows.append(flat_row)
        layout = {
            "payload_columns": {column: key for key, column in key_to_column.items()},
            "null_keys_column": null_keys_column if has_null_keys else None,
        }
        return flattened_rows, layout

    @staticmethod
    def _write_parquet_rows(
        parquet_path: Path,
        rows: list[dict[str, object]],
        layout: dict[str, Any] | None = None,
    ) -> None:
        if not rows:
            return
        pa, _ = SQLiteStorage._require_pyarrow()
        payload_columns: dict[str, str] | None = (
            None if layout is None else layout["payload_columns"]
        )
        column_names: list[str] = []
        seen_columns: set[str] = set()
        for row in rows:
            for key in row:
                if key not in seen_columns:
                    column_names.append(key)
                    seen_columns.add(key)
        arrays = []
        json_columns: list[str] = []
        for name in column_names:
            values = [row.get(name) for row in rows]
            try:
                arrays.append(pa.array(values))
            except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError):
                if payload_columns is None or name not in payload_columns:
                    raise
                arrays.append(
                    pa.array(
                        [
                            None
                            if value is None
                            else orjson.dumps(serialize_values(value)).decode("utf-8")
                            for value in values
                        ],
                        type=pa.string(),
                    )
                )
                json_columns.append(name)
        table = pa.Table.from_arrays(arrays, names=column_names)
        if payload_columns is not None:
            metadata = {
                "key_columns": {
                    column: key
                    for column, key in payload_columns.items()
                    if column != key
                },
                "json_columns": json_columns,
                "null_keys_column": cast("dict[str, Any]", layout)["null_keys_column"],
            }
            table = table.replace_schema_metadata(
                {SQLiteStorage._PARQUET_METADATA_KEY: orjson.dumps(metadata)}
            )
        SQLiteStorage._write_parquet_table(parquet_path, table)

    @staticmethod
    def _write_parquet_table(parquet_path: Path, table) -> None:
        _, pq = SQLiteStorage._require_pyarrow()
        write_kwargs = {
            "write_page_index": True,
            "use_content_defined_chunking": True,
        }
        try:
            pq.write_table(table, parquet_path, **write_kwargs)
        except TypeError:
            pq.write_table(table, parquet_path)

    @staticmethod
    def _clear_parquet_rows(parquet_path: Path) -> None:
        if not parquet_path.exists():
            return
        _, pq = SQLiteStorage._require_pyarrow()
        if pq.read_metadata(parquet_path).num_rows == 0:
            return
        SQLiteStorage._write_parquet_table(
            parquet_path, pq.read_schema(parquet_path).empty_table()
        )

    @staticmethod
    def _read_parquet_rows(parquet_path: Path) -> list[dict[str, object]]:
        _, pq = SQLiteStorage._require_pyarrow()
        return pq.read_table(parquet_path).to_pylist()

    @staticmethod
    @contextmanager
    def _open_flattened_parquet(
        parquet_path: Path,
        table: str,
        batch_size: int | None = None,
    ) -> Generator[
        tuple[Iterator[list[dict[str, object]]], dict[str, Any] | None], None, None
    ]:
        _, pq = SQLiteStorage._require_pyarrow()
        dense_columns = {
            *SQLiteStorage._PARQUET_STRUCTURAL_COLUMNS[table],
            SQLiteStorage._PARQUET_JSON_COLUMNS[table],
        }
        with pq.ParquetFile(parquet_path) as parquet_file:
            raw = (parquet_file.schema_arrow.metadata or {}).get(
                SQLiteStorage._PARQUET_METADATA_KEY
            )
            yield (
                SQLiteStorage._iter_sparse_parquet_rows(
                    parquet_file,
                    dense_columns,
                    batch_size or SQLiteStorage._PARQUET_IMPORT_BATCH_ROWS,
                ),
                orjson.loads(raw) if raw else None,
            )

    @staticmethod
    def _iter_sparse_parquet_rows(
        parquet_file: Any,
        dense_columns: set[str],
        batch_size: int,
    ) -> Iterator[list[dict[str, object]]]:
        import pyarrow.compute as pc

        for batch in parquet_file.iter_batches(batch_size=batch_size):
            rows: list[dict[str, object]] = [{} for _ in range(batch.num_rows)]
            for name, column in zip(batch.schema.names, batch.columns):
                if name in dense_columns or column.null_count == 0:
                    for row, value in zip(rows, column.to_pylist()):
                        row[name] = value
                elif column.null_count < len(column):
                    indices = pc.call_function(
                        "indices_nonzero", [column.is_valid()]
                    ).to_pylist()
                    values = column.drop_null().to_pylist()
                    for index, value in zip(indices, values):
                        rows[index][name] = value
            yield rows

    @staticmethod
    def _normalize_json_column_value(value: object) -> object:
        if value is None:
            return orjson.dumps({})
        if isinstance(value, memoryview):
            return value.tobytes()
        if isinstance(value, (bytes, bytearray, str)):
            return value
        return orjson.dumps(serialize_values(value))

    @staticmethod
    def _rows_to_sql_table_rows(
        rows: list[dict[str, object]],
        table: str,
        metadata: dict[str, Any] | None = None,
    ) -> list[dict[str, object]]:
        json_col = SQLiteStorage._PARQUET_JSON_COLUMNS[table]
        structural_cols = SQLiteStorage._PARQUET_STRUCTURAL_COLUMNS[table]
        key_columns: dict[str, str] = (metadata or {}).get("key_columns", {})
        json_columns = set((metadata or {}).get("json_columns", []))
        null_keys_column = (metadata or {}).get("null_keys_column")
        sql_rows = []
        for row in rows:
            sql_row = {col: row.get(col) for col in structural_cols}
            if metadata is None and json_col in row:
                sql_row[json_col] = SQLiteStorage._normalize_json_column_value(
                    row.get(json_col)
                )
            else:
                payload = {}
                for column, value in row.items():
                    if value is None:
                        continue
                    if column == null_keys_column:
                        for key in cast("list[str]", value):
                            payload[key] = None
                        continue
                    if column in key_columns:
                        key = key_columns[column]
                    elif column in structural_cols or column == json_col:
                        continue
                    else:
                        key = column
                    if column in json_columns:
                        value = orjson.loads(cast("str", value))
                    payload[key] = value
                sql_row[json_col] = orjson.dumps(serialize_values(payload))
            sql_rows.append(sql_row)
        return sql_rows

    @staticmethod
    def _replace_table_rows(
        db_path: Path,
        table: str,
        rows: list[dict[str, object]],
        columns: list[str],
    ) -> None:
        SQLiteStorage._replace_table_row_batches(db_path, table, [rows], columns)

    @staticmethod
    def _replace_table_row_batches(
        db_path: Path,
        table: str,
        row_batches: Iterable[list[dict[str, object]]],
        columns: list[str],
    ) -> None:
        placeholders = ", ".join(["?"] * len(columns))
        insert_sql = (
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
        )
        with SQLiteStorage._get_connection(
            db_path, configure_pragmas=False, row_factory=None
        ) as conn:
            cursor = conn.cursor()
            cursor.execute(f"DELETE FROM {table}")
            for rows in row_batches:
                cursor.executemany(
                    insert_sql,
                    ([row.get(column) for column in columns] for row in rows),
                )
            conn.commit()
        _local_logs_read_cache_clear(db_path)

    @staticmethod
    def _import_flattened_parquet(
        parquet_path: Path, db_path: Path, table: str, columns: list[str]
    ) -> None:
        with SQLiteStorage._open_flattened_parquet(parquet_path, table) as (
            row_batches,
            metadata,
        ):
            SQLiteStorage.init_db(db_path.stem)
            SQLiteStorage._replace_table_row_batches(
                db_path,
                table,
                (
                    SQLiteStorage._rows_to_sql_table_rows(rows, table, metadata)
                    for rows in row_batches
                ),
                columns,
            )

    @staticmethod
    def _parquet_is_current(db_path: Path, parquet_path: Path) -> bool:
        db_mtime_ns = _sqlite_db_invalidation_mtime_ns(db_path)
        return (
            parquet_path.exists()
            and db_mtime_ns is not None
            and db_mtime_ns < parquet_path.stat().st_mtime_ns
        )

    @staticmethod
    def _flatten_and_write_parquet(
        db_path: Path, table: str, parquet_path: Path
    ) -> None:
        if SQLiteStorage._parquet_is_current(db_path, parquet_path):
            return
        rows = SQLiteStorage._try_read_table_rows(db_path, table)
        if rows is None:
            return
        if not rows:
            SQLiteStorage._clear_parquet_rows(parquet_path)
            return
        flat_rows, layout = SQLiteStorage._flatten_json_rows(rows, table)
        SQLiteStorage._write_parquet_rows(parquet_path, flat_rows, layout)

    @staticmethod
    def _export_project_to_parquet(db_path: Path) -> None:
        SQLiteStorage._flatten_and_write_parquet(
            db_path, "metrics", db_path.with_suffix(".parquet")
        )
        SQLiteStorage._flatten_and_write_parquet(
            db_path,
            "system_metrics",
            TRACKIO_DIR / (db_path.stem + "_system.parquet"),
        )
        SQLiteStorage._flatten_and_write_parquet(
            db_path,
            "configs",
            TRACKIO_DIR / (db_path.stem + "_configs.parquet"),
        )
        traces_path = TRACKIO_DIR / (db_path.stem + "_traces.parquet")
        trace_rows = SQLiteStorage._try_read_table_rows(db_path, "traces")
        if trace_rows:
            SQLiteStorage._write_parquet_rows(
                traces_path,
                SQLiteStorage._normalize_trace_rows_for_parquet(trace_rows),
            )
        elif trace_rows is not None:
            SQLiteStorage._clear_parquet_rows(traces_path)
        for table in SQLiteStorage._ARTIFACT_PARQUET_TABLES:
            parquet_path = TRACKIO_DIR / f"{db_path.stem}_{table}.parquet"
            if SQLiteStorage._parquet_is_current(db_path, parquet_path):
                continue
            artifact_rows = SQLiteStorage._try_read_table_rows(db_path, table)
            if artifact_rows:
                SQLiteStorage._write_parquet_rows(parquet_path, artifact_rows)
            elif artifact_rows is not None:
                SQLiteStorage._clear_parquet_rows(parquet_path)

    @staticmethod
    def export_to_parquet():
        """
        Exports all projects' DB files as Parquet under the same path but with extension ".parquet".
        Also exports system_metrics to separate parquet files with "_system.parquet" suffix.
        Also exports configs to separate parquet files with "_configs.parquet" suffix.
        """
        if not SQLiteStorage._dataset_import_attempted:
            return
        if not TRACKIO_DIR.exists():
            return

        all_paths = os.listdir(TRACKIO_DIR)
        db_names = [f for f in all_paths if f.endswith(DB_EXT)]
        for db_name in db_names:
            db_path = TRACKIO_DIR / db_name
            try:
                SQLiteStorage._export_project_to_parquet(db_path)
            except Exception as e:
                _emit_nonfatal_warning(
                    f"trackio could not export project '{db_path.stem}' to "
                    f"parquet; its data will not sync until this is resolved: {e}"
                )

    @staticmethod
    def export_for_static_space(
        project: str, output_dir: Path, db_path_override: Path | None = None
    ) -> None:
        """
        Exports a single project's data as Parquet + JSON files for static Space deployment.

        Args:
            project: The project name.
            output_dir: Directory to write the exported files to.
            db_path_override: If provided, read from this DB file instead of the
                default local project path. Useful when exporting from a downloaded
                remote database.
        """
        db_path = db_path_override or SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            raise FileNotFoundError(f"No database found for project '{project}'")

        output_dir.mkdir(parents=True, exist_ok=True)
        aux_dir = output_dir / "aux"
        aux_dir.mkdir(parents=True, exist_ok=True)

        metrics_rows = SQLiteStorage._read_table_rows(db_path, "metrics")
        if metrics_rows:
            flat, layout = SQLiteStorage._flatten_json_rows(metrics_rows, "metrics")
            SQLiteStorage._write_parquet_rows(
                output_dir / "metrics.parquet", flat, layout
            )

        sys_rows = SQLiteStorage._read_table_rows(db_path, "system_metrics")
        if sys_rows:
            flat, layout = SQLiteStorage._flatten_json_rows(sys_rows, "system_metrics")
            SQLiteStorage._write_parquet_rows(
                aux_dir / "system_metrics.parquet", flat, layout
            )

        trace_rows = SQLiteStorage._read_table_rows(db_path, "traces")
        if trace_rows:
            SQLiteStorage._write_parquet_rows(
                aux_dir / "traces.parquet",
                SQLiteStorage._normalize_trace_rows_for_parquet(trace_rows),
            )

        configs_rows = SQLiteStorage._read_table_rows(db_path, "configs")
        if configs_rows:
            flat, layout = SQLiteStorage._flatten_json_rows(configs_rows, "configs")
            SQLiteStorage._write_parquet_rows(aux_dir / "configs.parquet", flat, layout)

        for table in SQLiteStorage._ARTIFACT_PARQUET_TABLES:
            artifact_rows = SQLiteStorage._read_table_rows(db_path, table)
            if artifact_rows:
                SQLiteStorage._write_parquet_rows(
                    aux_dir / f"{table}.parquet", artifact_rows
                )

        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                if SQLiteStorage._supports_run_ids(conn):
                    cursor.execute(
                        """SELECT run_id, run_name, MIN(timestamp) as created_at,
                        MAX(step) as last_step, COUNT(*) as log_count
                        FROM metrics
                        GROUP BY run_id, run_name
                        ORDER BY created_at ASC"""
                    )
                    rows = cursor.fetchall()
                    runs_meta = [
                        {
                            "id": row["run_id"],
                            "name": row["run_name"],
                            "created_at": row["created_at"],
                            "last_step": row["last_step"],
                            "log_count": row["log_count"],
                        }
                        for row in rows
                    ]
                else:
                    cursor.execute(
                        """SELECT run_name, MIN(timestamp) as created_at,
                        MAX(step) as last_step, COUNT(*) as log_count
                        FROM metrics GROUP BY run_name ORDER BY created_at ASC"""
                    )
                    rows = cursor.fetchall()
                    runs_meta = [
                        {
                            "id": row["run_name"],
                            "name": row["run_name"],
                            "created_at": row["created_at"],
                            "last_step": row["last_step"],
                            "log_count": row["log_count"],
                        }
                        for row in rows
                    ]
                if SQLiteStorage._table_columns(conn, "external_run_artifact_links"):
                    external_rows = cursor.execute(
                        """SELECT run_id, run_name,
                            MIN(created_at) AS created_at
                        FROM external_run_artifact_links
                        WHERE run_name IS NOT NULL
                        GROUP BY run_id, run_name
                        ORDER BY created_at ASC"""
                    ).fetchall()
                    known_ids = {
                        run["id"] for run in runs_meta if run["id"] is not None
                    }
                    known_names = {
                        run["name"] for run in runs_meta if run["name"] is not None
                    }
                    for row in external_rows:
                        external_id = row["run_id"] or row["run_name"]
                        if external_id in known_ids or row["run_name"] in known_names:
                            continue
                        runs_meta.append(
                            {
                                "id": external_id,
                                "name": row["run_name"],
                                "created_at": row["created_at"],
                                "last_step": None,
                                "log_count": 0,
                            }
                        )
                        known_ids.add(external_id)
                        known_names.add(row["run_name"])
                    runs_meta.sort(key=lambda run: run["created_at"] or "")
        except sqlite3.OperationalError:
            runs_meta = []
        with open(output_dir / "runs.json", "w") as f:
            json_mod.dump(runs_meta, f)

        settings = {
            "color_palette": get_color_palette(),
            "plot_order": [
                item.strip()
                for item in os.environ.get("TRACKIO_PLOT_ORDER", "").split(",")
                if item.strip()
            ],
        }
        with open(output_dir / "settings.json", "w") as f:
            json_mod.dump(settings, f)

    @staticmethod
    def _cleanup_wal_sidecars(db_path: Path) -> None:
        """Remove leftover -wal/-shm files for a DB basename (prevents disk I/O errors)."""
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            try:
                if sidecar.exists():
                    sidecar.unlink()
            except Exception:
                pass

    @staticmethod
    def _project_parquet_paths(db_path: Path) -> list[Path]:
        """Every parquet file that export_to_parquet writes for a project: the
        metrics file plus the system/configs/traces and per-artifact-table
        sidecars. Deleting these alongside the .db removes the project's durable
        form, so import_from_parquet cannot resurrect it from a lingering sidecar.
        """
        stem = db_path.stem
        suffixes = [
            ".parquet",
            "_system.parquet",
            "_configs.parquet",
            "_traces.parquet",
        ]
        suffixes += [
            f"_{table}.parquet" for table in SQLiteStorage._ARTIFACT_PARQUET_TABLES
        ]
        return [db_path.with_name(f"{stem}{suffix}") for suffix in suffixes]

    @staticmethod
    def import_from_parquet():
        """
        Imports to all DB files that have matching files under the same path but with extension ".parquet".
        Also imports system_metrics from "_system.parquet" files.
        Also imports configs from "_configs.parquet" files.
        """
        if not TRACKIO_DIR.exists():
            return

        all_paths = os.listdir(TRACKIO_DIR)
        all_paths_set = set(all_paths)

        def _artifact_sidecar(pq_name: str) -> tuple[str, str] | None:
            for table in SQLiteStorage._ARTIFACT_PARQUET_TABLES:
                suffix = f"_{table}.parquet"
                if not pq_name.endswith(suffix) or len(pq_name) <= len(suffix):
                    continue
                base = pq_name[: -len(suffix)]
                if (
                    f"{base}.parquet" in all_paths_set
                    or (TRACKIO_DIR / f"{base}{DB_EXT}").exists()
                    or f"{base}_artifact_versions.parquet" in all_paths_set
                    or table == "external_run_artifact_links"
                ):
                    return base, table
            return None

        parquet_names = [
            f
            for f in all_paths
            if f.endswith(".parquet")
            and not f.endswith("_system.parquet")
            and not f.endswith("_configs.parquet")
            and not f.endswith("_traces.parquet")
            and _artifact_sidecar(f) is None
        ]
        imported_projects = {Path(name).stem for name in parquet_names}
        for pq_name in parquet_names:
            parquet_path = TRACKIO_DIR / pq_name
            db_path = parquet_path.with_suffix(DB_EXT)

            SQLiteStorage._cleanup_wal_sidecars(db_path)

            SQLiteStorage._import_flattened_parquet(
                parquet_path,
                db_path,
                "metrics",
                [
                    "id",
                    "run_id",
                    "timestamp",
                    "run_name",
                    "step",
                    "metrics",
                    "log_id",
                    "space_id",
                ],
            )

        system_parquet_names = [f for f in all_paths if f.endswith("_system.parquet")]
        for pq_name in system_parquet_names:
            parquet_path = TRACKIO_DIR / pq_name
            db_name = pq_name.replace("_system.parquet", DB_EXT)
            db_path = TRACKIO_DIR / db_name
            project_name = db_path.stem
            if project_name not in imported_projects and not db_path.exists():
                continue

            SQLiteStorage._import_flattened_parquet(
                parquet_path,
                db_path,
                "system_metrics",
                [
                    "id",
                    "run_id",
                    "timestamp",
                    "run_name",
                    "metrics",
                    "log_id",
                    "space_id",
                ],
            )

        configs_parquet_names = [f for f in all_paths if f.endswith("_configs.parquet")]
        for pq_name in configs_parquet_names:
            parquet_path = TRACKIO_DIR / pq_name
            db_name = pq_name.replace("_configs.parquet", DB_EXT)
            db_path = TRACKIO_DIR / db_name
            project_name = db_path.stem
            if project_name not in imported_projects and not db_path.exists():
                continue

            SQLiteStorage._import_flattened_parquet(
                parquet_path,
                db_path,
                "configs",
                ["id", "run_id", "run_name", "config", "created_at"],
            )

        traces_parquet_names = [f for f in all_paths if f.endswith("_traces.parquet")]
        for pq_name in traces_parquet_names:
            parquet_path = TRACKIO_DIR / pq_name
            db_name = pq_name.replace("_traces.parquet", DB_EXT)
            db_path = TRACKIO_DIR / db_name
            project_name = db_path.stem
            if project_name not in imported_projects and not db_path.exists():
                continue

            rows = SQLiteStorage._read_parquet_rows(parquet_path)
            SQLiteStorage.init_db(project_name)
            for row in rows:
                row["spans"] = SQLiteStorage._normalize_json_column_value(
                    row.get("spans") if row.get("spans") is not None else []
                )
            SQLiteStorage._replace_table_rows(
                db_path,
                "traces",
                rows,
                [
                    "id",
                    "run_id",
                    "timestamp",
                    "run_name",
                    "step",
                    "key",
                    "trace_index",
                    "messages",
                    "metadata",
                    "search_text",
                    "log_id",
                    "space_id",
                    "spans",
                ],
            )

        for pq_name in all_paths:
            sidecar = _artifact_sidecar(pq_name)
            if sidecar is None:
                continue
            project_name, table = sidecar
            columns = SQLiteStorage._ARTIFACT_PARQUET_TABLES[table]
            parquet_path = TRACKIO_DIR / pq_name
            db_path = TRACKIO_DIR / f"{project_name}{DB_EXT}"
            rows = SQLiteStorage._read_parquet_rows(parquet_path)
            SQLiteStorage.init_db(project_name)
            SQLiteStorage._replace_table_rows(db_path, table, rows, columns)

    @staticmethod
    def get_scheduler():
        """
        Get the scheduler for the database based on the environment variables.
        This applies to both local and Spaces.
        """
        with SQLiteStorage._scheduler_lock:
            if SQLiteStorage._current_scheduler is not None:
                return SQLiteStorage._current_scheduler
            hf_token = os.environ.get("HF_TOKEN")
            dataset_id = os.environ.get("TRACKIO_DATASET_ID")
            space_repo_name = os.environ.get("SPACE_REPO_NAME")
            if dataset_id is not None and space_repo_name is not None:
                warn_dataset_persistence_deprecated()
                scheduler = CommitScheduler(
                    repo_id=dataset_id,
                    repo_type="dataset",
                    folder_path=TRACKIO_DIR,
                    private=True,
                    allow_patterns=[
                        "*.parquet",
                        "*_system.parquet",
                        "*_configs.parquet",
                        "*_traces.parquet",
                        "aux/*.parquet",
                        "media/**/*",
                    ],
                    squash_history=True,
                    token=hf_token,
                    on_before_commit=SQLiteStorage.export_to_parquet,
                )
            else:
                scheduler = DummyCommitScheduler()
            SQLiteStorage._current_scheduler = scheduler
            return scheduler

    @staticmethod
    def log(
        project: str,
        run: str,
        metrics: dict,
        step: int | None = None,
        run_id: str | None = None,
    ):
        """
        Safely log metrics to the database. Before logging, this method will ensure the database exists
        and is set up with the correct tables. It also uses a cross-process lock to prevent
        database locking errors when multiple processes access the same database.

        This method is not used in the latest versions of Trackio (replaced by bulk_log) but
        is kept for backwards compatibility for users who are connecting to a newer version of
        a Trackio Spaces dashboard with an older version of Trackio installed locally.
        """
        db_path = SQLiteStorage.init_db(project)
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                supports_run_ids = SQLiteStorage._supports_run_ids(conn)
                resolved_run_id = run_id or run
                run_col = "run_id" if supports_run_ids else "run_name"
                cursor.execute(
                    f"""
                    SELECT MAX(step) 
                    FROM metrics 
                    WHERE {run_col} = ?
                    """,
                    (resolved_run_id if supports_run_ids else run,),
                )
                last_step = cursor.fetchone()[0]
                current_step = (
                    0
                    if step is None and last_step is None
                    else (step if step is not None else last_step + 1)
                )
                current_timestamp = datetime.now(timezone.utc).isoformat()
                clean_metrics, trace_rows = SQLiteStorage._split_trace_metrics(
                    metrics,
                    run=run,
                    run_id=resolved_run_id,
                    step=current_step,
                    timestamp=current_timestamp,
                    log_id=None,
                    space_id=None,
                )
                if supports_run_ids:
                    cursor.execute(
                        """
                        INSERT INTO metrics
                        (timestamp, run_id, run_name, step, metrics)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            current_timestamp,
                            resolved_run_id,
                            run,
                            current_step,
                            orjson.dumps(serialize_values(clean_metrics)),
                        ),
                    )
                else:
                    cursor.execute(
                        """
                        INSERT INTO metrics
                        (timestamp, run_name, step, metrics)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            current_timestamp,
                            run,
                            current_step,
                            orjson.dumps(serialize_values(clean_metrics)),
                        ),
                    )
                SQLiteStorage._insert_trace_rows(cursor, trace_rows)
                conn.commit()
        SQLiteStorage.write_trace_sessions(project, trace_rows)

    @staticmethod
    def bulk_log(
        project: str,
        run: str,
        metrics_list: list[dict],
        steps: Sequence[int | None] | None = None,
        timestamps: list[str] | None = None,
        config: dict | None = None,
        log_ids: Sequence[str | None] | None = None,
        space_id: str | None = None,
        run_id: str | None = None,
    ):
        """
        Safely log bulk metrics to the database. Before logging, this method will ensure the database exists
        and is set up with the correct tables. It also uses a cross-process lock to prevent
        database locking errors when multiple processes access the same database.
        """
        if not metrics_list:
            return

        if timestamps is None:
            timestamps = [datetime.now(timezone.utc).isoformat()] * len(metrics_list)

        db_path = SQLiteStorage.init_db(project)
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                supports_run_ids = SQLiteStorage._supports_run_ids(conn)
                resolved_run_id = run_id or run

                if steps is None:
                    steps = list(range(len(metrics_list)))
                elif any(s is None for s in steps):
                    run_col = "run_id" if supports_run_ids else "run_name"
                    cursor.execute(
                        f"SELECT MAX(step) FROM metrics WHERE {run_col} = ?",
                        (resolved_run_id if supports_run_ids else run,),
                    )
                    last_step = cursor.fetchone()[0]
                    current_step = 0 if last_step is None else last_step + 1
                    processed_steps = []
                    for step in steps:
                        if step is None:
                            processed_steps.append(current_step)
                            current_step += 1
                        else:
                            processed_steps.append(step)
                    steps = processed_steps

                if len(metrics_list) != len(steps) or len(metrics_list) != len(
                    timestamps
                ):
                    raise ValueError(
                        "metrics_list, steps, and timestamps must have the same length"
                    )

                data = []
                trace_rows = []
                for i, metrics in enumerate(metrics_list):
                    lid = log_ids[i] if log_ids else None
                    clean_metrics, rows = SQLiteStorage._split_trace_metrics(
                        metrics,
                        run=run,
                        run_id=resolved_run_id,
                        step=cast(int, steps[i]),
                        timestamp=timestamps[i],
                        log_id=lid,
                        space_id=space_id,
                    )
                    trace_rows.extend(rows)
                    if supports_run_ids:
                        data.append(
                            (
                                timestamps[i],
                                resolved_run_id,
                                run,
                                steps[i],
                                orjson.dumps(serialize_values(clean_metrics)),
                                lid,
                                space_id,
                            )
                        )
                    else:
                        data.append(
                            (
                                timestamps[i],
                                run,
                                steps[i],
                                orjson.dumps(serialize_values(clean_metrics)),
                                lid,
                                space_id,
                            )
                        )

                if supports_run_ids:
                    cursor.executemany(
                        """
                        INSERT OR IGNORE INTO metrics
                        (timestamp, run_id, run_name, step, metrics, log_id, space_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        data,
                    )
                else:
                    cursor.executemany(
                        """
                        INSERT OR IGNORE INTO metrics
                        (timestamp, run_name, step, metrics, log_id, space_id)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        data,
                    )

                SQLiteStorage._insert_trace_rows(cursor, trace_rows)

                if config:
                    current_timestamp = datetime.now(timezone.utc).isoformat()
                    if "run_id" in SQLiteStorage._table_columns(conn, "configs"):
                        cursor.execute(
                            """
                            INSERT OR REPLACE INTO configs
                            (run_id, run_name, config, created_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            (
                                resolved_run_id,
                                run,
                                orjson.dumps(serialize_values(config)),
                                current_timestamp,
                            ),
                        )
                    else:
                        cursor.execute(
                            """
                            INSERT OR REPLACE INTO configs
                            (run_name, config, created_at)
                            VALUES (?, ?, ?)
                            """,
                            (
                                run,
                                orjson.dumps(serialize_values(config)),
                                current_timestamp,
                            ),
                        )

                conn.commit()
        SQLiteStorage.write_trace_sessions(project, trace_rows)

    @staticmethod
    def bulk_log_system(
        project: str,
        run: str,
        metrics_list: list[dict],
        timestamps: list[str] | None = None,
        log_ids: Sequence[str | None] | None = None,
        space_id: str | None = None,
        run_id: str | None = None,
    ):
        """
        Log system metrics (GPU, etc.) to the database without step numbers.
        These metrics use timestamps for the x-axis instead of steps.
        """
        if not metrics_list:
            return

        if timestamps is None:
            timestamps = [datetime.now(timezone.utc).isoformat()] * len(metrics_list)

        if len(metrics_list) != len(timestamps):
            raise ValueError("metrics_list and timestamps must have the same length")

        db_path = SQLiteStorage.init_db(project)
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                supports_run_ids = SQLiteStorage._supports_run_ids(
                    conn, "system_metrics"
                )
                resolved_run_id = run_id or run
                data = []
                for i, metrics in enumerate(metrics_list):
                    lid = log_ids[i] if log_ids else None
                    if supports_run_ids:
                        data.append(
                            (
                                timestamps[i],
                                resolved_run_id,
                                run,
                                orjson.dumps(serialize_values(metrics)),
                                lid,
                                space_id,
                            )
                        )
                    else:
                        data.append(
                            (
                                timestamps[i],
                                run,
                                orjson.dumps(serialize_values(metrics)),
                                lid,
                                space_id,
                            )
                        )

                if supports_run_ids:
                    cursor.executemany(
                        """
                        INSERT OR IGNORE INTO system_metrics
                        (timestamp, run_id, run_name, metrics, log_id, space_id)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        data,
                    )
                else:
                    cursor.executemany(
                        """
                        INSERT OR IGNORE INTO system_metrics
                        (timestamp, run_name, metrics, log_id, space_id)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        data,
                    )
                conn.commit()

    @staticmethod
    def bulk_alert(
        project: str,
        run: str,
        titles: list[str],
        texts: list[str | None],
        levels: list[str],
        steps: list[int | None],
        timestamps: list[str] | None = None,
        alert_ids: Sequence[str | None] | None = None,
        run_id: str | None = None,
        space_id: str | None = None,
    ):
        if not titles:
            return

        if timestamps is None:
            timestamps = [datetime.now(timezone.utc).isoformat()] * len(titles)

        db_path = SQLiteStorage.init_db(project)
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                supports_run_ids = SQLiteStorage._supports_run_ids(conn, "alerts")
                resolved_run_id = run_id or run
                columns = [
                    "timestamp",
                    "run_name",
                    "title",
                    "text",
                    "level",
                    "step",
                    "alert_id",
                ]
                if supports_run_ids:
                    columns.append("run_id")
                if space_id is not None:
                    columns.append("space_id")
                data = []
                for i in range(len(titles)):
                    row = [
                        timestamps[i],
                        run,
                        titles[i],
                        texts[i],
                        levels[i],
                        steps[i],
                        alert_ids[i] if alert_ids else None,
                    ]
                    if supports_run_ids:
                        row.append(resolved_run_id)
                    if space_id is not None:
                        row.append(space_id)
                    data.append(row)

                cursor.executemany(
                    f"""
                    INSERT OR IGNORE INTO alerts ({", ".join(columns)})
                    VALUES ({", ".join("?" * len(columns))})
                    """,
                    data,
                )
                conn.commit()

    @staticmethod
    def is_iso_timestamp(value: str) -> bool:
        """Whether SQLite reads `value` as a dated ISO 8601 timestamp in time queries."""
        conn = sqlite3.connect(":memory:")
        try:
            return bool(
                conn.execute(
                    "SELECT julianday(?1) IS NOT NULL"
                    " AND ?1 GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
                    (str(value),),
                ).fetchone()[0]
            )
        finally:
            conn.close()

    @staticmethod
    def get_alerts(
        project: str,
        run_name: str | None = None,
        run_id: str | None = None,
        level: str | None = None,
        since: str | None = None,
    ) -> list[dict]:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []

        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                query = (
                    "SELECT timestamp, run_name, title, text, level, step FROM alerts"
                )
                conditions = []
                params = []
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run_name, run_id=run_id, table="alerts"
                )
                if run_identity is not None:
                    conditions.append(f"{run_identity[0]} = ?")
                    params.append(run_identity[1])
                elif run_name is not None or run_id is not None:
                    return []
                if level is not None:
                    conditions.append("level = ?")
                    params.append(level)
                if since is not None:
                    conditions.append("julianday(timestamp) > julianday(?)")
                    params.append(since)
                if conditions:
                    query += " WHERE " + " AND ".join(conditions)
                query += " ORDER BY timestamp DESC"
                cursor.execute(query, params)

                rows = cursor.fetchall()
                return [
                    {
                        "timestamp": row["timestamp"],
                        "run": row["run_name"],
                        "title": row["title"],
                        "text": row["text"],
                        "level": row["level"],
                        "step": row["step"],
                    }
                    for row in rows
                ]
            except sqlite3.OperationalError as e:
                if "no such table: alerts" in str(e):
                    return []
                raise

    @staticmethod
    def get_alert_count(project: str) -> int:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return 0

        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("SELECT COUNT(*) FROM alerts")
                return cursor.fetchone()[0]
            except sqlite3.OperationalError:
                return 0

    @staticmethod
    def _fetch_system_logs_with_cursor(
        cursor: sqlite3.Cursor,
        run_identity: tuple[str, Any],
        max_points: int | None = None,
    ) -> list[dict[str, Any]]:
        cursor.execute(
            f"""
            SELECT timestamp, metrics
            FROM system_metrics
            WHERE {run_identity[0]} = ?
            ORDER BY timestamp, id
            """,
            (run_identity[1],),
        )
        rows = cursor.fetchall()
        rows = SQLiteStorage._subsample_metric_rows(rows, max_points)
        results = []
        for row in rows:
            metrics = orjson.loads(row["metrics"])
            metrics = deserialize_values(metrics)
            metrics["timestamp"] = row["timestamp"]
            results.append(metrics)
        return results

    @staticmethod
    def get_system_logs(
        project: str,
        run: str | None = None,
        run_id: str | None = None,
        max_points: int | None = None,
    ) -> list[dict]:
        """Retrieve system metrics for a specific run. Returns metrics with timestamps (no steps)."""
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []

        cache_key = _system_logs_read_cache_key(project, run, run_id, max_points)
        cached = _system_logs_read_cache_get(db_path, cache_key)
        if cached is not None:
            return cached

        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run, run_id=run_id, table="system_metrics"
                )
                if run_identity is None:
                    logs: list[dict[str, Any]] = []
                else:
                    logs = SQLiteStorage._fetch_system_logs_with_cursor(
                        cursor, run_identity, max_points
                    )
                _system_logs_read_cache_put(db_path, cache_key, logs)
        except sqlite3.OperationalError as e:
            if "no such table: system_metrics" in str(e):
                return []
            raise

        return [{**d} for d in logs]

    @staticmethod
    def get_system_logs_batch(
        project: str,
        runs: list[dict[str, Any]] | None = None,
        max_points: int | None = None,
    ) -> list[dict[str, Any]]:
        if not runs:
            return []
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return [
                {
                    "run": r.get("run"),
                    "run_id": r.get("run_id"),
                    "logs": [],
                }
                for r in runs
            ]

        out: list[dict[str, Any]] = []
        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                for r in runs:
                    run = r.get("run")
                    run_id = r.get("run_id")
                    cache_key = _system_logs_read_cache_key(
                        project, run, run_id, max_points
                    )
                    cached = _system_logs_read_cache_get(db_path, cache_key)
                    if cached is not None:
                        out.append(
                            {
                                "run": run,
                                "run_id": run_id,
                                "logs": cached,
                            }
                        )
                        continue
                    run_identity = SQLiteStorage._resolve_run_identity(
                        conn, run_name=run, run_id=run_id, table="system_metrics"
                    )
                    if run_identity is None:
                        logs = []
                    else:
                        logs = SQLiteStorage._fetch_system_logs_with_cursor(
                            cursor, run_identity, max_points
                        )
                    _system_logs_read_cache_put(db_path, cache_key, logs)
                    out.append(
                        {
                            "run": run,
                            "run_id": run_id,
                            "logs": [{**d} for d in logs],
                        }
                    )
        except sqlite3.OperationalError as e:
            if "no such table: system_metrics" in str(e):
                return [
                    {
                        "run": r.get("run"),
                        "run_id": r.get("run_id"),
                        "logs": [],
                    }
                    for r in runs
                ]
            raise

        return out

    @staticmethod
    def get_all_system_metrics_for_run(
        project: str, run: str | None = None, run_id: str | None = None
    ) -> list[str]:
        """Get all system metric names for a specific project/run."""
        return SQLiteStorage._get_metric_names(
            project,
            run,
            "system_metrics",
            exclude_keys={"timestamp"},
            run_id=run_id,
        )

    @staticmethod
    def has_system_metrics(project: str) -> bool:
        """Check if a project has any system metrics logged."""
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return False

        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("SELECT COUNT(*) FROM system_metrics LIMIT 1")
                count = cursor.fetchone()[0]
                return count > 0
            except sqlite3.OperationalError:
                return False

    @staticmethod
    def get_log_count(
        project: str, run: str | None = None, run_id: str | None = None
    ) -> int:
        SQLiteStorage._ensure_hub_loaded()
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return 0
        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run, run_id=run_id
                )
                if run_identity is None:
                    return 0
                cursor.execute(
                    f"SELECT COUNT(*) FROM metrics WHERE {run_identity[0]} = ?",
                    (run_identity[1],),
                )
                return cursor.fetchone()[0]
        except sqlite3.OperationalError as e:
            if "no such table: metrics" in str(e):
                return 0
            raise

    @staticmethod
    def get_last_step(
        project: str, run: str | None = None, run_id: str | None = None
    ) -> int | None:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None
        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run, run_id=run_id
                )
                if run_identity is None:
                    return None
                cursor.execute(
                    f"SELECT MAX(step) FROM metrics WHERE {run_identity[0]} = ?",
                    (run_identity[1],),
                )
                row = cursor.fetchone()
                return row[0] if row and row[0] is not None else None
        except sqlite3.OperationalError as e:
            if "no such table: metrics" in str(e):
                return None
            raise

    @staticmethod
    def get_tab_availability_flags(project: str) -> dict[str, bool]:
        SQLiteStorage._ensure_hub_loaded()
        flags = {
            "metrics": False,
            "system": False,
            "traces": False,
            "media": False,
            "reports": False,
            "alerts": False,
            "artifacts": False,
        }
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return flags

        def _exists(conn, sql, params=()):
            try:
                cursor = conn.cursor()
                cursor.execute(sql, params)
                return cursor.fetchone() is not None
            except sqlite3.OperationalError:
                return False

        with SQLiteStorage._get_connection(db_path) as conn:
            flags["metrics"] = _exists(
                conn,
                "SELECT 1 FROM metrics "
                "WHERE CAST(metrics AS TEXT) GLOB '*:[0-9]*' "
                "OR CAST(metrics AS TEXT) GLOB '*:-[0-9]*' "
                "OR CAST(metrics AS TEXT) GLOB ? "
                "LIMIT 1",
                ('*"_type":"trackio.histogram"*',),
            )
            flags["media"] = _exists(
                conn,
                "SELECT 1 FROM metrics WHERE "
                "CAST(metrics AS TEXT) GLOB ? "
                "OR CAST(metrics AS TEXT) GLOB ? "
                "OR CAST(metrics AS TEXT) GLOB ? "
                "OR CAST(metrics AS TEXT) GLOB ? "
                "OR CAST(metrics AS TEXT) GLOB ? "
                "OR CAST(metrics AS TEXT) GLOB ? "
                "LIMIT 1",
                (
                    '*"_type":"trackio.image"*',
                    '*"_type":"trackio.video"*',
                    '*"_type":"trackio.audio"*',
                    '*"_type":"trackio.table"*',
                    '*"_type":"trackio.html"*',
                    '*"_type":"trackio.object3d"*',
                ),
            )
            flags["reports"] = _exists(
                conn,
                "SELECT 1 FROM metrics WHERE CAST(metrics AS TEXT) GLOB ? LIMIT 1",
                ('*"_type":"trackio.markdown"*',),
            )
            flags["system"] = _exists(conn, "SELECT 1 FROM system_metrics LIMIT 1")
            flags["traces"] = _exists(conn, "SELECT 1 FROM traces LIMIT 1")
            flags["alerts"] = _exists(conn, "SELECT 1 FROM alerts LIMIT 1")
            flags["artifacts"] = _exists(
                conn, "SELECT 1 FROM artifact_versions LIMIT 1"
            )
        return flags

    @staticmethod
    def _is_scalar_metric_value(value: Any) -> bool:
        return (isinstance(value, int | float) and not isinstance(value, bool)) or (
            isinstance(value, dict) and value.get("_type") == "trackio.histogram"
        )

    @staticmethod
    def _metric_row_signature(
        metrics: dict[str, Any], *, scalar_only: bool = False
    ) -> tuple[str, ...]:
        if scalar_only:
            return tuple(
                sorted(
                    [
                        key
                        for key, value in metrics.items()
                        if type(value) is float
                        or type(value) is int
                        or (
                            type(value) is dict
                            and value.get("_type") == "trackio.histogram"
                        )
                    ]
                )
            )
        return tuple(sorted(metrics))

    @staticmethod
    def _allocate_metric_group_budgets(
        group_sizes: list[int], max_points: int
    ) -> list[int]:
        group_count = len(group_sizes)
        budgets = [0] * group_count
        if group_count == 0 or max_points < 1:
            return budgets
        if sum(group_sizes) <= max_points:
            return list(group_sizes)

        presence_floor = max_points // group_count
        for index, group_size in enumerate(group_sizes):
            budgets[index] = min(group_size, presence_floor)

        for _ in range(_METRIC_BUDGET_REFINEMENT_PASSES):
            remaining_budget = max_points - sum(budgets)
            if remaining_budget < 1:
                break
            demands = [
                group_size - budget
                for group_size, budget in zip(group_sizes, budgets, strict=True)
            ]
            total_demand = sum(demands)
            if total_demand < 1:
                break

            quotas = [remaining_budget * demand / total_demand for demand in demands]
            additions = [int(quota) for quota in quotas]
            leftover = remaining_budget - sum(additions)
            if leftover > 0:
                by_remainder = sorted(
                    range(group_count),
                    key=lambda index: (additions[index] - quotas[index], index),
                )
                for index in by_remainder[:leftover]:
                    additions[index] += 1
            for index in range(group_count):
                budgets[index] = min(
                    group_sizes[index], budgets[index] + additions[index]
                )

        return budgets

    @staticmethod
    def _stable_subsample_metric_group(rows: list[int], max_points: int) -> list[int]:
        if max_points < 1:
            return []
        if len(rows) <= max_points:
            return rows
        if max_points == 1:
            return [rows[-1]]

        stride = 1
        anchored_points = len(rows) - 1
        while (anchored_points + stride - 1) // stride > max_points - 1:
            stride *= 2

        sampled = [rows[index] for index in range(0, len(rows) - 1, stride)]
        sampled.append(rows[-1])
        return sampled

    @staticmethod
    def _sample_metric_row_indices(
        rows: Iterable[Any],
        max_points: int,
        *,
        scalar_only: bool = False,
    ) -> list[int]:
        signature_by_key_order: dict[tuple[str, ...], tuple[str, ...]] = {}
        grouped_indices: dict[tuple[str, ...], list[int]] = {}
        for index, row in enumerate(rows):
            metrics = orjson.loads(row["metrics"])
            key_order = tuple(metrics)
            signature = signature_by_key_order.get(key_order)
            if signature is None:
                signature = SQLiteStorage._metric_row_signature(
                    metrics, scalar_only=scalar_only
                )
                if not scalar_only:
                    signature_by_key_order[key_order] = signature
            if scalar_only and not signature:
                continue
            grouped_indices.setdefault(signature, []).append(index)

        groups = list(grouped_indices.values())
        total_rows = sum(len(group) for group in groups)
        if total_rows <= max_points:
            sampled_indices = [index for group in groups for index in group]
        else:
            budgets = SQLiteStorage._allocate_metric_group_budgets(
                [len(group) for group in groups], max_points
            )
            sampled_indices = [
                index
                for group, budget in zip(groups, budgets, strict=True)
                for index in SQLiteStorage._stable_subsample_metric_group(group, budget)
            ]
        sampled_indices.sort()
        return sampled_indices

    @staticmethod
    def _subsample_metric_rows(
        rows: list[Any],
        max_points: int | None,
        *,
        scalar_only: bool = False,
    ) -> list[Any]:
        if max_points is None or max_points < 1 or len(rows) <= max_points:
            return rows

        sampled_indices = SQLiteStorage._sample_metric_row_indices(
            rows, max_points, scalar_only=scalar_only
        )
        return [rows[index] for index in sampled_indices]

    @staticmethod
    def _metric_rows_to_log_dicts(
        rows: Iterable[Any],
        *,
        scalar_only: bool = False,
    ) -> list[dict[str, Any]]:
        results = []
        for row in rows:
            metrics = orjson.loads(row["metrics"])
            if scalar_only:
                metrics = {
                    key: value
                    for key, value in metrics.items()
                    if SQLiteStorage._is_scalar_metric_value(value)
                }
            else:
                metrics = deserialize_values(metrics)
            metrics["timestamp"] = row["timestamp"]
            metrics["step"] = row["step"]
            results.append(metrics)
        return results

    @staticmethod
    def _scan_metric_row_batches(
        cursor: sqlite3.Cursor,
        batch: list[Any],
        row_ids: array,
    ) -> Generator[list[Any], None, None]:
        while batch:
            row_ids.extend(map(_METRIC_ROW_ID, batch))
            yield batch
            batch = cursor.fetchmany(_METRIC_ROW_FETCH_CHUNK_SIZE)

    @staticmethod
    def _fetch_metric_logs_with_cursor(
        cursor: sqlite3.Cursor,
        run_identity: tuple[str, Any],
        max_points: int | None,
        *,
        scalar_only: bool = False,
    ) -> list[dict[str, Any]]:
        select_run_rows = f"""
            SELECT id, timestamp, step, metrics
            FROM metrics
            WHERE {run_identity[0]} = ?
            ORDER BY timestamp, id
            """
        if max_points is None or max_points < 1:
            cursor.execute(select_run_rows, (run_identity[1],))
            return SQLiteStorage._metric_rows_to_log_dicts(
                cursor, scalar_only=scalar_only
            )

        connection = cursor.connection
        owns_transaction = not connection.in_transaction
        if owns_transaction:
            cursor.execute("BEGIN")
        try:
            cursor.execute(select_run_rows, (run_identity[1],))
            return SQLiteStorage._sample_metric_logs_from_cursor(
                cursor, max_points, scalar_only=scalar_only
            )
        finally:
            if owns_transaction:
                connection.rollback()

    @staticmethod
    def _sample_metric_logs_from_cursor(
        cursor: sqlite3.Cursor,
        max_points: int,
        *,
        scalar_only: bool = False,
    ) -> list[dict[str, Any]]:
        head = cursor.fetchmany(max_points + 1)
        if len(head) <= max_points:
            return SQLiteStorage._metric_rows_to_log_dicts(
                head, scalar_only=scalar_only
            )

        row_ids = array("q")
        scanned_rows = chain.from_iterable(
            SQLiteStorage._scan_metric_row_batches(cursor, head, row_ids)
        )
        del head
        sampled_ids = [
            row_ids[index]
            for index in SQLiteStorage._sample_metric_row_indices(
                scanned_rows, max_points, scalar_only=scalar_only
            )
        ]
        logs: list[dict[str, Any]] = []
        for start in range(0, len(sampled_ids), _METRIC_ROW_FETCH_CHUNK_SIZE):
            chunk = sampled_ids[start : start + _METRIC_ROW_FETCH_CHUNK_SIZE]
            cursor.execute(
                f"""
                SELECT id, timestamp, step, metrics
                FROM metrics
                WHERE id IN ({",".join("?" * len(chunk))})
                """,
                chunk,
            )
            rows_by_id = {row["id"]: row for row in cursor}
            logs.extend(
                SQLiteStorage._metric_rows_to_log_dicts(
                    (rows_by_id[row_id] for row_id in chunk if row_id in rows_by_id),
                    scalar_only=scalar_only,
                )
            )
        return logs

    @staticmethod
    def _metric_rows_fingerprint(
        cursor: sqlite3.Cursor, run_identity: tuple[str, Any]
    ) -> tuple[Any, ...]:
        cursor.execute(
            f"""
            SELECT COUNT(*), MIN(id), MAX(id)
            FROM metrics
            WHERE {run_identity[0]} = ?
            """,
            (run_identity[1],),
        )
        row_count, first_id, last_id = cursor.fetchone()
        if not row_count:
            return (*run_identity, 0, None, None, None)
        cursor.execute("SELECT run_name FROM metrics WHERE id = ?", (last_id,))
        last_row = cursor.fetchone()
        return (
            *run_identity,
            row_count,
            first_id,
            last_id,
            last_row[0] if last_row else None,
        )

    @staticmethod
    def _fetch_metric_logs_reusing_unchanged(
        cursor: sqlite3.Cursor,
        db_path: Path,
        cache_key: tuple[Any, ...],
        run_identity: tuple[str, Any],
        max_points: int | None,
        *,
        scalar_only: bool = False,
    ) -> list[dict[str, Any]]:
        if not _local_logs_read_cache_enabled():
            return SQLiteStorage._fetch_metric_logs_with_cursor(
                cursor, run_identity, max_points, scalar_only=scalar_only
            )

        connection = cursor.connection
        owns_transaction = not connection.in_transaction
        if owns_transaction:
            cursor.execute("BEGIN")
        try:
            fingerprint = SQLiteStorage._metric_rows_fingerprint(cursor, run_identity)
            cached = _local_logs_read_cache_get(db_path, cache_key, fingerprint)
            if cached is not None:
                return cached
            logs = SQLiteStorage._fetch_metric_logs_with_cursor(
                cursor, run_identity, max_points, scalar_only=scalar_only
            )
            _local_logs_read_cache_put(db_path, cache_key, fingerprint, logs)
            return logs
        finally:
            if owns_transaction:
                connection.rollback()

    @staticmethod
    def get_logs(
        project: str,
        run: str | None = None,
        max_points: int | None = None,
        run_id: str | None = None,
        scalar_only: bool = False,
    ) -> list[dict]:
        """Retrieve logs for a specific run. Logs include the step count (int) and the timestamp (datetime object)."""
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []

        cache_key = _logs_read_cache_key(
            project, run, run_id, max_points, scalar_only=scalar_only
        )
        cached = _logs_read_cache_get(db_path, cache_key)
        if cached is not None:
            return cached

        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run, run_id=run_id
                )
                if run_identity is None:
                    logs: list[dict[str, Any]] = []
                else:
                    logs = SQLiteStorage._fetch_metric_logs_reusing_unchanged(
                        cursor,
                        db_path,
                        cache_key,
                        run_identity,
                        max_points,
                        scalar_only=scalar_only,
                    )
                _logs_read_cache_put(db_path, cache_key, logs)
        except sqlite3.OperationalError as e:
            if "no such table: metrics" in str(e):
                return []
            raise

        return [{**d} for d in logs]

    @staticmethod
    def get_logs_batch(
        project: str,
        runs: list[dict[str, Any]] | None = None,
        max_points: int | None = None,
        scalar_only: bool = False,
    ) -> list[dict[str, Any]]:
        if not runs:
            return []
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return [
                {
                    "run": r.get("run"),
                    "run_id": r.get("run_id"),
                    "logs": [],
                }
                for r in runs
            ]

        out: list[dict[str, Any]] = []
        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                for r in runs:
                    run = r.get("run")
                    run_id = r.get("run_id")
                    cache_key = _logs_read_cache_key(
                        project, run, run_id, max_points, scalar_only=scalar_only
                    )
                    cached = _logs_read_cache_get(db_path, cache_key)
                    if cached is not None:
                        out.append(
                            {
                                "run": run,
                                "run_id": run_id,
                                "logs": cached,
                            }
                        )
                        continue
                    run_identity = SQLiteStorage._resolve_run_identity(
                        conn, run_name=run, run_id=run_id
                    )
                    if run_identity is None:
                        logs = []
                    else:
                        logs = SQLiteStorage._fetch_metric_logs_reusing_unchanged(
                            cursor,
                            db_path,
                            cache_key,
                            run_identity,
                            max_points,
                            scalar_only=scalar_only,
                        )
                    _logs_read_cache_put(db_path, cache_key, logs)
                    out.append(
                        {
                            "run": run,
                            "run_id": run_id,
                            "logs": [{**d} for d in logs],
                        }
                    )
        except sqlite3.OperationalError as e:
            if "no such table: metrics" in str(e):
                return [
                    {
                        "run": r.get("run"),
                        "run_id": r.get("run_id"),
                        "logs": [],
                    }
                    for r in runs
                ]
            raise

        return out

    @staticmethod
    def _is_trace_payload(value: Any) -> bool:
        return isinstance(value, dict) and value.get("_type") == TRACE_PAYLOAD_TYPE

    @staticmethod
    def _split_trace_metrics(
        metrics: dict,
        *,
        run: str,
        run_id: str,
        step: int,
        timestamp: str,
        log_id: str | None,
        space_id: str | None,
    ) -> tuple[dict, list[dict[str, Any]]]:
        clean_metrics = {}
        trace_rows: list[dict[str, Any]] = []

        for key, value in metrics.items():
            is_list = isinstance(value, list)
            candidates = value if is_list else [value]
            traces_for_key = [
                (index if is_list else None, candidate)
                for index, candidate in enumerate(candidates)
                if SQLiteStorage._is_trace_payload(candidate)
            ]
            if not traces_for_key:
                clean_metrics[key] = value
                continue

            if is_list:
                non_trace_items = [
                    candidate
                    for candidate in candidates
                    if not SQLiteStorage._is_trace_payload(candidate)
                ]
                if non_trace_items:
                    clean_metrics[key] = non_trace_items

            for trace_index, trace in traces_for_key:
                trace_id_parts = [run_id or run, log_id or uuid.uuid4().hex, key]
                if trace_index is not None:
                    trace_id_parts.append(str(trace_index))
                trace_record = {
                    "id": ":".join(str(part) for part in trace_id_parts),
                    "run_id": run_id,
                    "timestamp": timestamp,
                    "run_name": run,
                    "step": step,
                    "key": key,
                    "trace_index": trace_index,
                    "messages": trace.get("messages", []),
                    "metadata": trace.get("metadata", {}),
                    "spans": trace.get("spans", []),
                    "log_id": log_id,
                    "space_id": space_id,
                }
                trace_record["search_text"] = (
                    f"{trace_record['id']} {key} "
                    f"{SQLiteStorage._flatten_trace_search_text(trace_record)}"
                ).lower()
                trace_rows.append(trace_record)

        return clean_metrics, trace_rows

    @staticmethod
    def _insert_trace_rows(cursor: sqlite3.Cursor, trace_rows: list[dict[str, Any]]):
        if not trace_rows:
            return
        cursor.executemany(
            """
            INSERT OR IGNORE INTO traces
            (id, run_id, timestamp, run_name, step, key, trace_index, messages, metadata, search_text, log_id, space_id, spans)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    row["id"],
                    row["run_id"],
                    row["timestamp"],
                    row["run_name"],
                    row["step"],
                    row["key"],
                    row["trace_index"],
                    orjson.dumps(serialize_values(row["messages"])),
                    orjson.dumps(serialize_values(row["metadata"])),
                    row["search_text"],
                    row["log_id"],
                    row["space_id"],
                    orjson.dumps(serialize_values(row["spans"])),
                )
                for row in trace_rows
            ],
        )

    @staticmethod
    def write_trace_sessions(project: str, trace_rows: list[dict[str, Any]]) -> int:
        """Write each trace as an STS session file so the Hub can render it.

        These files are a rendering artifact, never the source of truth: the
        `traces` table stays authoritative and is what every Trackio reader
        queries. A failure here must not take a `log()` call down with it.
        """
        if not trace_rows:
            return 0
        from trackio import agent_sessions as sessions  # noqa: PLC4015

        sessions_dir = project_trace_sessions_dir(project)
        written = 0
        for row in trace_rows:
            try:
                run_dir = sessions_dir / sessions.safe_id(row.get("run_name") or "run")
                path = run_dir / sessions.trace_session_filename(row.get("id"))
                sessions.write_session(
                    path, sessions.trace_to_records(row, project=project)
                )
                written += 1
            except Exception as e:
                _emit_nonfatal_warning(
                    f"Could not write trace session file for trace "
                    f"{row.get('id')!r}: {e}"
                )
        return written

    @staticmethod
    def _flatten_trace_search_text(trace: dict[str, Any]) -> str:
        """Flatten a trace into the text that backs trace search.

        Span `input` and `output` payloads are deliberately excluded: they
        routinely repeat the whole conversation for every generation, so
        indexing them can multiply a trace's on-disk size several times over
        for little search value.
        """
        parts: list[str] = []

        def visit(value: Any):
            if value is None:
                return
            if isinstance(value, dict):
                for nested in value.values():
                    visit(nested)
                return
            if isinstance(value, list):
                for nested in value:
                    visit(nested)
                return
            parts.append(str(value))

        visit(trace.get("messages", []))
        visit(trace.get("metadata", {}))
        for span in trace.get("spans") or []:
            if not isinstance(span, dict):
                visit(span)
                continue
            for field in SEARCHABLE_SPAN_FIELDS:
                visit(span.get(field))
        return " ".join(parts).lower()

    @staticmethod
    def _extract_traces_from_logs(
        logs: list[dict[str, Any]],
        run: str | None,
        run_id: str | None,
    ) -> list[dict[str, Any]]:
        traces: list[dict[str, Any]] = []

        for log in logs:
            step = log.get("step")
            timestamp = log.get("timestamp")
            for key, value in log.items():
                if key in {"step", "timestamp"}:
                    continue

                candidates = value if isinstance(value, list) else [value]
                for index, candidate in enumerate(candidates):
                    if (
                        not isinstance(candidate, dict)
                        or candidate.get("_type") != "trackio.trace"
                    ):
                        continue

                    trace_index = index if isinstance(value, list) else None
                    trace_id_parts = [run_id or run or "run", str(step), key]
                    if trace_index is not None:
                        trace_id_parts.append(str(trace_index))

                    trace_record = {
                        "id": ":".join(trace_id_parts),
                        "key": key,
                        "index": trace_index,
                        "run": run,
                        "run_id": run_id,
                        "step": step,
                        "timestamp": timestamp,
                        "messages": candidate.get("messages", []),
                        "metadata": candidate.get("metadata", {}),
                        "spans": candidate.get("spans", []),
                    }
                    trace_record["_search_text"] = (
                        f"{trace_record['id']} {key} "
                        f"{SQLiteStorage._flatten_trace_search_text(trace_record)}"
                    ).lower()
                    traces.append(trace_record)

        return traces

    @staticmethod
    def _sort_traces(
        traces: list[dict[str, Any]], sort: str | None
    ) -> list[dict[str, Any]]:
        sort_key = sort or "request_time_desc"
        if sort_key == "step_asc":
            return sorted(traces, key=lambda trace: trace.get("step") or 0)
        if sort_key == "step_desc":
            return sorted(
                traces, key=lambda trace: trace.get("step") or 0, reverse=True
            )
        if sort_key == "request_time_asc":
            return sorted(traces, key=lambda trace: trace.get("timestamp") or "")
        return sorted(
            traces, key=lambda trace: trace.get("timestamp") or "", reverse=True
        )

    @staticmethod
    def get_traces(
        project: str,
        run: str | None = None,
        search: str | None = None,
        sort: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        run_id: str | None = None,
        step: int | None = None,
    ) -> list[dict[str, Any]]:
        try:
            offset = max(0, int(offset or 0))
        except (TypeError, ValueError):
            offset = 0
        if limit is not None:
            try:
                limit = max(0, int(limit))
            except (TypeError, ValueError):
                limit = None

        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []

        order_by = {
            "step_asc": "step ASC, timestamp ASC, id ASC",
            "step_desc": "step DESC, timestamp DESC, id DESC",
            "request_time_asc": "timestamp ASC, id ASC",
            "request_time_desc": "timestamp DESC, id DESC",
        }.get(sort or "request_time_desc", "timestamp DESC, id DESC")

        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run, run_id=run_id, table="traces"
                )
                if run_identity is None:
                    return []

                where = [f"{run_identity[0]} = ?"]
                params: list[Any] = [run_identity[1]]
                if step is not None:
                    where.append("step = ?")
                    params.append(step)
                if search:
                    needle = search.strip().lower()
                    if needle:
                        where.append("search_text LIKE ?")
                        params.append(f"%{needle}%")

                has_spans = "spans" in SQLiteStorage._table_columns(conn, "traces")
                spans_select = ", spans" if has_spans else ""
                query = f"""
                    SELECT id, key, trace_index, run_name, run_id, step, timestamp, messages, metadata{spans_select}
                    FROM traces
                    WHERE {" AND ".join(where)}
                    ORDER BY {order_by}
                """
                if limit is not None:
                    query += " LIMIT ?"
                    params.append(limit)
                if offset > 0:
                    if limit is None:
                        query += " LIMIT -1"
                    query += " OFFSET ?"
                    params.append(offset)

                cursor = conn.cursor()
                cursor.execute(query, params)
                rows = cursor.fetchall()
        except sqlite3.OperationalError as e:
            if "no such table: traces" in str(e):
                return []
            raise

        return [
            {
                "id": row["id"],
                "key": row["key"],
                "index": row["trace_index"],
                "run": row["run_name"],
                "run_id": row["run_id"],
                "step": row["step"],
                "timestamp": row["timestamp"],
                "messages": deserialize_values(orjson.loads(row["messages"])),
                "metadata": deserialize_values(orjson.loads(row["metadata"])),
                "spans": (
                    deserialize_values(orjson.loads(row["spans"]))
                    if "spans" in row.keys()
                    else []
                ),
            }
            for row in rows
        ]

    @staticmethod
    def get_trace_steps(
        project: str,
        run: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Return per-step trace counts and total for a run.

        Returns: {"total": int, "steps": [{"step": int, "count": int}, ...]}
        Steps are returned in ascending order.
        """
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return {"total": 0, "steps": []}

        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run, run_id=run_id, table="traces"
                )
                if run_identity is None:
                    return {"total": 0, "steps": []}
                cursor = conn.cursor()
                cursor.execute(
                    f"""
                    SELECT step, COUNT(*) AS c
                    FROM traces
                    WHERE {run_identity[0]} = ?
                    GROUP BY step
                    ORDER BY step ASC
                    """,
                    (run_identity[1],),
                )
                rows = cursor.fetchall()
        except sqlite3.OperationalError as e:
            if "no such table: traces" in str(e):
                return {"total": 0, "steps": []}
            raise

        steps = [{"step": row["step"], "count": row["c"]} for row in rows]
        total = sum(item["count"] for item in steps)
        return {"total": total, "steps": steps}

    @staticmethod
    def load_from_dataset():
        """Hydrate the local trackio dir from the configured remote.

        Wrapped in a per-thread reentrancy guard (`_dataset_loading.active`)
        because the import path re-enters via `import_from_parquet` ->
        `init_db` -> `_ensure_hub_loaded`, and the scheduler lock held during
        import is not reentrant.
        """
        if getattr(SQLiteStorage._dataset_loading, "active", False):
            return
        SQLiteStorage._dataset_loading.active = True
        try:
            SQLiteStorage._load_from_dataset_impl()
        finally:
            SQLiteStorage._dataset_loading.active = False

    @staticmethod
    def _load_from_dataset_impl():
        """Download the remote files, then import them, at most once each.

        Three class flags coordinate this across calls:
        - `_dataset_remote_synced`: the remote listing + download has run; kept
          across calls so a retry never re-hits the Hub.
        - `_dataset_import_pending`: files were downloaded but not yet imported
          into SQLite; stays True until `import_from_parquet` succeeds, so a
          transient import failure is retried on the next access.
        - `_dataset_import_attempted`: the load has run to completion (or been
          short-circuited); gates `_ensure_hub_loaded` and `export_to_parquet`.
        """
        bucket_id = os.environ.get("TRACKIO_BUCKET_ID")
        if bucket_id is not None:
            if not SQLiteStorage._dataset_import_attempted:
                SQLiteStorage._dataset_import_attempted = True
                from trackio import fragments
                from trackio.bucket_storage import download_bucket_to_trackio_dir

                try:
                    download_bucket_to_trackio_dir(bucket_id)
                except Exception:
                    pass
                try:
                    fragments.import_inbox_from_bucket(bucket_id)
                except Exception:
                    pass
                try:
                    fragments.import_inbox_dir()
                except Exception:
                    pass
            return
        dataset_id = os.environ.get("TRACKIO_DATASET_ID")
        space_repo_name = os.environ.get("SPACE_REPO_NAME")
        if dataset_id is not None and space_repo_name is not None:
            warn_dataset_persistence_deprecated()
            hfapi = hf.HfApi()
            if not TRACKIO_DIR.exists():
                TRACKIO_DIR.mkdir(parents=True, exist_ok=True)
            with SQLiteStorage.get_scheduler().lock:
                if not SQLiteStorage._dataset_remote_synced:
                    try:
                        files = hfapi.list_repo_files(dataset_id, repo_type="dataset")
                        for file in files:
                            if not (
                                file.endswith(".parquet") or file.startswith("media/")
                            ):
                                continue
                            if (TRACKIO_DIR / file).exists():
                                continue
                            hf.hf_hub_download(
                                dataset_id,
                                file,
                                repo_type="dataset",
                                local_dir=TRACKIO_DIR,
                            )
                            SQLiteStorage._dataset_import_pending = True
                    except hf.errors.EntryNotFoundError:
                        pass
                    except hf.errors.RepositoryNotFoundError:
                        pass
                    SQLiteStorage._dataset_remote_synced = True
                if SQLiteStorage._dataset_import_pending:
                    try:
                        SQLiteStorage.import_from_parquet()
                        SQLiteStorage._dataset_import_pending = False
                    except Exception as e:
                        _emit_nonfatal_warning(
                            f"trackio could not import downloaded dataset files; "
                            f"will retry on the next access: {e}"
                        )
                        return
        SQLiteStorage._dataset_import_attempted = True

    @staticmethod
    def _ensure_hub_loaded():
        if not SQLiteStorage._dataset_import_attempted:
            SQLiteStorage.load_from_dataset()

    @staticmethod
    def get_projects() -> list[str]:
        """
        Get list of all projects by scanning the database files in the trackio directory.
        """
        SQLiteStorage._ensure_hub_loaded()

        projects: set[str] = set()
        if not TRACKIO_DIR.exists():
            return []

        for db_file in TRACKIO_DIR.glob(f"*{DB_EXT}"):
            project_name = db_file.stem
            projects.add(project_name)
        return sorted(projects)

    @staticmethod
    def get_runs(project: str) -> list[str]:
        """Get list of all runs for a project, ordered by creation time."""
        return cast(
            "list[str]",
            [record["name"] for record in SQLiteStorage.get_run_records(project)],
        )

    @staticmethod
    def _validate_read_only_query(query: str) -> str:
        normalized = query.strip().rstrip(";").strip()
        if not normalized:
            raise ValueError("Query cannot be empty.")
        if not normalized.lower().startswith(_READ_ONLY_QUERY_PREFIXES):
            raise ValueError(
                "Only read-only SELECT, WITH, and safe PRAGMA queries are supported."
            )
        return normalized

    @staticmethod
    def _query_authorizer(
        action_code: int,
        arg1: str | None,
        arg2: str | None,
        db_name: str | None,
        source: str | None,
    ) -> int:
        del db_name, source
        if action_code in {
            sqlite3.SQLITE_SELECT,
            sqlite3.SQLITE_READ,
            sqlite3.SQLITE_FUNCTION,
        }:
            return sqlite3.SQLITE_OK
        pragma_code = getattr(sqlite3, "SQLITE_PRAGMA", None)
        if action_code == pragma_code:
            pragma_name = (arg1 or "").lower()
            if pragma_name in _READ_ONLY_PRAGMAS:
                return sqlite3.SQLITE_OK
            if pragma_name in _READ_ONLY_VALUE_PRAGMAS and arg2 is None:
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    @staticmethod
    def _normalize_query_value(value: Any) -> Any:
        if isinstance(value, (bytes, bytearray, memoryview)):
            raw = bytes(value)
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                return raw.hex()
        return value

    @staticmethod
    def query_project(
        project: str, query: str, max_rows: int = _QUERY_MAX_ROWS
    ) -> dict[str, Any]:
        SQLiteStorage._ensure_hub_loaded()
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            raise FileNotFoundError(f"Project '{project}' not found.")

        normalized_query = SQLiteStorage._validate_read_only_query(query)
        with SQLiteStorage._get_connection(db_path) as conn:
            conn.set_authorizer(SQLiteStorage._query_authorizer)
            try:
                cursor = conn.cursor()
                cursor.execute(normalized_query)
                description = cursor.description or []
                columns = [column[0] for column in description]
                fetched = cursor.fetchmany(max_rows + 1)
                if len(fetched) > max_rows:
                    raise ValueError(
                        f"Query returned more than {max_rows} rows. "
                        "Refine the query or add a LIMIT clause."
                    )
                rows = [
                    {
                        column: SQLiteStorage._normalize_query_value(row[column])
                        for column in columns
                    }
                    for row in fetched
                ]
            except sqlite3.DatabaseError as e:
                raise ValueError(str(e)) from e
            finally:
                conn.set_authorizer(None)

        return {
            "project": project,
            "query": normalized_query,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
        }

    @staticmethod
    def get_max_steps_for_runs(project: str) -> dict[str, int]:
        """Get the maximum step for each run in a project."""
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return {}

        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                if SQLiteStorage._supports_run_ids(conn):
                    cursor.execute(
                        """
                        SELECT run_name, run_id, MAX(step) as max_step
                        FROM metrics
                        GROUP BY run_id, run_name
                        """
                    )
                    results = {}
                    for row in cursor.fetchall():
                        results[row["run_id"]] = row["max_step"]
                    return results

                cursor.execute(
                    """
                    SELECT run_name, MAX(step) as max_step
                    FROM metrics
                    GROUP BY run_name
                    """
                )

                results = {}
                for row in cursor.fetchall():
                    results[row["run_name"]] = row["max_step"]

                return results
        except sqlite3.OperationalError as e:
            if "no such table: metrics" in str(e):
                return {}
            raise

    @staticmethod
    def get_max_step_for_run(
        project: str, run: str | None = None, run_id: str | None = None
    ) -> int | None:
        """Get the maximum step for a specific run, or None if no logs exist."""
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None

        try:
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run, run_id=run_id
                )
                if run_identity is None:
                    return None
                cursor.execute(
                    f"SELECT MAX(step) FROM metrics WHERE {run_identity[0]} = ?",
                    (run_identity[1],),
                )
                result = cursor.fetchone()[0]
                return result
        except sqlite3.OperationalError as e:
            if "no such table: metrics" in str(e):
                return None
            raise

    @staticmethod
    def get_run_config(
        project: str, run: str | None = None, run_id: str | None = None
    ) -> dict | None:
        """Get configuration for a specific run."""
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None

        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run, run_id=run_id, table="metrics"
                )
                if run_identity is None:
                    return None
                config_col = (
                    "run_id"
                    if "run_id" in SQLiteStorage._table_columns(conn, "configs")
                    else "run_name"
                )
                cursor.execute(
                    f"""
                    SELECT config FROM configs WHERE {config_col} = ?
                    """,
                    (run_identity[1],),
                )

                row = cursor.fetchone()
                if row:
                    config = orjson.loads(row["config"])
                    return deserialize_values(config)
                return None
            except sqlite3.OperationalError as e:
                if "no such table: configs" in str(e):
                    return None
                raise

    @staticmethod
    def _run_name_still_in_use(cursor, run_name, excluding_run_id) -> bool:
        """Whether another run (a metrics run, or a link row with a different
        run_id) still claims `run_name` — used to decide whether legacy
        NULL-run_id artifact rows matching the name can be safely detached."""
        try:
            if cursor.execute(
                "SELECT 1 FROM metrics WHERE run_name = ? AND run_id != ? LIMIT 1",
                (run_name, excluding_run_id),
            ).fetchone():
                return True
        except sqlite3.OperationalError:
            pass
        try:
            if cursor.execute(
                "SELECT 1 FROM run_artifact_links "
                "WHERE run_name = ? AND run_id IS NOT NULL AND run_id != ? "
                "LIMIT 1",
                (run_name, excluding_run_id),
            ).fetchone():
                return True
        except sqlite3.OperationalError:
            pass
        try:
            if cursor.execute(
                "SELECT 1 FROM external_run_artifact_links "
                "WHERE run_name = ? AND run_id IS NOT NULL AND run_id != ? "
                "LIMIT 1",
                (run_name, excluding_run_id),
            ).fetchone():
                return True
        except sqlite3.OperationalError:
            pass
        return False

    @staticmethod
    def _artifact_only_run_identity(
        conn: sqlite3.Connection, run_name: str | None, run_id: str | None
    ) -> tuple[str, str] | None:
        """Identity of a run that exists only in artifact links (no metrics
        rows), so that such runs can still be deleted or renamed."""
        cursor = conn.cursor()
        for table in ("run_artifact_links", "external_run_artifact_links"):
            try:
                if (
                    run_id is not None
                    and cursor.execute(
                        f"SELECT 1 FROM {table} WHERE run_id = ? LIMIT 1",
                        (run_id,),
                    ).fetchone()
                ):
                    return ("run_id", run_id)
                if (
                    run_name is not None
                    and cursor.execute(
                        f"SELECT 1 FROM {table} WHERE run_name = ? LIMIT 1",
                        (run_name,),
                    ).fetchone()
                ):
                    return ("run_name", run_name)
            except sqlite3.OperationalError:
                continue
        return None

    @staticmethod
    def _detach_run_artifact_refs(cursor, id_col: str, id_val, run_name) -> None:
        """Delete a run's artifact links and clear producer references on its
        artifact versions. Legacy rows that predate run ids (NULL run_id) are
        only detached by name when no other run still claims that name."""
        legacy_cleanup = (
            id_col == "run_id"
            and run_name is not None
            and not SQLiteStorage._run_name_still_in_use(cursor, run_name, id_val)
        )
        try:
            cursor.execute(
                f"DELETE FROM run_artifact_links WHERE {id_col} = ?",
                (id_val,),
            )
            if legacy_cleanup:
                cursor.execute(
                    "DELETE FROM run_artifact_links "
                    "WHERE run_id IS NULL AND run_name = ?",
                    (run_name,),
                )
        except sqlite3.OperationalError:
            pass
        try:
            cursor.execute(
                f"DELETE FROM external_run_artifact_links WHERE {id_col} = ?",
                (id_val,),
            )
            if legacy_cleanup:
                cursor.execute(
                    "DELETE FROM external_run_artifact_links "
                    "WHERE run_id IS NULL AND run_name = ?",
                    (run_name,),
                )
        except sqlite3.OperationalError:
            pass
        try:
            producer_col = (
                "producer_run_id" if id_col == "run_id" else "producer_run_name"
            )
            cursor.execute(
                "UPDATE artifact_versions SET producer_run_id = NULL, "
                f"producer_run_name = NULL WHERE {producer_col} = ?",
                (id_val,),
            )
            if legacy_cleanup:
                cursor.execute(
                    "UPDATE artifact_versions SET producer_run_id = NULL, "
                    "producer_run_name = NULL "
                    "WHERE producer_run_id IS NULL AND producer_run_name = ?",
                    (run_name,),
                )
        except sqlite3.OperationalError:
            pass

    @staticmethod
    def delete_run(project: str, run: str | None, run_id: str | None = None) -> bool:
        """Delete a run from the database (metrics, config, system_metrics,
        alerts, traces, and artifact links). Artifact versions produced by the
        run are kept but their producer reference is cleared."""
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return False

        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                try:
                    run_identity = SQLiteStorage._resolve_run_identity(
                        conn, run_name=run, run_id=run_id
                    )
                    if run_identity is None:
                        run_identity = SQLiteStorage._artifact_only_run_identity(
                            conn, run, run_id
                        )
                    if run_identity is None:
                        return False
                    cursor.execute(
                        f"DELETE FROM metrics WHERE {run_identity[0]} = ?",
                        (run_identity[1],),
                    )
                    config_identity = SQLiteStorage._resolve_run_identity(
                        conn, run_name=run, run_id=run_id, table="configs"
                    )
                    if config_identity is not None:
                        cursor.execute(
                            f"DELETE FROM configs WHERE {config_identity[0]} = ?",
                            (config_identity[1],),
                        )
                    try:
                        cursor.execute(
                            f"DELETE FROM system_metrics WHERE {run_identity[0]} = ?",
                            (run_identity[1],),
                        )
                    except sqlite3.OperationalError:
                        pass
                    try:
                        cursor.execute(
                            f"DELETE FROM alerts WHERE {run_identity[0]} = ?",
                            (run_identity[1],),
                        )
                    except sqlite3.OperationalError:
                        pass
                    try:
                        trace_identity = SQLiteStorage._resolve_run_identity(
                            conn, run_name=run, run_id=run_id, table="traces"
                        )
                        if trace_identity is not None:
                            cursor.execute(
                                f"DELETE FROM traces WHERE {trace_identity[0]} = ?",
                                (trace_identity[1],),
                            )
                    except sqlite3.OperationalError:
                        pass
                    SQLiteStorage._detach_run_artifact_refs(
                        cursor, run_identity[0], run_identity[1], run
                    )
                    conn.commit()
                    return True
                except sqlite3.Error:
                    return False

    @staticmethod
    def _update_media_paths(obj, old_prefix, new_prefix):
        """Update media file paths in nested data structures."""
        if isinstance(obj, dict):
            if obj.get("_type") in [
                "trackio.image",
                "trackio.video",
                "trackio.audio",
                "trackio.html",
                "trackio.object3d",
            ]:
                old_path = obj.get("file_path", "")
                if isinstance(old_path, str):
                    normalized_path = old_path.replace("\\", "/")
                    if normalized_path.startswith(old_prefix):
                        new_path = normalized_path.replace(old_prefix, new_prefix, 1)
                        return {**obj, "file_path": new_path}
            return {
                key: SQLiteStorage._update_media_paths(value, old_prefix, new_prefix)
                for key, value in obj.items()
            }
        elif isinstance(obj, list):
            return [
                SQLiteStorage._update_media_paths(item, old_prefix, new_prefix)
                for item in obj
            ]
        return obj

    @staticmethod
    def _rewrite_metrics_rows(
        metrics_rows,
        new_run_name,
        old_prefix,
        new_prefix,
        include_run_id=False,
        extra_columns: tuple[str, ...] = (),
    ):
        """Deserialize metrics rows, update media paths, and reserialize."""
        result = []
        for row in metrics_rows:
            metrics_data = orjson.loads(row["metrics"])
            metrics_deserialized = deserialize_values(metrics_data)
            updated = SQLiteStorage._update_media_paths(
                metrics_deserialized, old_prefix, new_prefix
            )
            values = (
                row["timestamp"],
                new_run_name,
                row["step"],
                orjson.dumps(serialize_values(updated)),
            )
            if include_run_id:
                values = values + (row["run_id"],)
            values = values + tuple(row[col] for col in extra_columns)
            result.append(values)
        return result

    @staticmethod
    def _sync_columns(
        source_conn: sqlite3.Connection, target_conn: sqlite3.Connection, table: str
    ) -> tuple[str, ...]:
        """
        Columns that track pending uploads and retry deduplication for a row and
        exist on both sides of a move, so they can be carried across with it.
        """
        source_columns = SQLiteStorage._table_columns(source_conn, table)
        target_columns = SQLiteStorage._table_columns(target_conn, table)
        return tuple(
            col
            for col in ("log_id", "space_id")
            if col in source_columns and col in target_columns
        )

    @staticmethod
    def _rewrite_trace_rows(
        trace_rows,
        new_run_name,
        old_prefix,
        new_prefix,
        *,
        run_id: str | None = None,
    ):
        result = []
        for row in trace_rows:
            messages = deserialize_values(orjson.loads(row["messages"]))
            metadata = deserialize_values(orjson.loads(row["metadata"]))
            spans = deserialize_values(
                orjson.loads(row["spans"] if "spans" in row.keys() else b"[]")
            )
            messages = SQLiteStorage._update_media_paths(
                messages, old_prefix, new_prefix
            )
            metadata = SQLiteStorage._update_media_paths(
                metadata, old_prefix, new_prefix
            )
            spans = SQLiteStorage._update_media_paths(spans, old_prefix, new_prefix)
            result.append(
                (
                    row["id"],
                    run_id if run_id is not None else row["run_id"],
                    row["timestamp"],
                    new_run_name,
                    row["step"],
                    row["key"],
                    row["trace_index"],
                    orjson.dumps(serialize_values(messages)),
                    orjson.dumps(serialize_values(metadata)),
                    row["search_text"],
                    row["log_id"],
                    row["space_id"],
                    orjson.dumps(serialize_values(spans)),
                )
            )
        return result

    @staticmethod
    def _media_relocation_target(source: Path, target: Path) -> Path | None:
        """Where a run's media directory should land when relocated to `target`.

        Returns None when both paths are the same directory. An existing
        target belongs to another run, so the media goes into a fresh
        subdirectory instead of replacing it."""
        if source.resolve() == target.resolve():
            return None
        if target.exists():
            return target / uuid.uuid4().hex
        return target

    @staticmethod
    def _relocate_media_dir(source: Path, target: Path, keep_source: bool):
        """Move a media directory to `target`, or copy it when another run
        still reads from `source`."""
        if not source.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        if keep_source:
            shutil.copytree(source, target)
        else:
            shutil.move(str(source), str(target))

    @staticmethod
    def _media_prefix(media_dir: Path, project: str) -> str:
        media_root = project_media_dir(project).parent
        return f"{media_dir.relative_to(media_root).as_posix()}/"

    @staticmethod
    def rename_run(
        project: str, old_name: str, new_name: str, run_id: str | None = None
    ) -> None:
        """Rename a run within the same project.

        Raises:
            ValueError: If the new name is empty, the old run doesn't exist,
                        or a run with the new name already exists.
            RuntimeError: If the database operation fails.
        """
        if not new_name or not new_name.strip():
            raise ValueError("New run name cannot be empty")

        new_name = new_name.strip()
        target_dir = resolve_media_path(project, new_name)
        try:
            source_media = resolve_media_path(project, old_name)
        except ValueError:
            source_media = None

        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            raise ValueError(f"Project '{project}' does not exist")

        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                cursor = conn.cursor()
                trace_columns = SQLiteStorage._table_columns(conn, "traces")
                if trace_columns and "spans" not in trace_columns:
                    cursor.execute(
                        "ALTER TABLE traces ADD COLUMN spans TEXT NOT NULL DEFAULT '[]'"
                    )
                supports_run_ids = SQLiteStorage._supports_run_ids(conn)
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=old_name, run_id=run_id
                )
                if run_identity is None:
                    run_identity = SQLiteStorage._artifact_only_run_identity(
                        conn, old_name, run_id
                    )
                if run_identity is None:
                    raise ValueError(
                        f"Run '{old_name}' does not exist in project '{project}'"
                    )

                run_col, run_value = run_identity

                if not supports_run_ids:
                    cursor.execute(
                        "SELECT COUNT(*) FROM metrics WHERE run_name = ?", (new_name,)
                    )
                    if cursor.fetchone()[0] > 0:
                        raise ValueError(
                            f"A run named '{new_name}' already exists in project '{project}'"
                        )

                try:
                    cursor.execute(
                        f"SELECT id, metrics FROM metrics WHERE {run_col} = ?",
                        (run_value,),
                    )
                    metrics_rows = cursor.fetchall()

                    target_media = (
                        None
                        if source_media is None
                        else SQLiteStorage._media_relocation_target(
                            source_media, target_dir
                        )
                    )
                    shared_media = (
                        supports_run_ids
                        and SQLiteStorage._run_name_still_in_use(
                            cursor, old_name, run_value
                        )
                    )
                    new_prefix = SQLiteStorage._media_prefix(
                        target_media or target_dir, project
                    )
                    old_prefix = (
                        new_prefix
                        if target_media is None or source_media is None
                        else SQLiteStorage._media_prefix(source_media, project)
                    )

                    updated_rows = []
                    for row in metrics_rows:
                        metrics_data = orjson.loads(row["metrics"])
                        metrics_deserialized = deserialize_values(metrics_data)
                        updated = SQLiteStorage._update_media_paths(
                            metrics_deserialized, old_prefix, new_prefix
                        )
                        updated_rows.append(
                            (
                                new_name,
                                orjson.dumps(serialize_values(updated)),
                                row["id"],
                            )
                        )

                    cursor.executemany(
                        "UPDATE metrics SET run_name = ?, metrics = ? WHERE id = ?",
                        updated_rows,
                    )

                    config_col = (
                        "run_id"
                        if "run_id" in SQLiteStorage._table_columns(conn, "configs")
                        else "run_name"
                    )
                    cursor.execute(
                        f"UPDATE configs SET run_name = ? WHERE {config_col} = ?",
                        (new_name, run_value),
                    )

                    try:
                        cursor.execute(
                            f"UPDATE system_metrics SET run_name = ? WHERE {run_col} = ?",
                            (new_name, run_value),
                        )
                    except sqlite3.OperationalError:
                        pass

                    try:
                        cursor.execute(
                            f"UPDATE alerts SET run_name = ? WHERE {run_col} = ?",
                            (new_name, run_value),
                        )
                    except sqlite3.OperationalError:
                        pass

                    try:
                        cursor.execute(
                            f"""
                            SELECT id, run_id, timestamp, step, key, trace_index, messages, metadata, search_text, log_id, space_id, spans
                            FROM traces WHERE {run_col} = ?
                            """,
                            (run_value,),
                        )
                        trace_rows = cursor.fetchall()
                        updated_trace_rows = SQLiteStorage._rewrite_trace_rows(
                            trace_rows,
                            new_name,
                            old_prefix,
                            new_prefix,
                            run_id=new_name if not supports_run_ids else None,
                        )
                        cursor.execute(
                            f"DELETE FROM traces WHERE {run_col} = ?", (run_value,)
                        )
                        cursor.executemany(
                            """
                            INSERT INTO traces
                            (id, run_id, timestamp, run_name, step, key, trace_index, messages, metadata, search_text, log_id, space_id, spans)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            updated_trace_rows,
                        )
                    except sqlite3.OperationalError:
                        pass

                    legacy_rows_renameable = (
                        run_col == "run_id"
                        and not SQLiteStorage._run_name_still_in_use(
                            cursor, old_name, run_value
                        )
                    )
                    for table, id_col, name_col in (
                        ("run_artifact_links", "run_id", "run_name"),
                        ("external_run_artifact_links", "run_id", "run_name"),
                        ("artifact_versions", "producer_run_id", "producer_run_name"),
                    ):
                        try:
                            if run_col == "run_id":
                                if legacy_rows_renameable:
                                    cursor.execute(
                                        f"UPDATE {table} SET {name_col} = ? "
                                        f"WHERE {id_col} = ? "
                                        f"OR ({id_col} IS NULL AND {name_col} = ?)",
                                        (new_name, run_value, old_name),
                                    )
                                else:
                                    cursor.execute(
                                        f"UPDATE {table} SET {name_col} = ? "
                                        f"WHERE {id_col} = ?",
                                        (new_name, run_value),
                                    )
                            else:
                                cursor.execute(
                                    f"UPDATE {table} SET {name_col} = ? "
                                    f"WHERE {name_col} = ?",
                                    (new_name, run_value),
                                )
                        except sqlite3.OperationalError:
                            pass

                    if target_media is not None and source_media is not None:
                        SQLiteStorage._relocate_media_dir(
                            source_media, target_media, keep_source=shared_media
                        )

                    conn.commit()
                except sqlite3.Error as e:
                    raise RuntimeError(
                        f"Database error while renaming run '{old_name}' to '{new_name}': {e}"
                    ) from e

    @staticmethod
    def move_run(
        project: str, run: str, new_project: str, run_id: str | None = None
    ) -> bool:
        """Move a run from one project to another.

        When the source DB supports run_ids, ``run_id`` uniquely identifies the
        run being moved; only that run is touched even when other runs share
        the same ``run`` name.

        Artifacts stay in the source project: the run's artifact link rows are
        deleted there and producer references on artifact versions are cleared,
        so the moved run no longer appears in the source project's run list.

        Returns False without changing anything when both names resolve to the
        same project (see ``canonical_project_name``).
        """
        source_media = resolve_media_path(project, run)
        target_dir = resolve_media_path(new_project, run)
        if canonical_project_name(project) == canonical_project_name(new_project):
            return False
        source_db_path = SQLiteStorage.get_project_db_path(project)
        if not source_db_path.exists():
            return False

        target_db_path = SQLiteStorage.init_db(new_project)

        first_lock, second_lock = sorted(
            (project, new_project), key=canonical_project_name
        )
        with SQLiteStorage._get_process_lock(first_lock):
            with SQLiteStorage._get_process_lock(second_lock):
                with SQLiteStorage._get_connection(source_db_path) as source_conn:
                    source_cursor = source_conn.cursor()

                    metrics_has_run_id = SQLiteStorage._supports_run_ids(
                        source_conn, "metrics"
                    )
                    configs_has_run_id = SQLiteStorage._supports_run_ids(
                        source_conn, "configs"
                    )
                    system_has_run_id = SQLiteStorage._supports_run_ids(
                        source_conn, "system_metrics"
                    )
                    alerts_has_run_id = SQLiteStorage._supports_run_ids(
                        source_conn, "alerts"
                    )

                    metrics_identity = SQLiteStorage._resolve_run_identity(
                        source_conn, run_name=run, run_id=run_id, table="metrics"
                    )
                    if metrics_identity is None:
                        return False
                    metrics_col, metrics_val = metrics_identity

                    configs_identity = SQLiteStorage._resolve_run_identity(
                        source_conn, run_name=run, run_id=run_id, table="configs"
                    )
                    system_identity = SQLiteStorage._resolve_run_identity(
                        source_conn,
                        run_name=run,
                        run_id=run_id,
                        table="system_metrics",
                    )
                    alerts_identity = SQLiteStorage._resolve_run_identity(
                        source_conn, run_name=run, run_id=run_id, table="alerts"
                    )
                    traces_identity = SQLiteStorage._resolve_run_identity(
                        source_conn, run_name=run, run_id=run_id, table="traces"
                    )

                    source_cursor.execute(
                        f"SELECT * FROM metrics WHERE {metrics_col} = ?",
                        (metrics_val,),
                    )
                    metrics_rows = source_cursor.fetchall()

                    config_row = None
                    if configs_identity is not None:
                        configs_col, configs_val = configs_identity
                        configs_select = (
                            "SELECT config, created_at"
                            + (", run_id" if configs_has_run_id else "")
                            + f" FROM configs WHERE {configs_col} = ?"
                        )
                        source_cursor.execute(configs_select, (configs_val,))
                        config_row = source_cursor.fetchone()

                    system_metrics_rows = []
                    if system_identity is not None:
                        try:
                            system_col, system_val = system_identity
                            source_cursor.execute(
                                f"SELECT * FROM system_metrics WHERE {system_col} = ?",
                                (system_val,),
                            )
                            system_metrics_rows = source_cursor.fetchall()
                        except sqlite3.OperationalError:
                            system_metrics_rows = []

                    alert_rows = []
                    if alerts_identity is not None:
                        try:
                            alerts_col, alerts_val = alerts_identity
                            source_cursor.execute(
                                f"SELECT * FROM alerts WHERE {alerts_col} = ?",
                                (alerts_val,),
                            )
                            alert_rows = source_cursor.fetchall()
                        except sqlite3.OperationalError:
                            alert_rows = []

                    trace_rows = []
                    if traces_identity is not None:
                        try:
                            traces_col, traces_val = traces_identity
                            source_has_trace_spans = (
                                "spans"
                                in SQLiteStorage._table_columns(source_conn, "traces")
                            )
                            trace_spans_select = (
                                ", spans" if source_has_trace_spans else ""
                            )
                            source_cursor.execute(
                                f"""
                                SELECT id, run_id, timestamp, step, key, trace_index, messages, metadata, search_text, log_id, space_id{trace_spans_select}
                                FROM traces WHERE {traces_col} = ?
                                """,
                                (traces_val,),
                            )
                            trace_rows = source_cursor.fetchall()
                        except sqlite3.OperationalError:
                            trace_rows = []

                    if (
                        not metrics_rows
                        and not config_row
                        and not system_metrics_rows
                        and not trace_rows
                    ):
                        return False

                    with SQLiteStorage._get_connection(target_db_path) as target_conn:
                        target_cursor = target_conn.cursor()

                        target_media = SQLiteStorage._media_relocation_target(
                            source_media, target_dir
                        )
                        shared_media = (
                            metrics_col == "run_id"
                            and SQLiteStorage._run_name_still_in_use(
                                source_cursor, run, metrics_val
                            )
                        )
                        old_prefix = SQLiteStorage._media_prefix(source_media, project)
                        new_prefix = SQLiteStorage._media_prefix(
                            target_media or source_media, project
                        )
                        target_metrics_run_id = SQLiteStorage._supports_run_ids(
                            target_conn, "metrics"
                        )
                        target_configs_run_id = SQLiteStorage._supports_run_ids(
                            target_conn, "configs"
                        )
                        target_system_run_id = SQLiteStorage._supports_run_ids(
                            target_conn, "system_metrics"
                        )
                        target_alerts_run_id = SQLiteStorage._supports_run_ids(
                            target_conn, "alerts"
                        )
                        target_traces_run_id = SQLiteStorage._supports_run_ids(
                            target_conn, "traces"
                        )

                        needs_generated_run_id = (
                            target_metrics_run_id
                            or target_configs_run_id
                            or target_system_run_id
                            or target_alerts_run_id
                            or target_traces_run_id
                        ) and not (
                            metrics_has_run_id
                            or configs_has_run_id
                            or system_has_run_id
                            or alerts_has_run_id
                        )
                        generated_run_id = (
                            uuid.uuid4().hex if needs_generated_run_id else None
                        )

                        use_metrics_run_id = (
                            metrics_has_run_id and target_metrics_run_id
                        )
                        metrics_sync_columns = SQLiteStorage._sync_columns(
                            source_conn, target_conn, "metrics"
                        )
                        updated_rows = SQLiteStorage._rewrite_metrics_rows(
                            metrics_rows,
                            run,
                            old_prefix,
                            new_prefix,
                            include_run_id=use_metrics_run_id,
                            extra_columns=metrics_sync_columns,
                        )
                        metrics_columns = ["timestamp", "run_name", "step", "metrics"]
                        if use_metrics_run_id:
                            metrics_columns.append("run_id")
                        metrics_columns.extend(metrics_sync_columns)
                        if (
                            not use_metrics_run_id
                            and target_metrics_run_id
                            and generated_run_id is not None
                        ):
                            metrics_columns.append("run_id")
                            updated_rows = [
                                row + (generated_run_id,) for row in updated_rows
                            ]
                        target_cursor.executemany(
                            f"INSERT INTO metrics ({', '.join(metrics_columns)}) "
                            f"VALUES ({', '.join('?' * len(metrics_columns))})",
                            updated_rows,
                        )

                        if config_row:
                            if (
                                configs_has_run_id
                                and target_configs_run_id
                                and "run_id" in config_row.keys()
                            ):
                                target_cursor.execute(
                                    """
                                    INSERT OR REPLACE INTO configs (run_name, config, created_at, run_id)
                                    VALUES (?, ?, ?, ?)
                                    """,
                                    (
                                        run,
                                        config_row["config"],
                                        config_row["created_at"],
                                        config_row["run_id"],
                                    ),
                                )
                            elif target_configs_run_id and generated_run_id is not None:
                                target_cursor.execute(
                                    """
                                    INSERT OR REPLACE INTO configs (run_name, config, created_at, run_id)
                                    VALUES (?, ?, ?, ?)
                                    """,
                                    (
                                        run,
                                        config_row["config"],
                                        config_row["created_at"],
                                        generated_run_id,
                                    ),
                                )
                            else:
                                target_cursor.execute(
                                    """
                                    INSERT OR REPLACE INTO configs (run_name, config, created_at)
                                    VALUES (?, ?, ?)
                                    """,
                                    (
                                        run,
                                        config_row["config"],
                                        config_row["created_at"],
                                    ),
                                )

                        system_sync_columns = SQLiteStorage._sync_columns(
                            source_conn, target_conn, "system_metrics"
                        )
                        for row in system_metrics_rows:
                            system_values = {
                                "timestamp": row["timestamp"],
                                "run_name": run,
                                "metrics": row["metrics"],
                            }
                            if (
                                system_has_run_id
                                and target_system_run_id
                                and "run_id" in row.keys()
                            ):
                                system_values["run_id"] = row["run_id"]
                            elif target_system_run_id and generated_run_id is not None:
                                system_values["run_id"] = generated_run_id
                            for col in system_sync_columns:
                                system_values[col] = row[col]
                            try:
                                target_cursor.execute(
                                    f"INSERT INTO system_metrics ({', '.join(system_values)}) "
                                    f"VALUES ({', '.join('?' * len(system_values))})",
                                    tuple(system_values.values()),
                                )
                            except sqlite3.OperationalError:
                                pass

                        alerts_sync_columns = SQLiteStorage._sync_columns(
                            source_conn, target_conn, "alerts"
                        )
                        for row in alert_rows:
                            values = {
                                "timestamp": row["timestamp"],
                                "run_name": run,
                                "title": row["title"],
                                "text": row["text"],
                                "level": row["level"],
                                "step": row["step"],
                                "alert_id": row["alert_id"],
                            }
                            if alerts_has_run_id and target_alerts_run_id:
                                values["run_id"] = row["run_id"]
                            elif target_alerts_run_id and generated_run_id is not None:
                                values["run_id"] = generated_run_id
                            for column in alerts_sync_columns:
                                values[column] = row[column]
                            try:
                                target_cursor.execute(
                                    f"INSERT OR IGNORE INTO alerts ({', '.join(values)}) "
                                    f"VALUES ({', '.join('?' * len(values))})",
                                    list(values.values()),
                                )
                            except sqlite3.OperationalError:
                                pass

                        if trace_rows:
                            trace_run_id = None
                            if target_traces_run_id:
                                if generated_run_id is not None:
                                    trace_run_id = generated_run_id
                                elif traces_identity is not None and trace_rows:
                                    trace_run_id = trace_rows[0]["run_id"]
                            updated_trace_rows = SQLiteStorage._rewrite_trace_rows(
                                trace_rows,
                                run,
                                old_prefix,
                                new_prefix,
                                run_id=trace_run_id,
                            )
                            try:
                                target_cursor.executemany(
                                    """
                                    INSERT OR IGNORE INTO traces
                                    (id, run_id, timestamp, run_name, step, key, trace_index, messages, metadata, search_text, log_id, space_id, spans)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    updated_trace_rows,
                                )
                            except sqlite3.OperationalError:
                                pass

                        target_conn.commit()

                        if target_media is not None:
                            SQLiteStorage._relocate_media_dir(
                                source_media, target_media, keep_source=shared_media
                            )

                        source_cursor.execute(
                            f"DELETE FROM metrics WHERE {metrics_col} = ?",
                            (metrics_val,),
                        )
                        if configs_identity is not None:
                            configs_col, configs_val = configs_identity
                            source_cursor.execute(
                                f"DELETE FROM configs WHERE {configs_col} = ?",
                                (configs_val,),
                            )
                        if system_identity is not None:
                            try:
                                system_col, system_val = system_identity
                                source_cursor.execute(
                                    f"DELETE FROM system_metrics WHERE {system_col} = ?",
                                    (system_val,),
                                )
                            except sqlite3.OperationalError:
                                pass
                        if alerts_identity is not None:
                            try:
                                alerts_col, alerts_val = alerts_identity
                                source_cursor.execute(
                                    f"DELETE FROM alerts WHERE {alerts_col} = ?",
                                    (alerts_val,),
                                )
                            except sqlite3.OperationalError:
                                pass
                        if traces_identity is not None:
                            try:
                                traces_col, traces_val = traces_identity
                                source_cursor.execute(
                                    f"DELETE FROM traces WHERE {traces_col} = ?",
                                    (traces_val,),
                                )
                            except sqlite3.OperationalError:
                                pass
                        SQLiteStorage._detach_run_artifact_refs(
                            source_cursor, metrics_col, metrics_val, run
                        )
                        source_conn.commit()

                        return True

    @staticmethod
    def get_all_run_configs(project: str) -> dict[str, dict]:
        """Get configurations for all runs in a project."""
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return {}

        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                config_col = (
                    "run_id"
                    if SQLiteStorage._supports_run_ids(conn, "configs")
                    else "run_name"
                )
                cursor.execute(f"SELECT {config_col}, config FROM configs")

                results = {}
                for row in cursor.fetchall():
                    config = orjson.loads(row["config"])
                    results[row[config_col]] = deserialize_values(config)
                return results
            except sqlite3.OperationalError as e:
                if "no such table: configs" in str(e):
                    return {}
                raise

    @staticmethod
    def get_metric_values(
        project: str,
        run: str | None,
        metric_name: str,
        step: int | None = None,
        around_step: int | None = None,
        at_time: str | None = None,
        window: int | float | None = None,
        run_id: str | None = None,
        max_points: int | None = None,
    ) -> list[dict]:
        """Get values for a specific metric in a project/run with optional filtering.

        Filtering modes:
          - step: return the single row at exactly this step
          - around_step + window: return rows where step is in [around_step - window, around_step + window]
          - at_time + window: return rows within ±window seconds of the ISO timestamp
          - No filters: return all rows

        max_points evenly subsamples the matching rows, always keeping the first and last.
        """
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []

        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            run_identity = SQLiteStorage._resolve_run_identity(
                conn, run_name=run, run_id=run_id, table="metrics"
            )
            if run_identity is None:
                return []

            query = f"SELECT timestamp, step, metrics FROM metrics WHERE {run_identity[0]} = ?"
            params: list = [run_identity[1]]

            if step is not None:
                query += " AND step = ?"
                params.append(step)
            elif around_step is not None and window is not None:
                query += " AND step >= ? AND step <= ?"
                params.extend([around_step - int(window), around_step + int(window)])
            elif at_time is not None and window is not None:
                query += _AT_TIME_WINDOW_SQL
                params.extend(_at_time_window_params(at_time, window))

            query += " ORDER BY timestamp"
            cursor.execute(query, params)

            rows = cursor.fetchall()
            results = []
            for row in rows:
                metrics = orjson.loads(row["metrics"])
                metrics = deserialize_values(metrics)
                if metric_name in metrics:
                    results.append(
                        {
                            "timestamp": row["timestamp"],
                            "step": row["step"],
                            "value": metrics[metric_name],
                        }
                    )
            return SQLiteStorage._subsample_evenly(results, max_points)

    @staticmethod
    def _subsample_evenly(rows: list[Any], max_points: int | None) -> list[Any]:
        if max_points is None or max_points < 1 or len(rows) <= max_points:
            return rows
        if max_points == 1:
            return [rows[-1]]
        last = len(rows) - 1
        indices = sorted(
            {round(i * last / (max_points - 1)) for i in range(max_points)}
        )
        return [rows[i] for i in indices]

    @staticmethod
    def get_snapshot(
        project: str,
        run: str | None = None,
        step: int | None = None,
        around_step: int | None = None,
        at_time: str | None = None,
        window: int | float | None = None,
        run_id: str | None = None,
    ) -> dict[str, list[dict]]:
        """Get all metrics at/around a point in time or step.

        Returns a dict mapping metric names to lists of {timestamp, step, value}.
        """
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return {}

        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            run_identity = SQLiteStorage._resolve_run_identity(
                conn, run_name=run, run_id=run_id, table="metrics"
            )
            if run_identity is None:
                return {}
            query = f"SELECT timestamp, step, metrics FROM metrics WHERE {run_identity[0]} = ?"
            params: list = [run_identity[1]]

            if step is not None:
                query += " AND step = ?"
                params.append(step)
            elif around_step is not None and window is not None:
                query += " AND step >= ? AND step <= ?"
                params.extend([around_step - int(window), around_step + int(window)])
            elif at_time is not None and window is not None:
                query += _AT_TIME_WINDOW_SQL
                params.extend(_at_time_window_params(at_time, window))

            query += " ORDER BY timestamp"
            cursor.execute(query, params)

            result: dict[str, list[dict]] = {}
            for row in cursor.fetchall():
                metrics = orjson.loads(row["metrics"])
                metrics = deserialize_values(metrics)
                for key, value in metrics.items():
                    if key not in result:
                        result[key] = []
                    result[key].append(
                        {
                            "timestamp": row["timestamp"],
                            "step": row["step"],
                            "value": value,
                        }
                    )
            return result

    @staticmethod
    def get_all_metrics_for_run(
        project: str, run: str | None = None, run_id: str | None = None
    ) -> list[str]:
        """Get all metric names for a specific project/run."""
        return SQLiteStorage._get_metric_names(
            project,
            run,
            "metrics",
            exclude_keys={"timestamp", "step"},
            run_id=run_id,
        )

    @staticmethod
    def _get_metric_names(
        project: str,
        run: str | None,
        table: str,
        exclude_keys: set[str],
        run_id: str | None = None,
    ) -> list[str]:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []

        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                run_identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run, run_id=run_id, table=table
                )
                if run_identity is None:
                    return []
                cursor.execute(
                    f"""
                    SELECT metrics
                    FROM {table}
                    WHERE {run_identity[0]} = ?
                    ORDER BY timestamp
                    """,
                    (run_identity[1],),
                )

                rows = cursor.fetchall()
                all_metrics = set()
                for row in rows:
                    metrics = orjson.loads(row["metrics"])
                    metrics = deserialize_values(metrics)
                    for key in metrics.keys():
                        if key not in exclude_keys:
                            all_metrics.add(key)
                return sorted(list(all_metrics))
            except sqlite3.OperationalError as e:
                if f"no such table: {table}" in str(e):
                    return []
                raise

    @staticmethod
    def set_project_metadata(project: str, key: str, value: str) -> None:
        db_path = SQLiteStorage.init_db(project)
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO project_metadata (key, value) VALUES (?, ?)",
                    (key, value),
                )
                conn.commit()

    @staticmethod
    def get_project_metadata(project: str, key: str) -> str | None:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None
        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "SELECT value FROM project_metadata WHERE key = ?", (key,)
                )
                row = cursor.fetchone()
                return row[0] if row else None
            except sqlite3.OperationalError:
                return None

    @staticmethod
    def get_space_id(project: str) -> str | None:
        return SQLiteStorage.get_project_metadata(project, "space_id")

    @staticmethod
    def has_pending_data(project: str, space_id: str | None = None) -> bool:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return False
        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "SELECT EXISTS(SELECT 1 FROM metrics WHERE space_id IS NOT NULL "
                    "AND (? IS NULL OR space_id = ?) LIMIT 1)",
                    (space_id, space_id),
                )
                if cursor.fetchone()[0]:
                    return True
            except sqlite3.OperationalError:
                pass
            try:
                cursor.execute(
                    "SELECT EXISTS(SELECT 1 FROM system_metrics WHERE space_id IS NOT NULL "
                    "AND (? IS NULL OR space_id = ?) LIMIT 1)",
                    (space_id, space_id),
                )
                if cursor.fetchone()[0]:
                    return True
            except sqlite3.OperationalError:
                pass
            try:
                cursor.execute(
                    "SELECT EXISTS(SELECT 1 FROM traces WHERE space_id IS NOT NULL "
                    "AND (? IS NULL OR space_id = ?) LIMIT 1)",
                    (space_id, space_id),
                )
                if cursor.fetchone()[0]:
                    return True
            except sqlite3.OperationalError:
                pass
            try:
                cursor.execute(
                    "SELECT EXISTS(SELECT 1 FROM alerts WHERE space_id IS NOT NULL "
                    "AND (? IS NULL OR space_id = ?) LIMIT 1)",
                    (space_id, space_id),
                )
                if cursor.fetchone()[0]:
                    return True
            except sqlite3.OperationalError:
                pass
            try:
                cursor.execute(
                    "SELECT EXISTS(SELECT 1 FROM pending_uploads "
                    "WHERE (? IS NULL OR space_id = ?) LIMIT 1)",
                    (space_id, space_id),
                )
                if cursor.fetchone()[0]:
                    return True
            except sqlite3.OperationalError:
                pass
            return False

    @staticmethod
    def get_pending_logs(project: str, space_id: str | None = None) -> dict | None:
        return SQLiteStorage._get_pending(
            project,
            "metrics",
            extra_fields=["step"],
            include_config=True,
            space_id=space_id,
        )

    @staticmethod
    def clear_pending_logs(project: str, metric_ids: list[int]) -> None:
        SQLiteStorage._clear_pending(project, "metrics", metric_ids)

    @staticmethod
    def get_pending_system_logs(
        project: str, space_id: str | None = None
    ) -> dict | None:
        return SQLiteStorage._get_pending(project, "system_metrics", space_id=space_id)

    @staticmethod
    def _get_pending(
        project: str,
        table: str,
        extra_fields: list[str] | None = None,
        include_config: bool = False,
        space_id: str | None = None,
    ) -> dict | None:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None
        extra_cols = ", ".join(extra_fields) + ", " if extra_fields else ""
        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                run_id_col = (
                    "run_id, " if SQLiteStorage._supports_run_ids(conn, table) else ""
                )
                cursor.execute(
                    f"""SELECT id, timestamp, {run_id_col}run_name, {extra_cols}metrics, log_id, space_id
                    FROM {table} WHERE space_id IS NOT NULL
                    AND (? IS NULL OR space_id = ?)""",
                    (space_id, space_id),
                )
            except sqlite3.OperationalError:
                return None
            rows = cursor.fetchall()
            if not rows:
                return None
            configs = (
                SQLiteStorage._stored_run_configs(conn, rows) if include_config else {}
            )
            logs = []
            ids = []
            for row in rows:
                metrics = deserialize_values(orjson.loads(row["metrics"]))
                entry = {
                    "project": project,
                    "run": row["run_name"],
                    "run_id": row["run_name"],
                    "metrics": metrics,
                    "timestamp": row["timestamp"],
                    "log_id": row["log_id"],
                }
                if "run_id" in row.keys():
                    entry["run_id"] = row["run_id"]
                for field in extra_fields or []:
                    entry[field] = row[field]
                if include_config:
                    entry["config"] = configs.pop(entry["run_id"], None) or configs.pop(
                        entry["run"], None
                    )
                logs.append(entry)
                ids.append(row["id"])
            return {"logs": logs, "ids": ids, "space_id": rows[0]["space_id"]}

    @staticmethod
    def _stored_run_configs(
        conn: sqlite3.Connection, pending_rows: Sequence[sqlite3.Row]
    ) -> dict[str, dict]:
        key = (
            "run_id"
            if "run_id" in SQLiteStorage._table_columns(conn, "configs")
            and pending_rows
            and "run_id" in pending_rows[0].keys()
            else "run_name"
        )
        wanted = sorted({row[key] for row in pending_rows if row[key] is not None})
        configs = {}
        try:
            for start in range(0, len(wanted), _SQL_IN_CHUNK):
                chunk = wanted[start : start + _SQL_IN_CHUNK]
                for found, config in conn.execute(
                    f"SELECT {key}, config FROM configs "
                    f"WHERE {key} IN ({','.join('?' * len(chunk))})",
                    chunk,
                ):
                    configs[found] = deserialize_values(orjson.loads(config))
        except sqlite3.OperationalError:
            return {}
        return configs

    @staticmethod
    def get_pending_alerts(project: str, space_id: str | None = None) -> dict | None:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None
        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                run_id_col = (
                    "run_id, "
                    if SQLiteStorage._supports_run_ids(conn, "alerts")
                    else ""
                )
                cursor.execute(
                    f"""SELECT id, timestamp, {run_id_col}run_name, title, text, level,
                    step, alert_id, space_id
                    FROM alerts WHERE space_id IS NOT NULL
                    AND (? IS NULL OR space_id = ?) ORDER BY id""",
                    (space_id, space_id),
                )
            except sqlite3.OperationalError:
                return None
            rows = cursor.fetchall()
            if not rows:
                return None
            alerts = [
                {
                    "project": project,
                    "run": row["run_name"],
                    "run_id": row["run_id"]
                    if "run_id" in row.keys()
                    else row["run_name"],
                    "title": row["title"],
                    "text": row["text"],
                    "level": row["level"],
                    "step": row["step"],
                    "timestamp": row["timestamp"],
                    "alert_id": row["alert_id"],
                }
                for row in rows
            ]
            return {
                "alerts": alerts,
                "ids": [row["id"] for row in rows],
                "space_id": rows[0]["space_id"],
            }

    @staticmethod
    def clear_pending_alerts(project: str, alert_row_ids: list[int]) -> None:
        SQLiteStorage._clear_pending(project, "alerts", alert_row_ids)

    @staticmethod
    def clear_pending_system_logs(project: str, metric_ids: list[int]) -> None:
        SQLiteStorage._clear_pending(project, "system_metrics", metric_ids)

    @staticmethod
    def get_pending_traces(project: str, space_id: str | None = None) -> dict | None:
        """Return trace rows still buffered for a remote server.

        Each entry carries the `log_id` of the `trackio.log()` call it came
        from, so callers can fold the trace payload back into that call's
        metrics and replay it through the normal logging path.
        """
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None
        with SQLiteStorage._get_connection(db_path) as conn:
            has_spans = "spans" in SQLiteStorage._table_columns(conn, "traces")
            spans_select = ", spans" if has_spans else ""
            cursor = conn.cursor()
            try:
                cursor.execute(
                    f"""SELECT id, run_id, run_name, step, key, trace_index, timestamp,
                    messages, metadata, log_id, space_id{spans_select}
                    FROM traces WHERE space_id IS NOT NULL
                    AND (? IS NULL OR space_id = ?)
                    ORDER BY timestamp, key, trace_index""",
                    (space_id, space_id),
                )
            except sqlite3.OperationalError:
                return None
            rows = cursor.fetchall()
            if not rows:
                return None
            traces = []
            ids = []
            for row in rows:
                payload = {
                    "_type": TRACE_PAYLOAD_TYPE,
                    "messages": deserialize_values(orjson.loads(row["messages"])),
                    "metadata": deserialize_values(orjson.loads(row["metadata"])),
                }
                if has_spans:
                    payload["spans"] = deserialize_values(orjson.loads(row["spans"]))
                traces.append(
                    {
                        "project": project,
                        "run": row["run_name"],
                        "run_id": row["run_id"],
                        "step": row["step"],
                        "timestamp": row["timestamp"],
                        "key": row["key"],
                        "trace_index": row["trace_index"],
                        "log_id": row["log_id"],
                        "payload": payload,
                    }
                )
                ids.append(row["id"])
            return {"traces": traces, "ids": ids, "space_id": rows[0]["space_id"]}

    @staticmethod
    def clear_pending_traces(project: str, trace_ids: list[str]) -> None:
        SQLiteStorage._clear_pending(project, "traces", trace_ids)

    @staticmethod
    def _clear_pending(project: str, table: str, ids: list[int] | list[str]) -> None:
        if not ids:
            return
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                for start in range(0, len(ids), _SQL_IN_CHUNK):
                    chunk = ids[start : start + _SQL_IN_CHUNK]
                    placeholders = ",".join("?" * len(chunk))
                    conn.execute(
                        f"UPDATE {table} SET space_id = NULL "
                        f"WHERE id IN ({placeholders})",
                        chunk,
                    )
                conn.commit()

    @staticmethod
    def get_pending_uploads(project: str, space_id: str | None = None) -> dict | None:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None
        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                columns = SQLiteStorage._table_columns(conn, "pending_uploads")
                select_cols = [
                    "id",
                    "space_id",
                    "run_name",
                    "step",
                    "file_path",
                    "relative_path",
                ]
                if "run_id" in columns:
                    select_cols.insert(2, "run_id")
                if "kind" in columns:
                    select_cols.append("kind")
                if "digest" in columns:
                    select_cols.append("digest")
                cursor.execute(
                    f"SELECT {', '.join(select_cols)} FROM pending_uploads "
                    "WHERE (? IS NULL OR space_id = ?)",
                    (space_id, space_id),
                )
            except sqlite3.OperationalError:
                return None
            rows = cursor.fetchall()
            if not rows:
                return None
            uploads = []
            ids = []
            for row in rows:
                keys = row.keys()
                uploads.append(
                    {
                        "project": project,
                        "run": row["run_name"],
                        "run_id": (
                            row["run_id"] if "run_id" in keys else row["run_name"]
                        )
                        or row["run_name"],
                        "step": row["step"],
                        "file_path": row["file_path"],
                        "relative_path": row["relative_path"],
                        "kind": row["kind"] if "kind" in keys else MEDIA_UPLOAD_KIND,
                        "digest": row["digest"] if "digest" in keys else None,
                    }
                )
                ids.append(row["id"])
            return {"uploads": uploads, "ids": ids, "space_id": rows[0]["space_id"]}

    @staticmethod
    def clear_pending_uploads(project: str, upload_ids: list[int]) -> None:
        if not upload_ids:
            return
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                for start in range(0, len(upload_ids), _SQL_IN_CHUNK):
                    chunk = upload_ids[start : start + _SQL_IN_CHUNK]
                    placeholders = ",".join("?" * len(chunk))
                    conn.execute(
                        f"DELETE FROM pending_uploads WHERE id IN ({placeholders})",
                        chunk,
                    )
                conn.commit()

    @staticmethod
    def add_pending_upload(
        project: str,
        space_id: str,
        run_id: str | None,
        run_name: str | None,
        step: int | None,
        file_path: str,
        relative_path: str | None,
        *,
        kind: str = MEDIA_UPLOAD_KIND,
        digest: Sha256Digest | None = None,
    ) -> None:
        db_path = SQLiteStorage.init_db(project)
        now = datetime.now(timezone.utc).isoformat()
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                cols, vals = SQLiteStorage._pending_upload_cols_vals(
                    include_run_id=SQLiteStorage._supports_run_ids(
                        conn, "pending_uploads"
                    ),
                    space_id=space_id,
                    run_id=run_id,
                    run_name=run_name,
                    step=step,
                    file_path=file_path,
                    relative_path=relative_path,
                    kind=kind,
                    digest=digest,
                    created_at=now,
                )
                placeholders = ", ".join("?" for _ in cols)
                conn.execute(
                    f"INSERT INTO pending_uploads ({', '.join(cols)}) VALUES ({placeholders})",
                    vals,
                )
                conn.commit()

    @staticmethod
    def _pending_upload_cols_vals(
        *,
        include_run_id: bool,
        space_id: str,
        run_id: str | None,
        run_name: str | None,
        step: int | None,
        file_path: str,
        relative_path: str | None,
        kind: str,
        digest: Sha256Digest | None,
        created_at: str,
    ) -> tuple[list[str], list]:
        """Build the (columns, values) for one pending_uploads row. `run_id` is
        detected at runtime rather than backfilled, so it is dropped on legacy
        DBs whose pending_uploads table predates the column."""
        fields = [
            ("space_id", space_id, True),
            ("run_id", run_id, include_run_id),
            ("run_name", run_name, True),
            ("step", step, True),
            ("file_path", file_path, True),
            ("relative_path", relative_path, True),
            ("kind", kind, True),
            ("digest", digest, True),
            ("created_at", created_at, True),
        ]
        cols = [col for col, _, include in fields if include]
        vals = [val for _, val, include in fields if include]
        return cols, vals

    @staticmethod
    def _canonical_manifest(
        manifest: Manifest,
    ) -> tuple[Manifest, Sha256Digest, int]:
        canonical: Manifest = []
        size_bytes = 0
        for entry in manifest:
            path = entry["path"]
            digest = entry["digest"]
            size = int(entry["size"])
            size_bytes += size
            canonical_entry: ManifestEntry = {
                "path": path,
                "digest": digest,
                "size": size,
            }
            if references.is_reference_entry(entry):
                canonical_entry["ref"] = entry["ref"]
            canonical.append(canonical_entry)
        canonical.sort(key=lambda e: e["path"])
        payload = orjson.dumps(canonical, option=orjson.OPT_SORT_KEYS)
        manifest_digest = Sha256Digest(hashlib.sha256(payload).hexdigest())
        return canonical, manifest_digest, size_bytes

    @staticmethod
    def _create_or_get_artifact_cursor(
        conn: sqlite3.Connection,
        name: str,
        type: str,
        description: str | None,
        now: str,
    ) -> int:
        """Return the id of the artifact named `name`, creating it if absent.
        For an existing artifact a non-None `description` is applied in place
        (the type is immutable and a mismatch raises)."""
        cursor = conn.cursor()
        row = cursor.execute(
            "SELECT id, type FROM artifacts WHERE name = ?", (name,)
        ).fetchone()
        if row is not None:
            if row["type"] != type:
                raise ValueError(
                    f"Artifact '{name}' already exists with type "
                    f"'{row['type']}'; cannot relog with type '{type}'."
                )
            if description is not None:
                cursor.execute(
                    "UPDATE artifacts SET description = ? WHERE id = ?",
                    (description, int(row["id"])),
                )
            return int(row["id"])
        cursor.execute(
            """INSERT INTO artifacts (name, type, description, created_at)
            VALUES (?, ?, ?, ?)""",
            (name, type, description, now),
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    @staticmethod
    def create_or_get_artifact(
        project: str,
        name: str,
        type: str,
        description: str | None,
    ) -> int:
        db_path = SQLiteStorage.init_db(project)
        now = datetime.now(timezone.utc).isoformat()
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                artifact_id = SQLiteStorage._create_or_get_artifact_cursor(
                    conn, name, type, description, now
                )
                conn.commit()
                return artifact_id

    @staticmethod
    def _insert_artifact_version_cursor(
        conn: sqlite3.Connection,
        artifact_id: int,
        manifest: Manifest,
        metadata: dict | None,
        producer_run_id: str | None,
        producer_run_name: str | None,
        now: str,
        minimum_version: int = 0,
    ) -> tuple[int, int, bool]:
        canonical, manifest_digest, size_bytes = SQLiteStorage._canonical_manifest(
            manifest
        )
        manifest_json = orjson.dumps(canonical).decode("utf-8")
        metadata_json = orjson.dumps(metadata).decode("utf-8") if metadata else None
        cursor = conn.cursor()
        existing = cursor.execute(
            """SELECT id, version FROM artifact_versions
            WHERE artifact_id = ? AND manifest_digest = ?""",
            (artifact_id, manifest_digest),
        ).fetchone()
        if existing is not None:
            if metadata:
                cursor.execute(
                    "UPDATE artifact_versions SET metadata = ? WHERE id = ?",
                    (metadata_json, int(existing["id"])),
                )
            return int(existing["id"]), int(existing["version"]), False
        row = cursor.execute(
            "SELECT MAX(version) AS m FROM artifact_versions WHERE artifact_id = ?",
            (artifact_id,),
        ).fetchone()
        next_version = (
            minimum_version
            if row["m"] is None
            else max(int(row["m"]) + 1, minimum_version)
        )
        cursor.execute(
            """INSERT INTO artifact_versions
            (artifact_id, version, manifest_digest, manifest, metadata,
             size_bytes, producer_run_id, producer_run_name, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                artifact_id,
                next_version,
                manifest_digest,
                manifest_json,
                metadata_json,
                size_bytes,
                producer_run_id,
                producer_run_name,
                now,
            ),
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid), next_version, True

    @staticmethod
    def insert_artifact_version(
        project: str,
        artifact_id: int,
        manifest: Manifest,
        metadata: dict | None,
        producer_run_id: str | None,
        producer_run_name: str | None,
    ) -> tuple[int, int, bool]:
        """Returns `(version_id, version, created)`. `created` is False when an
        identical-content version already existed; its `metadata` is refreshed
        in place from the new call (when non-empty) before it is returned."""
        db_path = SQLiteStorage.init_db(project)
        now = datetime.now(timezone.utc).isoformat()
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                result = SQLiteStorage._insert_artifact_version_cursor(
                    conn,
                    artifact_id,
                    manifest,
                    metadata,
                    producer_run_id,
                    producer_run_name,
                    now,
                )
                conn.commit()
                return result

    @staticmethod
    def _reassign_alias_cursor(
        conn: sqlite3.Connection,
        artifact_id: int,
        alias: str,
        version_id: int,
    ) -> None:
        if cas.ARTIFACT_VERSION_SPEC_RE.match(alias):
            raise ValueError(
                f"Alias '{alias}' is reserved for version pointers (vN); choose another."
            )
        conn.execute(
            """INSERT INTO artifact_aliases (artifact_id, alias, artifact_version_id)
            VALUES (?, ?, ?)
            ON CONFLICT(artifact_id, alias) DO UPDATE SET
                artifact_version_id = excluded.artifact_version_id""",
            (artifact_id, alias, version_id),
        )

    @staticmethod
    def _reassign_alias_forward_cursor(
        conn: sqlite3.Connection,
        artifact_id: int,
        alias: str,
        version_id: int,
        version_int: int,
    ) -> None:
        """Reassign `alias` only when it does not move backward."""
        current = conn.execute(
            """SELECT av.version FROM artifact_aliases aa
            JOIN artifact_versions av ON av.id = aa.artifact_version_id
            WHERE aa.artifact_id = ? AND aa.alias = ?""",
            (artifact_id, alias),
        ).fetchone()
        if current is not None and int(current["version"]) > version_int:
            return
        SQLiteStorage._reassign_alias_cursor(conn, artifact_id, alias, version_id)

    @staticmethod
    def reassign_alias(
        project: str,
        artifact_id: int,
        alias: str,
        version_id: int,
    ) -> None:
        db_path = SQLiteStorage.init_db(project)
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                SQLiteStorage._reassign_alias_cursor(
                    conn, artifact_id, alias, version_id
                )
                conn.commit()

    @staticmethod
    def _resolve_artifact_version_cursor(
        conn: sqlite3.Connection,
        name: str,
        spec: str | None,
    ) -> dict | None:
        cursor = conn.cursor()
        art = cursor.execute(
            "SELECT id FROM artifacts WHERE name = ?", (name,)
        ).fetchone()
        if art is None:
            return None
        artifact_id = int(art["id"])
        spec = spec if spec else "latest"
        m = cas.ARTIFACT_VERSION_SPEC_RE.match(spec)
        if m:
            version_int = int(m.group(1))
            ver = cursor.execute(
                """SELECT id, version FROM artifact_versions
                WHERE artifact_id = ? AND version = ?""",
                (artifact_id, version_int),
            ).fetchone()
        else:
            ver = cursor.execute(
                """SELECT av.id, av.version FROM artifact_versions av
                JOIN artifact_aliases aa ON aa.artifact_version_id = av.id
                WHERE aa.artifact_id = ? AND aa.alias = ?""",
                (artifact_id, spec),
            ).fetchone()
        if ver is None:
            return None
        return {
            "artifact_id": artifact_id,
            "version_id": int(ver["id"]),
            "version": int(ver["version"]),
        }

    @staticmethod
    def resolve_artifact_version(
        project: str,
        name: str,
        spec: str | None,
    ) -> dict | None:
        SQLiteStorage._ensure_hub_loaded()
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None
        with SQLiteStorage._get_connection(db_path) as conn:
            return SQLiteStorage._resolve_artifact_version_cursor(conn, name, spec)

    @staticmethod
    def _insert_run_artifact_link_cursor(
        conn: sqlite3.Connection,
        run_name: str | None,
        run_id: str | None,
        version_id: int,
        direction: str,
        now: str,
        run_project: str | None = None,
    ) -> None:
        if direction not in ("input", "output"):
            raise ValueError(
                f"direction must be 'input' or 'output', got {direction!r}"
            )
        conn.execute(
            """INSERT OR IGNORE INTO run_artifact_links
            (run_id, run_name, run_project, artifact_version_id, direction, created_at)
            SELECT ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM run_artifact_links
                WHERE run_id IS ? AND run_name IS ? AND run_project IS ?
                  AND artifact_version_id = ? AND direction = ?
            )""",
            (
                run_id,
                run_name,
                run_project,
                version_id,
                direction,
                now,
                run_id,
                run_name,
                run_project,
                version_id,
                direction,
            ),
        )

    @staticmethod
    def insert_run_artifact_link(
        project: str,
        run_name: str | None,
        run_id: str | None,
        version_id: int,
        direction: str,
        run_project: str | None = None,
    ) -> None:
        db_path = SQLiteStorage.init_db(project)
        now = datetime.now(timezone.utc).isoformat()
        source = None
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                SQLiteStorage._insert_run_artifact_link_cursor(
                    conn,
                    run_name,
                    run_id,
                    version_id,
                    direction,
                    now,
                    canonical_project_name(run_project)
                    if run_project is not None
                    else None,
                )
                source = conn.execute(
                    """SELECT av.id AS version_id, av.version, av.size_bytes,
                        a.name, a.type
                    FROM artifact_versions av
                    JOIN artifacts a ON a.id = av.artifact_id
                    WHERE av.id = ?""",
                    (version_id,),
                ).fetchone()
                conn.commit()
        source_project = canonical_project_name(project)
        consumer_project = (
            canonical_project_name(run_project)
            if run_project is not None
            else source_project
        )
        if consumer_project == source_project or source is None:
            return
        consumer_db = SQLiteStorage.init_db(consumer_project)
        with SQLiteStorage._get_process_lock(consumer_project):
            with SQLiteStorage._get_connection(consumer_db) as conn:
                conn.execute(
                    """INSERT OR IGNORE INTO external_run_artifact_links
                    (run_id, run_name, source_project, source_version_id,
                     source_artifact, source_type, source_version,
                     source_size_bytes, direction, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run_id,
                        run_name,
                        source_project,
                        int(source["version_id"]),
                        source["name"],
                        source["type"],
                        int(source["version"]),
                        int(source["size_bytes"]),
                        direction,
                        now,
                    ),
                )
                conn.commit()

    @staticmethod
    def commit_artifact_version(
        project: str,
        name: str,
        type: str,
        description: str | None,
        manifest: Manifest,
        metadata: dict | None,
        aliases: list[str] | None,
        run_name: str | None,
        run_id: str | None,
        overwrite: bool = False,
    ) -> dict:
        """Commit a new artifact version and return its full manifest record.
        `latest` advances only when a new version is created, so re-logging
        identical or older content never regresses `latest`. Moving aliases are
        reassigned the same way: a content-dedup hit to an older version never
        drags an existing alias backward, but a first-time or forward tag lands.
        When `overwrite` is true, every other version and any now-unreferenced
        blobs are removed after the resulting version is committed.
        """
        db_path = SQLiteStorage.init_db(project)
        now = datetime.now(timezone.utc).isoformat()
        blobs_to_delete: set[Sha256Digest] = set()
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                artifact_id = SQLiteStorage._create_or_get_artifact_cursor(
                    conn, name, type, description, now
                )
                minimum_version = 0
                if overwrite:
                    obsolete_rows = conn.execute(
                        """SELECT manifest, version FROM artifact_versions
                        WHERE artifact_id = ?""",
                        (artifact_id,),
                    ).fetchall()
                    if obsolete_rows:
                        minimum_version = (
                            max(int(row["version"]) for row in obsolete_rows) + 1
                        )
                        obsolete_digests = {
                            Sha256Digest(entry["digest"])
                            for row in obsolete_rows
                            for entry in orjson.loads(row["manifest"])
                            if not references.is_reference_entry(entry)
                        }
                        conn.execute(
                            "DELETE FROM artifact_aliases WHERE artifact_id = ?",
                            (artifact_id,),
                        )
                        conn.execute(
                            """DELETE FROM run_artifact_links
                            WHERE artifact_version_id IN (
                                SELECT id FROM artifact_versions
                                WHERE artifact_id = ?
                            )""",
                            (artifact_id,),
                        )
                        conn.execute(
                            "DELETE FROM artifact_versions WHERE artifact_id = ?",
                            (artifact_id,),
                        )
                    else:
                        obsolete_digests = set()
                version_id, version_int, created = (
                    SQLiteStorage._insert_artifact_version_cursor(
                        conn,
                        artifact_id,
                        manifest,
                        metadata,
                        run_id,
                        run_name,
                        now,
                        minimum_version=minimum_version,
                    )
                )
                if overwrite:
                    referenced_digests = {
                        Sha256Digest(entry["digest"])
                        for row in conn.execute(
                            "SELECT manifest FROM artifact_versions"
                        ).fetchall()
                        for entry in orjson.loads(row["manifest"])
                        if not references.is_reference_entry(entry)
                    }
                    blobs_to_delete = obsolete_digests - referenced_digests

                if created or overwrite:
                    SQLiteStorage._reassign_alias_cursor(
                        conn, artifact_id, "latest", version_id
                    )
                for alias in aliases or []:
                    SQLiteStorage._reassign_alias_forward_cursor(
                        conn, artifact_id, alias, version_id, version_int
                    )
                SQLiteStorage._insert_run_artifact_link_cursor(
                    conn, run_name, run_id, version_id, "output", now
                )
                conn.commit()
                record = SQLiteStorage._get_artifact_manifest_cursor(
                    conn, name, f"v{version_int}"
                )
            for digest in blobs_to_delete:
                try:
                    blob = cas.blob_path(project, digest)
                    blob.unlink(missing_ok=True)
                    try:
                        blob.parent.rmdir()
                    except OSError:
                        pass
                except OSError as exc:
                    _emit_nonfatal_warning(
                        f"Could not remove pruned artifact blob {digest}: {exc}"
                    )
            assert record is not None
            return record

    @staticmethod
    def _get_artifact_manifest_cursor(
        conn: sqlite3.Connection,
        name: str,
        spec: str | None,
    ) -> dict | None:
        resolved = SQLiteStorage._resolve_artifact_version_cursor(conn, name, spec)
        if resolved is None:
            return None
        cursor = conn.cursor()
        row = cursor.execute(
            """SELECT av.id, av.version, av.manifest, av.manifest_digest,
                   av.metadata, av.size_bytes, av.producer_run_id,
                   av.producer_run_name, av.created_at,
                   a.name, a.type, a.description
            FROM artifact_versions av
            JOIN artifacts a ON a.id = av.artifact_id
            WHERE av.id = ?""",
            (resolved["version_id"],),
        ).fetchone()
        if row is None:
            return None
        alias_rows = cursor.execute(
            """SELECT alias FROM artifact_aliases
            WHERE artifact_version_id = ?""",
            (resolved["version_id"],),
        ).fetchall()
        return {
            "artifact_id": resolved["artifact_id"],
            "version_id": int(row["id"]),
            "version": int(row["version"]),
            "name": row["name"],
            "type": row["type"],
            "description": row["description"],
            "manifest": orjson.loads(row["manifest"]),
            "manifest_digest": row["manifest_digest"],
            "metadata": (
                orjson.loads(row["metadata"]) if row["metadata"] is not None else None
            ),
            "size_bytes": int(row["size_bytes"]),
            "producer_run_id": row["producer_run_id"],
            "producer_run_name": row["producer_run_name"],
            "created_at": row["created_at"],
            "aliases": [r["alias"] for r in alias_rows],
        }

    @staticmethod
    def get_artifact_manifest(
        project: str,
        name: str,
        spec: str | None,
    ) -> dict | None:
        SQLiteStorage._ensure_hub_loaded()
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return None
        with SQLiteStorage._get_connection(db_path) as conn:
            return SQLiteStorage._get_artifact_manifest_cursor(conn, name, spec)

    @staticmethod
    def get_artifacts(project: str) -> list[dict]:
        """List every artifact in `project` with its latest version, total
        version count, current aliases, and the size of the latest version,
        ordered by name."""
        return [
            {
                "name": art["name"],
                "type": art["type"],
                "description": art["description"],
                "num_versions": art["num_versions"],
                "latest_version": art["latest_version"],
                "size_bytes": (
                    art["versions"][0]["size_bytes"] if art["versions"] else None
                ),
                "aliases": sorted(
                    {alias for v in art["versions"] for alias in v["aliases"]}
                ),
                "created_at": art["created_at"],
            }
            for art in sorted(
                SQLiteStorage.list_artifacts(project), key=lambda a: a["name"]
            )
        ]

    @staticmethod
    def get_run_artifacts(
        project: str,
        run_name: str | None,
        run_id: str | None,
    ) -> dict[str, list[dict]]:
        """Artifact links for one run, including artifacts owned by another
        local project. Orphan link rows — a NULL run_id, or a run_id that
        belongs to no run record — are attributed by name, but only when this
        run is the sole run record with that name, mirroring
        get_run_artifact_counts."""
        SQLiteStorage._ensure_hub_loaded()
        empty = {"input": [], "output": []}
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return empty
        with SQLiteStorage._get_connection(db_path) as conn:
            has_run_project = "run_project" in SQLiteStorage._table_columns(
                conn, "run_artifact_links"
            )
            with_clause = ""
            if not SQLiteStorage._supports_run_ids(conn):
                name = run_name if run_name is not None else run_id
                if name is None:
                    return empty
                where = "ral.run_name = ?"
                params: tuple = (name,)
            else:
                identity = SQLiteStorage._resolve_run_identity(
                    conn, run_name=run_name, run_id=run_id, table="run_artifact_links"
                )
                if identity is None:
                    col, val = (
                        ("run_id", run_id)
                        if run_id is not None
                        else ("run_name", run_name)
                    )
                else:
                    col, val = identity
                if val is None:
                    return empty
                where = f"ral.{col} = ?"
                params = (val,)
                if col == "run_id" and run_name is not None:
                    records = SQLiteStorage._query_run_records(conn, project)
                    same_name = [r["id"] for r in records if r["name"] == run_name]
                    if same_name == [val]:
                        with_clause = """
                            WITH valid_run_ids AS (
                                SELECT DISTINCT run_id
                                FROM metrics
                                WHERE run_id IS NOT NULL
                                UNION
                                SELECT DISTINCT l.run_id
                                FROM run_artifact_links l
                                WHERE l.run_id IS NOT NULL
                                  AND l.run_name IS NOT NULL
                                  AND l.run_name NOT IN (
                                      SELECT run_name FROM metrics
                                      WHERE run_name IS NOT NULL
                                  )
                                  AND NOT EXISTS (
                                      SELECT 1 FROM metrics m
                                      WHERE m.run_id = l.run_id
                                  )
                            )
                        """
                        where = """
                            (ral.run_id = ? OR (
                                ral.run_name = ? AND (
                                    ral.run_id IS NULL OR NOT EXISTS (
                                        SELECT 1 FROM valid_run_ids valid
                                        WHERE valid.run_id = ral.run_id
                                    )
                                )
                            ))
                        """
                        params = (val, run_name)
            if has_run_project:
                where = (
                    f"({where}) AND (ral.run_project IS NULL OR ral.run_project = ?)"
                )
                params = (*params, canonical_project_name(project))
            cursor = conn.cursor()
            try:
                rows = cursor.execute(
                    f"""{with_clause}
                    SELECT ral.direction, MIN(ral.created_at) AS created_at,
                           av.id AS version_id, av.version, av.size_bytes,
                           a.name, a.type
                    FROM run_artifact_links ral
                    JOIN artifact_versions av ON av.id = ral.artifact_version_id
                    JOIN artifacts a ON a.id = av.artifact_id
                    WHERE {where}
                    GROUP BY ral.direction, av.id
                    ORDER BY created_at""",
                    params,
                ).fetchall()
            except sqlite3.OperationalError:
                return empty
            result: dict[str, list[dict]] = {"input": [], "output": []}
            for row in rows:
                result[row["direction"]].append(
                    {
                        "version_id": int(row["version_id"]),
                        "project": canonical_project_name(project),
                        "name": row["name"],
                        "type": row["type"],
                        "version": int(row["version"]),
                        "size_bytes": int(row["size_bytes"]),
                        "created_at": row["created_at"],
                    }
                )
            if SQLiteStorage._table_columns(conn, "external_run_artifact_links"):
                if run_id is not None:
                    external_where = "run_id = ?"
                    external_params = (run_id,)
                elif run_name is not None:
                    external_where = "run_name = ?"
                    external_params = (run_name,)
                else:
                    external_where = "0"
                    external_params = ()
                external_rows = conn.execute(
                    f"""SELECT direction, MIN(created_at) AS created_at,
                        source_project, source_version_id, source_artifact,
                        source_type, source_version, source_size_bytes
                    FROM external_run_artifact_links
                    WHERE {external_where}
                    GROUP BY direction, source_project, source_version_id
                    ORDER BY created_at""",
                    external_params,
                ).fetchall()
                for row in external_rows:
                    if row["direction"] not in result:
                        continue
                    result[row["direction"]].append(
                        {
                            "version_id": int(row["source_version_id"]),
                            "project": row["source_project"],
                            "name": row["source_artifact"],
                            "type": row["source_type"],
                            "version": int(row["source_version"]),
                            "size_bytes": int(row["source_size_bytes"]),
                            "created_at": row["created_at"],
                        }
                    )
        for direction in ("input", "output"):
            result[direction].sort(key=lambda item: item["created_at"] or "")
        return result

    @staticmethod
    def _link_run_identity_maps(
        conn: sqlite3.Connection, identities: set[tuple]
    ) -> tuple[bool, set, dict[str, set]]:
        """Folding maps for canonicalizing the run identities that appear on
        artifact link rows, equivalent to deriving them from
        get_run_records(project) but restricted to the given
        (run_id, run_name) pairs so no metrics-wide aggregation runs.
        Returns (legacy_metrics, record_ids, ids_by_name); when
        legacy_metrics is True link rows are keyed by name and both maps
        are empty."""
        legacy_metrics = not SQLiteStorage._supports_run_ids(conn)
        ids_by_name: dict[str, set] = {}
        names = sorted({n for _, n in identities if n is not None})
        ids = sorted({i for i, _ in identities if i is not None})
        if legacy_metrics or (not names and not ids):
            return legacy_metrics, set(), ids_by_name
        rows = []
        for column, values in (("run_name", names), ("run_id", ids)):
            for start in range(0, len(values), _SQL_IN_CHUNK):
                chunk = values[start : start + _SQL_IN_CHUNK]
                rows.extend(
                    conn.execute(
                        f"""SELECT DISTINCT run_id, run_name FROM metrics
                        WHERE {column} IN ({",".join("?" * len(chunk))})""",
                        chunk,
                    ).fetchall()
                )
        metric_ids = set()
        metric_names = set()
        for row in rows:
            if row["run_name"] is not None:
                metric_names.add(row["run_name"])
            if row["run_id"] is None:
                continue
            metric_ids.add(row["run_id"])
            if row["run_name"] is not None:
                ids_by_name.setdefault(row["run_name"], set()).add(row["run_id"])
        record_ids = set(metric_ids)
        for run_id, run_name in identities:
            if run_id is None or run_name is None:
                continue
            if run_name in metric_names or run_id in metric_ids:
                continue
            record_ids.add(run_id)
            ids_by_name.setdefault(run_name, set()).add(run_id)
        return legacy_metrics, record_ids, ids_by_name

    @staticmethod
    def _canonical_link_run_id(
        run_id, run_name, legacy_metrics: bool, record_ids: set, ids_by_name: dict
    ):
        """Canonical run id for a link row given the maps from
        _link_run_identity_maps: None when the metrics table is name-keyed,
        the row's own id when it belongs to a run record, otherwise the sole
        same-name record id when unambiguous."""
        if legacy_metrics:
            return None
        if run_id is not None and run_id in record_ids:
            return run_id
        owners = ids_by_name.get(run_name, ())
        return next(iter(owners)) if len(owners) == 1 else None

    @staticmethod
    def get_run_artifact_counts(project: str) -> list[dict]:
        """Input/output artifact link counts for every run in `project`,
        grouped by canonical run identity: name-keyed (run_id None) when the
        metrics table predates run ids, otherwise keyed by run_id with orphan
        rows (a NULL run_id, or a run_id belonging to no run record) folded
        into the sole same-name run record when unambiguous. Duplicate links
        to the same version and direction count once. Returns [] when the DB
        or the link table doesn't exist."""
        SQLiteStorage._ensure_hub_loaded()
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []
        with SQLiteStorage._get_connection(db_path) as conn:
            target_project = canonical_project_name(project)
            has_run_project = "run_project" in SQLiteStorage._table_columns(
                conn, "run_artifact_links"
            )
            local_scope = (
                "WHERE run_project IS NULL OR run_project = ?"
                if has_run_project
                else ""
            )
            local_params = (target_project,) if has_run_project else ()
            try:
                rows = conn.execute(
                    """SELECT DISTINCT run_id, run_name,
                        artifact_version_id, direction
                    FROM run_artifact_links """
                    + local_scope,
                    local_params,
                ).fetchall()
            except sqlite3.OperationalError:
                return []
            normalized_rows = [
                {
                    "run_id": row["run_id"],
                    "run_name": row["run_name"],
                    "artifact_version_id": row["artifact_version_id"],
                    "artifact_project": target_project,
                    "direction": row["direction"],
                }
                for row in rows
            ]
            if SQLiteStorage._table_columns(conn, "external_run_artifact_links"):
                external_rows = conn.execute(
                    """SELECT DISTINCT run_id, run_name, source_project,
                        source_version_id, direction
                    FROM external_run_artifact_links"""
                ).fetchall()
                normalized_rows.extend(
                    {
                        "run_id": row["run_id"],
                        "run_name": row["run_name"],
                        "artifact_version_id": row["source_version_id"],
                        "artifact_project": row["source_project"],
                        "direction": row["direction"],
                    }
                    for row in external_rows
                )
            legacy_metrics, record_ids, ids_by_name = (
                SQLiteStorage._link_run_identity_maps(
                    conn,
                    {(row["run_id"], row["run_name"]) for row in normalized_rows},
                )
            )
            counts: dict[tuple, dict] = {}
            links_by_key: dict[tuple, set] = {}
            for row in normalized_rows:
                run_name = row["run_name"]
                run_id = SQLiteStorage._canonical_link_run_id(
                    row["run_id"], run_name, legacy_metrics, record_ids, ids_by_name
                )
                key = (run_id, run_name)
                entry = counts.setdefault(
                    key,
                    {
                        "run_id": run_id,
                        "run_name": run_name,
                        "input": 0,
                        "output": 0,
                    },
                )
                link = (
                    row["artifact_project"],
                    row["artifact_version_id"],
                    row["direction"],
                )
                seen = links_by_key.setdefault(key, set())
                if link in seen:
                    continue
                seen.add(link)
                if row["direction"] in ("input", "output"):
                    entry[row["direction"]] += 1
            return list(counts.values())

    @staticmethod
    def get_artifact_consumers(project: str, version_id: int) -> list[dict]:
        """Runs that consumed a given artifact version as input (the reverse of
        the version's producer run). Returns [] when the DB or tables are
        absent."""
        SQLiteStorage._ensure_hub_loaded()
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []
        with SQLiteStorage._get_connection(db_path) as conn:
            run_project_expr = (
                "run_project"
                if "run_project"
                in SQLiteStorage._table_columns(conn, "run_artifact_links")
                else "NULL"
            )
            try:
                rows = conn.execute(
                    f"""SELECT run_name, run_id,
                        {run_project_expr} AS run_project, created_at
                    FROM run_artifact_links
                    WHERE artifact_version_id = ? AND direction = 'input'
                    ORDER BY created_at""",
                    (version_id,),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
            return [
                {
                    "run_name": r["run_name"],
                    "run_id": r["run_id"],
                    "project": r["run_project"] or canonical_project_name(project),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    @staticmethod
    def get_artifact_lineage(project: str, version_id: int) -> dict:
        """Connected component of the bipartite run/artifact-version lineage
        graph containing `version_id`, as {focus, truncated, nodes, edges}.
        Artifact nodes are keyed "art:{version_id}"; run nodes
        "run:{run_id}", or "run:name:{run_name}" when no canonical run id
        exists, using the same identity folding as get_run_artifact_counts.
        Edges point run->artifact for output links and artifact->run for
        input links. Traversal queries only the current artifact/run frontier
        and stops at the configured node, edge, or link-row budgets. Returns
        empty nodes/edges when the DB, tables, or the version itself are
        absent."""
        focus = f"art:{version_id}"
        empty = {"focus": focus, "truncated": False, "nodes": [], "edges": []}
        SQLiteStorage._ensure_hub_loaded()
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return empty
        with SQLiteStorage._get_connection(db_path) as conn:
            lineage_run_project_expr = (
                "run_project"
                if "run_project"
                in SQLiteStorage._table_columns(conn, "run_artifact_links")
                else "NULL"
            )
            truncated = False
            row_budget_hit = False
            link_rows_read = 0
            links_available = True
            node_ids = {focus}
            edge_meta: dict[tuple[str, str, str], str] = {}
            run_meta: dict[str, dict] = {}

            def query_links(where: str, params: list) -> list[sqlite3.Row]:
                nonlocal truncated
                nonlocal row_budget_hit
                nonlocal link_rows_read
                nonlocal links_available
                if not links_available or row_budget_hit:
                    return []
                remaining = _MAX_LINEAGE_LINK_ROWS - link_rows_read
                if remaining <= 0:
                    truncated = True
                    row_budget_hit = True
                    return []
                try:
                    rows = conn.execute(
                        f"""SELECT id, run_id, run_name,
                            {lineage_run_project_expr} AS run_project,
                            artifact_version_id,
                            direction, created_at
                        FROM run_artifact_links
                        WHERE direction IN ('input', 'output') AND ({where})
                        ORDER BY id
                        LIMIT ?""",
                        (*params, remaining + 1),
                    ).fetchall()
                except sqlite3.OperationalError:
                    links_available = False
                    return []
                if len(rows) > remaining:
                    rows = rows[:remaining]
                    truncated = True
                    row_budget_hit = True
                link_rows_read += len(rows)
                return rows

            def links_for_versions(version_ids: set[int]) -> list[sqlite3.Row]:
                rows = []
                values = sorted(version_ids)
                for start in range(0, len(values), _SQL_IN_CHUNK):
                    chunk = values[start : start + _SQL_IN_CHUNK]
                    placeholders = ",".join("?" * len(chunk))
                    rows.extend(
                        query_links(f"artifact_version_id IN ({placeholders})", chunk)
                    )
                    if row_budget_hit:
                        break
                return rows

            def links_for_run_identities(identities: set[tuple]) -> list[sqlite3.Row]:
                """Fetch rows that could fold into the frontier run identities.

                Both columns are queried because an orphaned id can fold into a
                same-name run record and a renamed run can retain the same id.
                The paired indexes keep both sides of the OR bounded to the
                requested frontier.
                """
                ids = sorted({run_id for run_id, _ in identities if run_id is not None})
                names = sorted(
                    {run_name for _, run_name in identities if run_name is not None}
                )
                include_null_identity = (None, None) in identities
                chunk_size = max(1, _SQL_IN_CHUNK // 2)
                value_count = max(
                    len(ids), len(names), 1 if include_null_identity else 0
                )
                rows = []
                for start in range(0, value_count, chunk_size):
                    id_chunk = ids[start : start + chunk_size]
                    name_chunk = names[start : start + chunk_size]
                    clauses = []
                    params = []
                    if id_chunk:
                        clauses.append(f"run_id IN ({','.join('?' * len(id_chunk))})")
                        params.extend(id_chunk)
                    if name_chunk:
                        clauses.append(
                            f"run_name IN ({','.join('?' * len(name_chunk))})"
                        )
                        params.extend(name_chunk)
                    if start == 0 and include_null_identity:
                        clauses.append("(run_id IS NULL AND run_name IS NULL)")
                    if not clauses:
                        continue
                    rows.extend(query_links(" OR ".join(clauses), params))
                    if row_budget_hit:
                        break
                return rows

            def identity_maps(rows: list[sqlite3.Row]):
                return SQLiteStorage._link_run_identity_maps(
                    conn, {(row["run_id"], row["run_name"]) for row in rows}
                )

            def canonical_run(row, maps) -> tuple[str, str | None]:
                legacy_metrics, record_ids, ids_by_name = maps
                run_id = SQLiteStorage._canonical_link_run_id(
                    row["run_id"],
                    row["run_name"],
                    legacy_metrics,
                    record_ids,
                    ids_by_name,
                )
                run_key = (
                    f"run:{run_id}"
                    if run_id is not None
                    else f"run:name:{row['run_name']}"
                )
                return run_key, run_id

            artifact_frontier = {version_id}
            expanded_artifacts = set()
            expanded_runs = set()
            stop_traversal = False

            while artifact_frontier and not stop_traversal:
                artifact_frontier -= expanded_artifacts
                if not artifact_frontier:
                    break
                expanded_artifacts.update(artifact_frontier)
                artifact_rows = links_for_versions(artifact_frontier)
                if not artifact_rows:
                    break

                preliminary_maps = identity_maps(artifact_rows)
                seed_rows = []
                for row in artifact_rows:
                    run_key, _ = canonical_run(row, preliminary_maps)
                    if run_key not in expanded_runs:
                        seed_rows.append(row)
                if not seed_rows:
                    artifact_frontier = set()
                    continue

                seed_identities = {
                    (row["run_id"], row["run_name"]) for row in seed_rows
                }
                run_rows = (
                    [] if row_budget_hit else links_for_run_identities(seed_identities)
                )
                stage_by_id = {
                    int(row["id"]): row for row in (*artifact_rows, *run_rows)
                }
                stage_rows = list(stage_by_id.values())
                maps = identity_maps(stage_rows)
                allowed_runs = {
                    canonical_run(row, maps)[0] for row in seed_rows
                } - expanded_runs
                expanded_runs.update(allowed_runs)

                next_artifacts = set()
                ordered_rows = sorted(
                    stage_rows, key=lambda row: (row["created_at"] or "", row["id"])
                )
                for row in ordered_rows:
                    run_key, run_id = canonical_run(row, maps)
                    if run_key not in allowed_runs:
                        continue
                    art_id = int(row["artifact_version_id"])
                    art_key = f"art:{art_id}"
                    new_node_ids = {
                        candidate
                        for candidate in (run_key, art_key)
                        if candidate not in node_ids
                    }
                    if len(node_ids) + len(new_node_ids) > _MAX_LINEAGE_NODES:
                        truncated = True
                        stop_traversal = True
                        break

                    if row["direction"] == "output":
                        source, target = run_key, art_key
                    else:
                        source, target = art_key, run_key
                    edge_key = (source, target, row["direction"])
                    if (
                        edge_key not in edge_meta
                        and len(edge_meta) >= _MAX_LINEAGE_EDGES
                    ):
                        truncated = True
                        stop_traversal = True
                        break

                    node_ids.update(new_node_ids)
                    if art_id not in expanded_artifacts:
                        next_artifacts.add(art_id)

                    current_meta = run_meta.get(run_key)
                    if current_meta is None or (row["created_at"] or "") < (
                        current_meta["created_at"] or ""
                    ):
                        run_meta[run_key] = {
                            "run_id": run_id,
                            "run_name": row["run_name"],
                            "project": row["run_project"]
                            or canonical_project_name(project),
                            "created_at": row["created_at"],
                        }
                    created_at = edge_meta.get(edge_key)
                    if created_at is None or (row["created_at"] or "") < (
                        created_at or ""
                    ):
                        edge_meta[edge_key] = row["created_at"]

                artifact_frontier = next_artifacts
                if row_budget_hit:
                    stop_traversal = True

            version_ids = sorted(
                int(node_id[4:]) for node_id in node_ids if node_id.startswith("art:")
            )
            placeholders = ",".join("?" * len(version_ids))
            try:
                version_rows = conn.execute(
                    f"""SELECT av.id, av.version, av.size_bytes, av.created_at,
                        av.producer_run_id, av.producer_run_name,
                        json_array_length(av.manifest) AS num_files,
                        a.name, a.type
                    FROM artifact_versions av
                    JOIN artifacts a ON a.id = av.artifact_id
                    WHERE av.id IN ({placeholders})""",
                    version_ids,
                ).fetchall()
                alias_rows = conn.execute(
                    f"""SELECT artifact_version_id, alias FROM artifact_aliases
                    WHERE artifact_version_id IN ({placeholders})
                    ORDER BY alias""",
                    version_ids,
                ).fetchall()
            except sqlite3.OperationalError:
                return empty

            aliases_by_version: dict[int, list[str]] = {}
            for row in alias_rows:
                aliases_by_version.setdefault(
                    int(row["artifact_version_id"]), []
                ).append(row["alias"])

            hydrated = {int(row["id"]) for row in version_rows}
            if version_id not in hydrated:
                return empty
            run_keys = set(run_meta) & node_ids
            node_ids = {f"art:{v}" for v in hydrated} | run_keys

            nodes = []
            for row in sorted(version_rows, key=lambda r: int(r["id"])):
                vid = int(row["id"])
                nodes.append(
                    {
                        "id": f"art:{vid}",
                        "kind": "artifact",
                        "version_id": vid,
                        "artifact_name": row["name"],
                        "artifact_type": row["type"],
                        "version": int(row["version"]),
                        "aliases": aliases_by_version.get(vid, []),
                        "size_bytes": int(row["size_bytes"]),
                        "num_files": int(row["num_files"]),
                        "created_at": row["created_at"],
                        "producer_run_id": row["producer_run_id"],
                        "producer_run_name": row["producer_run_name"],
                    }
                )
            for run_key in sorted(run_keys):
                meta = run_meta[run_key]
                node = {
                    "id": run_key,
                    "kind": "run",
                    "run_id": meta["run_id"],
                    "run_name": meta["run_name"],
                    "created_at": meta["created_at"],
                }
                if meta["project"] != canonical_project_name(project):
                    node["project"] = meta["project"]
                nodes.append(node)

            edges = [
                {
                    "source": source,
                    "target": target,
                    "direction": direction,
                    "created_at": created_at,
                }
                for (source, target, direction), created_at in sorted(
                    edge_meta.items(),
                    key=lambda item: (
                        item[1] or "",
                        item[0][0],
                        item[0][1],
                        item[0][2],
                    ),
                )
                if source in node_ids and target in node_ids
            ]

            return {
                "focus": focus,
                "truncated": truncated,
                "nodes": nodes,
                "edges": edges,
            }

    @staticmethod
    def list_artifacts(project: str) -> list[dict]:
        """List every artifact in a project with per-version summaries
        (version, aliases, size, file count), but not the file manifests or
        metadata themselves. Artifacts are ordered by type then name; each
        artifact's versions are newest-first. Returns [] when the project
        DB or the artifact tables don't exist yet."""
        SQLiteStorage._ensure_hub_loaded()
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []
        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                artifact_rows = cursor.execute(
                    """SELECT id, name, type, description, created_at
                    FROM artifacts ORDER BY type, name"""
                ).fetchall()
                version_rows = cursor.execute(
                    """SELECT id, artifact_id, version,
                           json_array_length(manifest) AS num_files,
                           size_bytes, created_at
                    FROM artifact_versions
                    ORDER BY artifact_id, version DESC"""
                ).fetchall()
                alias_rows = cursor.execute(
                    "SELECT alias, artifact_version_id FROM artifact_aliases"
                ).fetchall()
            except sqlite3.OperationalError:
                return []

            aliases_by_version: dict[int, list[str]] = {}
            for row in alias_rows:
                aliases_by_version.setdefault(
                    int(row["artifact_version_id"]), []
                ).append(row["alias"])

            versions_by_artifact: dict[int, list[dict]] = {}
            for row in version_rows:
                versions_by_artifact.setdefault(int(row["artifact_id"]), []).append(
                    {
                        "version_id": int(row["id"]),
                        "version": int(row["version"]),
                        "aliases": aliases_by_version.get(int(row["id"]), []),
                        "size_bytes": int(row["size_bytes"]),
                        "num_files": int(row["num_files"]),
                        "created_at": row["created_at"],
                    }
                )

            result = []
            for art in artifact_rows:
                versions = versions_by_artifact.get(int(art["id"]), [])
                result.append(
                    {
                        "name": art["name"],
                        "type": art["type"],
                        "description": art["description"],
                        "created_at": art["created_at"],
                        "num_versions": len(versions),
                        "latest_version": versions[0]["version"] if versions else None,
                        "versions": versions,
                    }
                )
            return result

    @staticmethod
    def enqueue_artifact_blob_uploads(
        project: str,
        space_id: str,
        blobs: list[tuple[Sha256Digest, str]],
        run_name: str | None,
        run_id: str | None,
    ) -> None:
        """Enqueue one pending_uploads row per `(digest, local_blob_path)` in
        a single connection/transaction."""
        if not blobs:
            return
        db_path = SQLiteStorage.init_db(project)
        now = datetime.now(timezone.utc).isoformat()
        with SQLiteStorage._get_process_lock(project):
            with SQLiteStorage._get_connection(db_path) as conn:
                include_run_id = SQLiteStorage._supports_run_ids(
                    conn, "pending_uploads"
                )
                rows = [
                    SQLiteStorage._pending_upload_cols_vals(
                        include_run_id=include_run_id,
                        space_id=space_id,
                        run_id=run_id,
                        run_name=run_name,
                        step=None,
                        file_path=file_path,
                        relative_path=None,
                        kind=ARTIFACT_BLOB_UPLOAD_KIND,
                        digest=digest,
                        created_at=now,
                    )
                    for digest, file_path in blobs
                ]
                cols = rows[0][0]
                placeholders = ", ".join("?" for _ in cols)
                conn.executemany(
                    f"INSERT INTO pending_uploads ({', '.join(cols)}) VALUES ({placeholders})",
                    [vals for _, vals in rows],
                )
                conn.commit()

    @staticmethod
    def list_artifact_blobs_present(
        project: str,
        digests: list[Sha256Digest],
    ) -> set[Sha256Digest]:
        SQLiteStorage._ensure_hub_loaded()
        present: set[Sha256Digest] = set()
        for digest in digests:
            if not cas.SHA256_DIGEST_RE.match(digest):
                continue
            if cas.blob_path(project, digest).is_file():
                present.add(digest)
        return present

    @staticmethod
    def get_all_logs_for_sync(project: str) -> list[dict]:
        return SQLiteStorage._get_all_for_sync(
            project,
            "metrics",
            order_by="run_name, step",
            extra_fields=["step"],
            include_config=True,
        )

    @staticmethod
    def get_all_system_logs_for_sync(project: str) -> list[dict]:
        return SQLiteStorage._get_all_for_sync(
            project, "system_metrics", order_by="run_name, timestamp"
        )

    @staticmethod
    def _get_all_for_sync(
        project: str,
        table: str,
        order_by: str,
        extra_fields: list[str] | None = None,
        include_config: bool = False,
    ) -> list[dict]:
        db_path = SQLiteStorage.get_project_db_path(project)
        if not db_path.exists():
            return []
        extra_cols = ", ".join(extra_fields) + ", " if extra_fields else ""
        with SQLiteStorage._get_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                run_id_col = (
                    "run_id, " if SQLiteStorage._supports_run_ids(conn, table) else ""
                )
                cursor.execute(
                    f"""SELECT timestamp, {run_id_col}run_name, {extra_cols}metrics, log_id
                    FROM {table} ORDER BY {order_by}"""
                )
            except sqlite3.OperationalError:
                return []
            rows = cursor.fetchall()
            results = []
            for row in rows:
                metrics = deserialize_values(orjson.loads(row["metrics"]))
                entry = {
                    "project": project,
                    "run": row["run_name"],
                    "run_id": row["run_name"],
                    "metrics": metrics,
                    "timestamp": row["timestamp"],
                    "log_id": row["log_id"],
                }
                if "run_id" in row.keys():
                    entry["run_id"] = row["run_id"]
                for field in extra_fields or []:
                    entry[field] = row[field]
                if include_config:
                    entry["config"] = None
                results.append(entry)
            return results
