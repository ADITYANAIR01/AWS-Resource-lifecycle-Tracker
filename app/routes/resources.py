import json
import logging

from db.connection import get_connection
from db.connection import iso_or_none as _iso
from flask import Blueprint, jsonify, render_template, request

resources_bp = Blueprint("resources", __name__)

logger = logging.getLogger(__name__)


@resources_bp.route("/resources")
def resources_page():
    return render_template("resources.html", active_page="resources")


@resources_bp.route("/resources/<resource_type>/<path:resource_id>")
def resource_detail_page(resource_type, resource_id):
    return render_template("resource_detail.html", active_page="resources")


@resources_bp.route("/api/resources")
def list_resources():
    try:
        conn = get_connection()
        try:
            page_size = int(request.args.get("page_size", 100))
        except (TypeError, ValueError):
            page_size = 100
        try:
            page = int(request.args.get("page", 1))
        except (TypeError, ValueError):
            page = 1
        page = max(1, min(page, 100000))
        page_size = max(1, min(page_size, 500))
        offset = (page - 1) * page_size

        filter_type = request.args.get("type")
        filter_state = request.args.get("state")
        filter_region = request.args.get("region")
        filter_account = request.args.get("account") or request.args.get("account_id")
        search_raw = (request.args.get("search") or "").strip().lower()
        _esc = search_raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        search_like = f"%{_esc}%" if search_raw else None

        with conn.cursor() as cur:
            # Parameterized query with NULL-check pattern - no dynamic SQL construction
            cur.execute(
                """
                SELECT COUNT(*) as total FROM resources
                WHERE is_active = 1
                  AND (? IS NULL OR resource_type = ?)
                                    AND (? IS NULL OR LOWER(state) = LOWER(?))
                  AND (? IS NULL OR region = ?)
                  AND (? IS NULL OR account_id = ?)
                  AND (? IS NULL OR LOWER(COALESCE(resource_name, '')) LIKE ? ESCAPE '\'
                       OR LOWER(resource_id) LIKE ? ESCAPE '\' OR LOWER(resource_type) LIKE ? ESCAPE '\'
                       OR LOWER(COALESCE(tags, '')) LIKE ? ESCAPE '\')
            """,
                [
                    filter_type,
                    filter_type,
                    filter_state,
                    filter_state,
                    filter_region,
                    filter_region,
                    filter_account,
                    filter_account,
                    search_like,
                    search_like,
                    search_like,
                    search_like,
                    search_like,
                ],
            )
            total = cur.fetchone()["total"]

            cur.execute(
                """
                SELECT resource_id, resource_type, resource_name,
                       account_id, region, state, created_at, first_seen,
                       last_seen, last_modified, last_activity_at, tags, estimated_cost_usd,
                       run_rate_usd, is_active, deleted_at
                FROM resources
                WHERE is_active = 1
                  AND (? IS NULL OR resource_type = ?)
                                    AND (? IS NULL OR LOWER(state) = LOWER(?))
                  AND (? IS NULL OR region = ?)
                  AND (? IS NULL OR account_id = ?)
                  AND (? IS NULL OR LOWER(COALESCE(resource_name, '')) LIKE ? ESCAPE '\'
                       OR LOWER(resource_id) LIKE ? ESCAPE '\' OR LOWER(resource_type) LIKE ? ESCAPE '\'
                       OR LOWER(COALESCE(tags, '')) LIKE ? ESCAPE '\')
                ORDER BY first_seen DESC
                LIMIT ? OFFSET ?
            """,
                [
                    filter_type,
                    filter_type,
                    filter_state,
                    filter_state,
                    filter_region,
                    filter_region,
                    filter_account,
                    filter_account,
                    search_like,
                    search_like,
                    search_like,
                    search_like,
                    search_like,
                    page_size,
                    offset,
                ],
            )
            rows = [_serialize(dict(r)) for r in cur.fetchall()]

        return jsonify(
            {
                "resources": rows,
                "total": total,
                "page": page,
                "page_size": page_size,
                "pages": max(1, (total + page_size - 1) // page_size),
            }
        )
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500


@resources_bp.route("/api/resources/<resource_type>/<path:resource_id>")
def get_resource(resource_type, resource_id):
    try:
        conn = get_connection()
        with conn.cursor() as cur:

            cur.execute(
                """
                SELECT * FROM resources
                WHERE resource_id = ? AND resource_type = ?
            """,
                (resource_id, resource_type),
            )
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Resource not found"}), 404
            resource = _serialize(dict(row))

            cur.execute(
                """
                SELECT id, polled_at, state, tags, estimated_cost_usd, run_rate_usd
                FROM resource_snapshots
                WHERE resource_id = ? AND resource_type = ?
                ORDER BY polled_at ASC
                LIMIT 500
            """,
                (resource_id, resource_type),
            )
            snapshots = []
            for s in cur.fetchall():
                d = dict(s)
                if d.get("polled_at"):
                    d["polled_at"] = _iso(d["polled_at"])
                if d.get("estimated_cost_usd"):
                    d["estimated_cost_usd"] = float(d["estimated_cost_usd"])
                if d.get("run_rate_usd"):
                    d["run_rate_usd"] = float(d["run_rate_usd"])
                if isinstance(d.get("tags"), str):
                    try:
                        d["tags"] = json.loads(d["tags"])
                    except Exception:
                        pass
                snapshots.append(d)

            cur.execute(
                """
                SELECT id, alert_type, severity, message,
                        triggered_at, resolved_at, acknowledged
                FROM alerts
                WHERE resource_id = ? AND resource_type = ?
                ORDER BY triggered_at DESC
                LIMIT 200
            """,
                (resource_id, resource_type),
            )
            alerts = []
            for a in cur.fetchall():
                d = dict(a)
                if d.get("triggered_at"):
                    d["triggered_at"] = _iso(d["triggered_at"])
                if d.get("resolved_at"):
                    d["resolved_at"] = _iso(d["resolved_at"])
                if d.get("acknowledged") is not None:
                    d["acknowledged"] = bool(d["acknowledged"])
                alerts.append(d)

        return jsonify(
            {
                "resource": resource,
                "snapshots": snapshots,
                "alerts": alerts,
            }
        )
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500


def _serialize(r):
    for f in ["created_at", "first_seen", "last_seen", "last_modified", "last_activity_at", "deleted_at"]:
        if r.get(f):
            r[f] = _iso(r[f])
    if isinstance(r.get("tags"), str):
        try:
            r["tags"] = json.loads(r["tags"])
        except Exception:
            pass
    for f in ["estimated_cost_usd", "run_rate_usd"]:
        if r.get(f) is not None:
            r[f] = float(r[f])
    if r.get("is_active") is not None:
        r["is_active"] = bool(r["is_active"])
    return r
