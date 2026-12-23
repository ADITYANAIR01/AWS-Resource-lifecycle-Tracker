import logging

from db.connection import get_connection
from db.connection import iso_or_none as _iso
from flask import Blueprint, jsonify, render_template, request

alerts_bp = Blueprint("alerts", __name__)

logger = logging.getLogger(__name__)
PAGE_SIZE = 100


@alerts_bp.route("/alerts")
def alerts_page():
    return render_template("alerts.html", active_page="alerts")


@alerts_bp.route("/api/alerts")
def list_alerts():
    try:
        conn = get_connection()

        filter_severity = request.args.get("severity")
        filter_type = request.args.get("type")
        filter_status = request.args.get("status", "active")
        try:
            page = max(1, int(request.args.get("page", 1)))
        except (TypeError, ValueError):
            page = 1
        offset = (page - 1) * PAGE_SIZE

        with conn.cursor() as cur:
            # Parameterized query with NULL-check pattern - no dynamic SQL construction
            cur.execute(
                """
                SELECT COUNT(*) as total FROM alerts a
                WHERE (? IS NULL OR a.severity = ?)
                  AND (? IS NULL OR a.alert_type = ?)
                  AND (CASE ?
                       WHEN 'active' THEN a.resolved_at IS NULL
                       WHEN 'resolved' THEN a.resolved_at IS NOT NULL
                       ELSE 1 END)
            """,
                [
                    filter_severity,
                    filter_severity,
                    filter_type,
                    filter_type,
                    filter_status,
                ],
            )
            total = cur.fetchone()["total"]

            cur.execute(
                """
                SELECT a.id, a.resource_id, a.resource_type,
                       a.alert_type, a.severity, a.message,
                       a.triggered_at, a.resolved_at, a.acknowledged,
                       r.resource_name, r.region
                FROM alerts a
                LEFT JOIN resources r
                    ON  a.resource_id   = r.resource_id
                    AND a.resource_type = r.resource_type
                WHERE (? IS NULL OR a.severity = ?)
                  AND (? IS NULL OR a.alert_type = ?)
                  AND (CASE ?
                       WHEN 'active' THEN a.resolved_at IS NULL
                       WHEN 'resolved' THEN a.resolved_at IS NOT NULL
                       ELSE 1 END)
                ORDER BY a.triggered_at DESC
                LIMIT ? OFFSET ?
            """,
                [
                    filter_severity,
                    filter_severity,
                    filter_type,
                    filter_type,
                    filter_status,
                    PAGE_SIZE,
                    offset,
                ],
            )
            rows = []
            for row in cur.fetchall():
                d = dict(row)
                if d.get("triggered_at"):
                    d["triggered_at"] = _iso(d["triggered_at"])
                if d.get("resolved_at"):
                    d["resolved_at"] = _iso(d["resolved_at"])
                if d.get("acknowledged") is not None:
                    d["acknowledged"] = bool(d["acknowledged"])
                rows.append(d)

        return jsonify(
            {
                "alerts": rows,
                "total": total,
                "page": page,
                "page_size": PAGE_SIZE,
                "pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
            }
        )
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500


@alerts_bp.route("/api/alerts/<int:alert_id>/acknowledge", methods=["POST"])
def acknowledge_alert(alert_id):
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE alerts SET acknowledged = 1
                WHERE id = ? AND acknowledged = 0
            """,
                (alert_id,),
            )
            updated = cur.rowcount
            conn.commit()

        if updated == 0:
            return (
                jsonify(
                    {"success": False, "error": "Not found or already acknowledged"}
                ),
                404,
            )
        return jsonify({"success": True, "alert_id": alert_id})
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500
