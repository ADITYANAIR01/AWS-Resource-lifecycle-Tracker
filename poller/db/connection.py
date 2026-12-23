"""SQLite connection handling for the poller (sole writer).

Design:
  - One fresh connection per caller (no pool): sqlite3 connections are cheap,
    and a fresh connection per poll cycle makes transaction poisoning
    impossible (close() rolls back any open transaction).
  - Autocommit mode (isolation_level=None): statements commit immediately;
    atomic multi-statement work uses explicit BEGIN IMMEDIATE ... COMMIT.
  - WAL journal so the dashboard can read while the poller writes.
  - Schema v4 applied automatically on init_pool() (embedded DDL below;
    keep in sync with db/schema.sqlite.sql).
"""

import os
import sqlite3
from datetime import UTC, datetime

from utils.logger import get_logger

logger = get_logger("poller.db")

_initialised = False

SCHEMA_SQL = "-- =============================================================================\n-- AWS Resource Lifecycle Tracker — SQLite schema v4\n-- Single-writer design: poller is the only writer, dashboard reads via WAL.\n-- Timestamps are UTC ISO-8601 text (e.g. 2026-01-01T12:00:00+00:00) written by\n-- application code; lexicographic order == chronological order.\n-- Safe to run repeatedly (IF NOT EXISTS). Applied automatically on startup by\n-- db.connection.init_pool() in both app and poller.\n-- =============================================================================\n\nCREATE TABLE IF NOT EXISTS resources (\n    resource_id         TEXT    NOT NULL,\n    resource_type       TEXT    NOT NULL,\n    resource_name       TEXT,\n    account_id          TEXT    NOT NULL,\n    region              TEXT    NOT NULL,\n    state               TEXT,\n    created_at          TEXT,\n    first_seen          TEXT    NOT NULL,\n    last_seen           TEXT    NOT NULL,\n    last_modified       TEXT,\n    last_activity_at    TEXT,\n    tags                TEXT    NOT NULL DEFAULT '{}',\n    estimated_cost_usd  REAL    NOT NULL DEFAULT 0,   -- lifetime-to-date accrual (legacy semantics)\n    run_rate_usd        REAL    NOT NULL DEFAULT 0,   -- NEW: estimated monthly run-rate\n    is_active           INTEGER NOT NULL DEFAULT 1,\n    deleted_at          TEXT,\n    -- Findings fields (nullable = not evaluated for this type yet)\n    is_public           INTEGER,\n    encrypted           INTEGER,\n    key_age_days        INTEGER,\n    PRIMARY KEY (account_id, region, resource_type, resource_id)\n);\n\nCREATE TABLE IF NOT EXISTS resource_snapshots (\n    id                  INTEGER PRIMARY KEY AUTOINCREMENT,\n    resource_id         TEXT    NOT NULL,\n    resource_type       TEXT    NOT NULL,\n    account_id          TEXT    NOT NULL DEFAULT '',\n    region              TEXT    NOT NULL DEFAULT '',\n    polled_at           TEXT    NOT NULL,\n    state               TEXT,\n    tags                TEXT    NOT NULL DEFAULT '{}',\n    estimated_cost_usd  REAL    NOT NULL DEFAULT 0,\n    run_rate_usd        REAL    NOT NULL DEFAULT 0,\n    raw_api_response    TEXT\n);\n\nCREATE TABLE IF NOT EXISTS alerts (\n    id                  INTEGER PRIMARY KEY AUTOINCREMENT,\n    resource_id         TEXT    NOT NULL,\n    resource_type       TEXT    NOT NULL,\n    account_id          TEXT    NOT NULL DEFAULT '',\n    region              TEXT    NOT NULL DEFAULT '',\n    alert_type          TEXT    NOT NULL,\n    severity            TEXT    NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),\n    message             TEXT    NOT NULL,\n    triggered_at        TEXT    NOT NULL,\n    resolved_at         TEXT,\n    notified            INTEGER NOT NULL DEFAULT 0,\n    acknowledged        INTEGER NOT NULL DEFAULT 0,\n    resolution_notified INTEGER NOT NULL DEFAULT 0\n);\n\nCREATE TABLE IF NOT EXISTS poller_runs (\n    id                  INTEGER PRIMARY KEY AUTOINCREMENT,\n    started_at          TEXT    NOT NULL,\n    completed_at        TEXT,\n    resources_found     INTEGER NOT NULL DEFAULT 0,\n    resources_new       INTEGER NOT NULL DEFAULT 0,\n    resources_updated   INTEGER NOT NULL DEFAULT 0,\n    resources_deleted   INTEGER NOT NULL DEFAULT 0,\n    alerts_triggered    INTEGER NOT NULL DEFAULT 0,\n    alerts_resolved     INTEGER NOT NULL DEFAULT 0,\n    status              TEXT CHECK (status IN ('running', 'success', 'partial_failure', 'failed')),\n    error_log           TEXT\n);\n\nCREATE TABLE IF NOT EXISTS cost_actuals (\n    date        TEXT    NOT NULL,\n    service     TEXT    NOT NULL,\n    amount_usd  REAL    NOT NULL DEFAULT 0,\n    PRIMARY KEY (date, service)\n);\n\nCREATE TABLE IF NOT EXISTS remediation_actions (\n    id              INTEGER PRIMARY KEY AUTOINCREMENT,\n    created_at      TEXT    NOT NULL,\n    actor           TEXT,\n    account_id      TEXT,\n    region          TEXT,\n    resource_type   TEXT,\n    resource_id     TEXT,\n    action          TEXT,\n    status          TEXT,\n    detail          TEXT\n);\n\nCREATE TABLE IF NOT EXISTS schema_meta (\n    version INTEGER NOT NULL\n);\nINSERT OR IGNORE INTO schema_meta(version) VALUES (4);\n\n-- Lookup / list indexes\nCREATE INDEX IF NOT EXISTS idx_resources_type         ON resources(resource_type);\nCREATE INDEX IF NOT EXISTS idx_resources_active       ON resources(is_active);\nCREATE INDEX IF NOT EXISTS idx_resources_account      ON resources(account_id);\nCREATE INDEX IF NOT EXISTS idx_resources_region       ON resources(region, is_active);\nCREATE INDEX IF NOT EXISTS idx_resources_type_active  ON resources(resource_type, is_active);\nCREATE INDEX IF NOT EXISTS idx_resources_state        ON resources(state, is_active);\nCREATE INDEX IF NOT EXISTS idx_resources_first_seen   ON resources(first_seen DESC);\nCREATE INDEX IF NOT EXISTS idx_resources_created      ON resources(created_at);\nCREATE INDEX IF NOT EXISTS idx_resources_iam_activity ON resources(last_activity_at)\n    WHERE resource_type = 'iam_user';\nCREATE INDEX IF NOT EXISTS idx_snapshots_resource     ON resource_snapshots(resource_id, resource_type);\nCREATE INDEX IF NOT EXISTS idx_snapshots_polled_at    ON resource_snapshots(polled_at);\nCREATE INDEX IF NOT EXISTS idx_alerts_resource        ON alerts(resource_id, resource_type);\nCREATE INDEX IF NOT EXISTS idx_alerts_unresolved      ON alerts(resolved_at) WHERE resolved_at IS NULL;\nCREATE INDEX IF NOT EXISTS idx_alerts_unnotified      ON alerts(notified) WHERE notified = 0;\nCREATE INDEX IF NOT EXISTS idx_alerts_triggered       ON alerts(triggered_at DESC);\nCREATE INDEX IF NOT EXISTS idx_poller_runs_started    ON poller_runs(started_at DESC);\n-- Exactly one open alert per (resource, type, alert_type): dedup race impossible\nCREATE UNIQUE INDEX IF NOT EXISTS idx_alerts_one_open\n    ON alerts(resource_id, resource_type, alert_type) WHERE resolved_at IS NULL;\n"

def db_path() -> str:
    return os.environ.get("DATABASE_PATH") or os.environ.get("DB_PATH") or "lifecycle.db"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class _Cursor:
    """sqlite3 cursor wrapper adding the context-manager + dict behaviour
    the query layer was written against (psycopg2-style `with conn.cursor()`)."""

    def __init__(self, cur):
        self._cur = cur

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def execute(self, sql, params=()):
        self._cur.execute(sql, params)
        return self

    def executescript(self, sql):
        self._cur.executescript(sql)
        return self

    def executemany(self, sql, seq):
        self._cur.executemany(sql, seq)
        return self

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    @property
    def rowcount(self):
        return self._cur.rowcount

    @property
    def lastrowid(self):
        return self._cur.lastrowid

    def close(self):
        self._cur.close()


class _Connection(sqlite3.Connection):
    def cursor(self, *args, **kwargs):
        return _Cursor(super().cursor(*args, **kwargs))

    def executescript(self, sql):
        return super().executescript(sql)


def _connect() -> _Connection:
    path = db_path()
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, factory=_Connection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_pool() -> None:
    """Create/open the database and apply schema v4 if needed. Idempotent."""
    global _initialised
    if _initialised:
        return
    conn = _connect()
    try:
        conn.executescript(SCHEMA_SQL)
        _initialised = True
        logger.info(f"SQLite database ready at {db_path()}")
    finally:
        conn.close()


def get_connection() -> _Connection:
    if not _initialised:
        init_pool()
    return _connect()


def release_connection(conn) -> None:
    """Close a connection (rolls back any open transaction). Replaces the
    old pool putconn — there is no pool to poison anymore."""
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def close_pool() -> None:
    global _initialised
    _initialised = False
    logger.info("Database connection handling closed")


def dict_row(row):
    return dict(row) if row is not None else None
