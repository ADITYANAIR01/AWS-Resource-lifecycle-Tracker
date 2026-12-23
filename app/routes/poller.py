import logging
from datetime import UTC, datetime

from db.connection import get_connection
from db.connection import iso_or_none as _iso
from flask import Blueprint, jsonify, render_template

poller_bp = Blueprint("poller", __name__)

logger = logging.getLogger(__name__)


@poller_bp.route("/poller")
def poller_page():
    return render_template("poller.html", active_page="poller")


@poller_bp.route("/api/poller")
def get_poller_status():
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, status, started_at, completed_at,
                       resources_found, resources_new, resources_updated,
                       resources_deleted, alerts_triggered, alerts_resolved,
                       error_log,
                       (julianday(completed_at) - julianday(started_at)) * 86400
                           AS duration_seconds
                FROM poller_runs
                ORDER BY started_at DESC LIMIT 20
            """
            )
            runs = []
            for row in cur.fetchall():
                r = dict(row)
                if r.get("started_at"):
                    r["started_at"] = _iso(r["started_at"])
                if r.get("completed_at"):
                    r["completed_at"] = _iso(r["completed_at"])
                if r.get("duration_seconds"):
                    r["duration_seconds"] = round(float(r["duration_seconds"]), 1)
                runs.append(r)

        return jsonify({"runs": runs, "total": len(runs)})
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500


@poller_bp.route("/api/poller/<int:run_id>/resource-map")
def get_poller_run_resource_map(run_id):
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, status, started_at, completed_at,
                       resources_found, resources_new, resources_updated,
                       resources_deleted, alerts_triggered
                FROM poller_runs
                WHERE id = ?
            """,
                (run_id,),
            )
            run_row = cur.fetchone()
            if not run_row:
                return jsonify({"error": "Run not found"}), 404

            run = dict(run_row)
            run_start = run["started_at"]
            run_end = run.get("completed_at") or datetime.now(UTC).isoformat(timespec="seconds")

            cur.execute(
                """
                SELECT id, started_at, completed_at
                FROM poller_runs
                WHERE started_at < ?
                ORDER BY started_at DESC
                LIMIT 1
            """,
                (run_start,),
            )
            previous_run = cur.fetchone()

            cur.execute(
                """
                SELECT resource_id, resource_type, resource_name, region, state,
                       account_id, first_seen, last_seen, last_modified, deleted_at
                FROM resources
                WHERE first_seen >= ?
                  AND first_seen <= ?
                ORDER BY resource_type, COALESCE(resource_name, resource_id)
                LIMIT 300
            """,
                (run_start, run_end),
            )
            created = [_serialize_resource_row(dict(r)) for r in cur.fetchall()]
            cur.execute("SELECT COUNT(*) AS total FROM resources WHERE first_seen >= ? AND first_seen <= ?", (run_start, run_end))
            created_total = int(cur.fetchone()["total"])

            cur.execute(
                """
                SELECT resource_id, resource_type, resource_name, region, state,
                       account_id, first_seen, last_seen, last_modified, deleted_at
                FROM resources
                WHERE deleted_at IS NOT NULL
                  AND deleted_at >= ?
                  AND deleted_at <= ?
                ORDER BY resource_type, COALESCE(resource_name, resource_id)
                LIMIT 300
            """,
                (run_start, run_end),
            )
            deleted = [_serialize_resource_row(dict(r)) for r in cur.fetchall()]
            cur.execute("SELECT COUNT(*) AS total FROM resources WHERE deleted_at IS NOT NULL AND deleted_at >= ? AND deleted_at <= ?", (run_start, run_end))
            deleted_total = int(cur.fetchone()["total"])

            cur.execute(
                """
                SELECT resource_id, resource_type, resource_name, region, state,
                       account_id, first_seen, last_seen, last_modified, deleted_at
                FROM resources
                WHERE is_active = 1
                  AND first_seen < ?
                  AND last_seen >= ?
                  AND last_seen <= ?
                ORDER BY resource_type, COALESCE(resource_name, resource_id)
                LIMIT 600
            """,
                (run_start, run_start, run_end),
            )
            existing = [_serialize_resource_row(dict(r)) for r in cur.fetchall()]
            cur.execute("SELECT COUNT(*) AS total FROM resources WHERE is_active = 1 AND first_seen < ? AND last_seen >= ? AND last_seen <= ?", (run_start, run_start, run_end))
            existing_total = int(cur.fetchone()["total"])

            cur.execute(
                """
                SELECT resource_id, resource_type, resource_name, region, state,
                       account_id, first_seen, last_seen, last_modified, deleted_at
                FROM resources
                WHERE is_active = 1
                  AND first_seen < ?
                  AND last_seen >= ?
                  AND last_seen <= ?
                  AND last_modified IS NOT NULL
                  AND last_modified >= ?
                  AND last_modified <= ?
                ORDER BY resource_type, COALESCE(resource_name, resource_id)
                LIMIT 300
            """,
                (run_start, run_start, run_end, run_start, run_end),
            )
            updated = [_serialize_resource_row(dict(r)) for r in cur.fetchall()]
            cur.execute("SELECT COUNT(*) AS total FROM resources WHERE is_active = 1 AND first_seen < ? AND last_seen >= ? AND last_seen <= ? AND last_modified IS NOT NULL AND last_modified >= ? AND last_modified <= ?", (run_start, run_start, run_end, run_start, run_end))
            updated_total = int(cur.fetchone()["total"])

        response = {
            "run": _serialize_run_row(run),
            "previous_run": _serialize_run_row(dict(previous_run)) if previous_run else None,
            "categories": {
                "created": {"total": created_total, "truncated": len(created) < created_total, "by_type": _group_by_type(created), "items": created},
                "updated": {"total": updated_total, "truncated": len(updated) < updated_total, "by_type": _group_by_type(updated), "items": updated},
                "deleted": {"total": deleted_total, "truncated": len(deleted) < deleted_total, "by_type": _group_by_type(deleted), "items": deleted},
                "existing": {"total": existing_total, "truncated": len(existing) < existing_total, "by_type": _group_by_type(existing), "items": existing},
            },
        }
        return jsonify(response)
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500


def _serialize_run_row(row: dict) -> dict:
    serialized = dict(row)
    for f in ["started_at", "completed_at"]:
        if serialized.get(f):
            serialized[f] = _iso(serialized[f])
    return serialized


def _serialize_resource_row(row: dict) -> dict:
    serialized = dict(row)
    for f in ["first_seen", "last_seen", "last_modified", "deleted_at"]:
        if serialized.get(f):
            serialized[f] = _iso(serialized[f])
    return serialized


def _group_by_type(items: list) -> list:
    grouped = {}
    for item in items:
        resource_type = item.get("resource_type") or "unknown"
        grouped[resource_type] = grouped.get(resource_type, 0) + 1
    return [
        {"resource_type": resource_type, "count": count}
        for resource_type, count in sorted(
            grouped.items(), key=lambda entry: (-entry[1], entry[0])
        )
    ]
