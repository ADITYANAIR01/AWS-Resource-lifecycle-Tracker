"""
All database read/write operations for the poller (SQLite, schema v4).

Rules:
  - No SQL lives anywhere else in the codebase
  - Every query uses parameterized placeholders — never string formatting
  - Every function takes a connection as its first argument
  - JSON columns (tags, raw_api_response) are stored as TEXT and encoded here
  - Timestamps are UTC ISO-8601 strings (now_iso / _iso helpers)
"""

import json
from datetime import UTC, datetime
from decimal import Decimal

from utils.logger import get_logger

from db.connection import now_iso

logger = get_logger("poller.db.queries")


def _iso(value):
    """Normalize a datetime/date/str/None to an ISO-8601 UTC string or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat(timespec="seconds")
    return str(value)


def _int_or_none(value):
    return None if value is None else int(value)


def _num(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, Decimal):
        return float(value)
    return float(value)


def _make_serializable(obj):
    """Convert boto3 response types to JSON-serializable equivalents."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return str(obj)
    elif isinstance(obj, dict):
        return {k: _make_serializable(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_make_serializable(i) for i in obj]
    return obj


def _parse_stored_ts(value):
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


# =============================================================================
# Poll Lock (atomic: check + stale handling + insert in one IMMEDIATE txn)
# =============================================================================

def acquire_poll_lock(conn) -> int | None:
    """Atomically claim the poll slot. Returns the new poller_runs id, or
    None if a fresh (<30 min) run is already in progress.

    The poller is the sole writer and BEGIN IMMEDIATE serializes claimants,
    so two pollers can never both pass (reproduced race on the old
    SELECT-then-INSERT Postgres version)."""
    with conn.cursor() as cur:
        cur.execute("BEGIN IMMEDIATE")
        try:
            cur.execute(
                """
                SELECT id, started_at FROM poller_runs
                WHERE status = 'running'
                ORDER BY started_at DESC LIMIT 1
                """
            )
            row = cur.fetchone()
            if row is not None:
                started = _parse_stored_ts(row[1])
                age_minutes = (
                    (datetime.now(UTC) - started).total_seconds() / 60
                    if started else 9999
                )
                if age_minutes < 30:
                    logger.warning(
                        f"Poll cycle already running (run_id={row[0]}, "
                        f"started {age_minutes:.1f} min ago) — skipping"
                    )
                    conn.commit()
                    return None
                logger.warning(
                    f"Stale poll lock (run_id={row[0]}, {age_minutes:.1f} min ago) "
                    "— marking failed and proceeding"
                )
                cur.execute(
                    """
                    UPDATE poller_runs
                    SET status = 'failed', completed_at = ?,
                        error_log = 'Marked failed by lock cleanup'
                    WHERE id = ?
                    """,
                    (now_iso(), row[0]),
                )
            cur.execute(
                "INSERT INTO poller_runs (status, started_at) VALUES ('running', ?) RETURNING id",
                (now_iso(),),
            )
            run_id = cur.fetchone()[0]
            conn.commit()
            return run_id
        except Exception:
            conn.rollback()
            raise


def insert_poller_run(conn) -> int:
    """Kept for compatibility (manage.py paths); normal flow uses the
    run_id returned by acquire_poll_lock."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO poller_runs (status, started_at) VALUES ('running', ?) RETURNING id",
            (now_iso(),),
        )
        return cur.fetchone()[0]


def update_poller_run(
    conn,
    run_id: int,
    status: str,
    resources_found: int = 0,
    resources_new: int = 0,
    resources_updated: int = 0,
    resources_deleted: int = 0,
    alerts_triggered: int = 0,
    alerts_resolved: int = 0,
    error_log: str | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE poller_runs SET
                status = ?, completed_at = ?,
                resources_found = ?, resources_new = ?, resources_updated = ?,
                resources_deleted = ?, alerts_triggered = ?, alerts_resolved = ?,
                error_log = ?
            WHERE id = ?
            """,
            (
                status, now_iso(), resources_found, resources_new,
                resources_updated, resources_deleted, alerts_triggered,
                alerts_resolved, error_log, run_id,
            ),
        )
        conn.commit()


# =============================================================================
# Resource Upsert
# =============================================================================

def insert_or_update_resource(conn, resource: dict) -> str:
    """Insert or update a resource. Returns 'inserted' or 'updated'.

    Clock contract (see alerts/rules.py header):
      - last_seen moves on EVERY upsert (liveness heartbeat).
      - last_modified moves ONLY when state changes (CASE below).
      - last_activity_at written through verbatim (IAM activity clock).
    Conflict target is the v2 PK (account, region, type, id)."""
    now = now_iso()
    tags_text = json.dumps(resource.get("tags") or {})
    pk = (
        resource["account_id"], resource["region"],
        resource["resource_type"], resource["resource_id"],
    )
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT 1 FROM resources
            WHERE account_id = ? AND region = ? AND resource_type = ? AND resource_id = ?
            """,
            pk,
        )
        existed = cur.fetchone() is not None

        cur.execute(
            """
            INSERT INTO resources (
                resource_id, resource_type, resource_name,
                account_id, region, state, created_at,
                first_seen, last_seen, last_modified, last_activity_at,
                tags, estimated_cost_usd, run_rate_usd, is_active,
                is_public, encrypted, key_age_days
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT (account_id, region, resource_type, resource_id) DO UPDATE SET
                resource_name      = excluded.resource_name,
                state              = excluded.state,
                last_seen          = excluded.last_seen,
                last_modified      = CASE
                    WHEN resources.state IS NOT excluded.state
                    THEN excluded.last_modified
                    ELSE resources.last_modified
                END,
                last_activity_at   = excluded.last_activity_at,
                tags               = excluded.tags,
                estimated_cost_usd = excluded.estimated_cost_usd,
                run_rate_usd       = excluded.run_rate_usd,
                is_public          = excluded.is_public,
                encrypted          = excluded.encrypted,
                key_age_days       = excluded.key_age_days,
                is_active          = 1,
                deleted_at         = NULL
            """,
            (
                resource["resource_id"],
                resource["resource_type"],
                resource.get("resource_name"),
                resource["account_id"],
                resource["region"],
                resource.get("state"),
                _iso(resource.get("created_at")),
                now, now, now,
                _iso(resource.get("last_activity_at")),
                tags_text,
                _num(resource.get("estimated_cost_usd", 0)),
                _num(resource.get("run_rate_usd", resource.get("estimated_cost_usd", 0))),
                _int_or_none(resource.get("is_public")),
                _int_or_none(resource.get("encrypted")),
                _int_or_none(resource.get("key_age_days")),
            ),
        )
        conn.commit()
        return "updated" if existed else "inserted"


# =============================================================================
# Snapshot History
# =============================================================================

_SNAPSHOT_SQL = """
    INSERT INTO resource_snapshots (
        resource_id, resource_type, account_id, region, polled_at,
        state, tags, estimated_cost_usd, run_rate_usd, raw_api_response
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _snapshot_params(resource: dict, polled_at: str) -> tuple:
    return (
        resource["resource_id"],
        resource["resource_type"],
        resource.get("account_id", ""),
        resource.get("region", ""),
        polled_at,
        resource.get("state"),
        json.dumps(resource.get("tags") or {}),
        _num(resource.get("estimated_cost_usd", 0)),
        _num(resource.get("run_rate_usd", resource.get("estimated_cost_usd", 0))),
        json.dumps(_make_serializable(resource.get("raw_api_response") or {})),
    )


def insert_resource_snapshot(conn, resource: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(_SNAPSHOT_SQL, _snapshot_params(resource, now_iso()))
        conn.commit()


def insert_resource_snapshots(conn, resources: list[dict]) -> None:
    """Batch-insert snapshots for a whole collector run (one timestamp)."""
    if not resources:
        return
    polled_at = now_iso()
    params = [_snapshot_params(r, polled_at) for r in resources]
    with conn.cursor() as cur:
        cur.executemany(_SNAPSHOT_SQL, params)
        conn.commit()


# =============================================================================
# Soft Delete (scoped to account+region; global types pass region=None)
# =============================================================================

def get_active_resource_ids(conn, resource_type: str, region: str | None = None,
                            account_id: str | None = None) -> set:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT resource_id FROM resources
            WHERE resource_type = ? AND is_active = 1
              AND (? IS NULL OR region = ?)
              AND (? IS NULL OR account_id = ?)
            """,
            (resource_type, region, region, account_id, account_id),
        )
        return {row[0] for row in cur.fetchall()}


def soft_delete_resources(conn, resource_type: str, resource_ids: list,
                          region: str | None = None,
                          account_id: str | None = None) -> int:
    if not resource_ids:
        return 0
    # Only the placeholder *count* is interpolated (values stay bound).
    placeholders = ", ".join("?" for _ in resource_ids)
    sql = (
        "UPDATE resources SET is_active = 0, deleted_at = ? "
        "WHERE resource_type = ? "
        "AND resource_id IN (" + placeholders + ") "
        "AND (? IS NULL OR region = ?) "
        "AND (? IS NULL OR account_id = ?) "
        "AND is_active = 1"
    )
    with conn.cursor() as cur:
        cur.execute(
            sql,
            (now_iso(), resource_type, *list(resource_ids), region, region, account_id, account_id),
        )
        count = cur.rowcount
        conn.commit()
        if count > 0:
            logger.info(f"Soft deleted {count} {resource_type} resource(s)")
        return count


# =============================================================================
# Alert Queries
# =============================================================================

def run_alert_query(conn, query: str, params: tuple) -> list:
    """Execute an alert rule query and return rows as dicts. Params are
    bound by sqlite3 — never string-formatted."""
    try:
        with conn.cursor() as cur:
            if params:
                cur.execute(query, params)
            else:
                cur.execute(query)
            return [dict(row) for row in cur.fetchall()]
    except Exception:
        conn.rollback()
        raise


def get_open_alert(conn, resource_id: str, resource_type: str, alert_type: str,
                   account_id: str = None, region: str = None) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, alert_type, severity, message
            FROM alerts
            WHERE resource_id = ? AND resource_type = ? AND alert_type = ?
              AND resolved_at IS NULL
              AND (? IS NULL OR account_id = ?)
              AND (? IS NULL OR region = ?)
            LIMIT 1
            """,
            (resource_id, resource_type, alert_type, account_id, account_id, region, region),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def insert_alert(
    conn,
    resource_id: str,
    resource_type: str,
    alert_type: str,
    severity: str,
    message: str,
    account_id: str = "",
    region: str = "",
) -> int:
    """Insert a new alert. Returns the new alert ID. The unique partial
    index idx_alerts_one_open makes concurrent duplicates impossible;
    callers dedup-check first, and an IntegrityError here means a race
    already inserted it — surfaced to the evaluator's per-rule handler."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO alerts (
                resource_id, resource_type, account_id, region, alert_type,
                severity, message, triggered_at, notified, acknowledged, resolution_notified
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)
            RETURNING id
            """,
            (resource_id, resource_type, account_id or "", region or "", alert_type, severity, message, now_iso()),
        )
        alert_id = cur.fetchone()[0]
        conn.commit()
        return alert_id


def get_open_alerts_by_type(conn, alert_type: str) -> list:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, resource_id, resource_type, account_id, region,
                   alert_type, severity, message
            FROM alerts
            WHERE alert_type = ? AND resolved_at IS NULL
            """,
            (alert_type,),
        )
        return [dict(row) for row in cur.fetchall()]


def resolve_alert(conn, alert_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE alerts SET resolved_at = ? WHERE id = ?",
            (now_iso(), alert_id),
        )
        conn.commit()


def get_unnotified_alerts(conn) -> list:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                a.id, a.resource_id, a.resource_type,
                a.alert_type, a.severity, a.message,
                r.resource_name, r.account_id, r.region
            FROM alerts a
            LEFT JOIN resources r
                ON  a.resource_id   = r.resource_id
                AND a.resource_type = r.resource_type
            WHERE a.notified = 0
              AND a.resolved_at IS NULL
            ORDER BY a.triggered_at ASC
            """
        )
        return [dict(row) for row in cur.fetchall()]


def mark_alert_notified(conn, alert_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE alerts SET notified = 1 WHERE id = ?", (alert_id,))
        conn.commit()


def get_unnotified_resolutions(conn) -> list:
    """Resolved alerts whose resolution email has not been sent yet.
    Uses the dedicated resolution_notified flag (no time window — a failed
    send retries next cycle; user acknowledgement no longer interferes)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                a.id, a.resource_id, a.resource_type,
                a.alert_type, a.severity, a.message,
                r.resource_name, r.account_id, r.region
            FROM alerts a
            LEFT JOIN resources r
                ON  a.resource_id   = r.resource_id
                AND a.resource_type = r.resource_type
            WHERE a.resolved_at IS NOT NULL
              AND a.resolution_notified = 0
            ORDER BY a.resolved_at ASC
            """
        )
        return [dict(row) for row in cur.fetchall()]


def mark_resolution_notified(conn, alert_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE alerts SET resolution_notified = 1 WHERE id = ?",
            (alert_id,),
        )
        conn.commit()


def get_alert_by_id(conn, alert_id: int) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def acknowledge_alert(conn, alert_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE alerts SET acknowledged = 1 WHERE id = ? AND acknowledged = 0",
            (alert_id,),
        )
        updated = cur.rowcount
        conn.commit()
        return updated > 0


def resolve_alert_manual(conn, alert_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE alerts SET resolved_at = ? WHERE id = ? AND resolved_at IS NULL",
            (now_iso(), alert_id),
        )
        updated = cur.rowcount
        conn.commit()
        return updated > 0


def list_alerts(
    conn,
    status: str = "active",
    severity: str | None = None,
    alert_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """List alerts for admin usage (manage.py). status: active|resolved|all"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT COUNT(*) AS total
            FROM alerts a
            WHERE (? IS NULL OR a.severity = ?)
              AND (? IS NULL OR a.alert_type = ?)
              AND (CASE ?
                   WHEN 'active'   THEN a.resolved_at IS NULL
                   WHEN 'resolved' THEN a.resolved_at IS NOT NULL
                   ELSE 1 END)
            """,
            (severity, severity, alert_type, alert_type, status),
        )
        total = int(cur.fetchone()["total"])

        cur.execute(
            """
            SELECT a.id, a.resource_id, a.resource_type,
                   a.alert_type, a.severity, a.message,
                   a.triggered_at, a.resolved_at, a.notified, a.acknowledged,
                   r.resource_name, r.region
            FROM alerts a
            LEFT JOIN resources r
              ON  a.resource_id   = r.resource_id
              AND a.resource_type = r.resource_type
            WHERE (? IS NULL OR a.severity = ?)
              AND (? IS NULL OR a.alert_type = ?)
              AND (CASE ?
                   WHEN 'active'   THEN a.resolved_at IS NULL
                   WHEN 'resolved' THEN a.resolved_at IS NOT NULL
                   ELSE 1 END)
            ORDER BY a.triggered_at DESC
            LIMIT ? OFFSET ?
            """,
            (severity, severity, alert_type, alert_type, status, limit, offset),
        )
        rows = [dict(r) for r in cur.fetchall()]

    return {"alerts": rows, "total": total, "limit": limit, "offset": offset}


def list_resources(
    conn,
    resource_type: str | None = None,
    state: str | None = None,
    region: str | None = None,
    limit: int = 50,
    offset: int = 0,
    active_only: bool = True,
    account_id: str | None = None,
) -> dict:
    """List resources for admin usage (manage.py)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT COUNT(*) AS total
            FROM resources r
            WHERE (? = 0 OR r.is_active = 1)
              AND (? IS NULL OR r.resource_type = ?)
              AND (? IS NULL OR r.state = ?)
              AND (? IS NULL OR r.region = ?)
              AND (? IS NULL OR r.account_id = ?)
            """,
            (
                1 if active_only else 0,
                resource_type, resource_type,
                state, state,
                region, region,
                account_id, account_id,
            ),
        )
        total = int(cur.fetchone()["total"])

        cur.execute(
            """
            SELECT r.resource_id, r.resource_type, r.resource_name,
                   r.account_id, r.region, r.state, r.created_at,
                   r.first_seen, r.last_seen, r.last_modified,
                   r.tags, r.estimated_cost_usd, r.run_rate_usd, r.is_active, r.deleted_at
            FROM resources r
            WHERE (? = 0 OR r.is_active = 1)
              AND (? IS NULL OR r.resource_type = ?)
              AND (? IS NULL OR r.state = ?)
              AND (? IS NULL OR r.region = ?)
              AND (? IS NULL OR r.account_id = ?)
            ORDER BY r.first_seen DESC
            LIMIT ? OFFSET ?
            """,
            (
                1 if active_only else 0,
                resource_type, resource_type,
                state, state,
                region, region,
                account_id, account_id,
                limit, offset,
            ),
        )
        rows = [dict(r) for r in cur.fetchall()]

    return {"resources": rows, "total": total, "limit": limit, "offset": offset}
