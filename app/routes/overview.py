import logging
import re

from db.connection import get_connection
from db.connection import iso_or_none as _iso
from flask import Blueprint, jsonify, render_template, request

overview_bp = Blueprint("overview", __name__)

logger = logging.getLogger(__name__)


@overview_bp.route("/")
def index():
    return render_template("overview.html", active_page="overview")


@overview_bp.route("/api/overview")
def get_overview():
    try:
        conn = get_connection()
        with conn.cursor() as cur:

            cur.execute(
                """
                SELECT resource_type, COUNT(*) as count
                FROM resources WHERE is_active = 1
                GROUP BY resource_type ORDER BY count DESC
            """
            )
            resources_by_type = [dict(r) for r in cur.fetchall()]
            total_resources = sum(r["count"] for r in resources_by_type)

            cur.execute(
                """
                SELECT severity, COUNT(*) as count FROM alerts
                WHERE resolved_at IS NULL GROUP BY severity
            """
            )
            alerts_by_severity = {
                row["severity"]: row["count"] for row in cur.fetchall()
            }
            total_alerts = sum(alerts_by_severity.values())

            cur.execute(
                """
                SELECT COALESCE(SUM(run_rate_usd), 0) as total,
                       COALESCE(SUM(estimated_cost_usd), 0) as lifetime
                FROM resources WHERE is_active = 1
            """
            )
            _costs = cur.fetchone()
            total_cost = float(_costs["total"])
            lifetime_cost = float(_costs["lifetime"])

            cur.execute(
                """
                SELECT id, status, started_at, completed_at,
                       resources_found, alerts_triggered, error_log
                FROM poller_runs ORDER BY started_at DESC LIMIT 1
            """
            )
            row = cur.fetchone()
            last_run = None
            if row:
                last_run = dict(row)
                if last_run.get("started_at"):
                    last_run["started_at"] = _iso(last_run["started_at"])
                if last_run.get("completed_at"):
                    last_run["completed_at"] = _iso(last_run["completed_at"])

        return jsonify(
            {
                "total_resources": total_resources,
                "resources_by_type": resources_by_type,
                "total_alerts": total_alerts,
                "alerts_by_severity": alerts_by_severity,
                "total_cost_usd": round(total_cost, 2),
                "total_run_rate_usd": round(total_cost, 2),
                "total_lifetime_usd": round(lifetime_cost, 2),
                "last_run": last_run,
            }
        )
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500


@overview_bp.route("/api/meta/facets")
def get_meta_facets():
    """Distinct facet values present in the DB (drives dynamic dropdowns)."""
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            facets = {}
            for key, sql in [
                ("regions", "SELECT DISTINCT region AS v FROM resources WHERE region IS NOT NULL ORDER BY region"),
                ("accounts", "SELECT DISTINCT account_id AS v FROM resources ORDER BY account_id"),
                ("types", "SELECT DISTINCT resource_type AS v FROM resources ORDER BY resource_type"),
                ("states", "SELECT DISTINCT state AS v FROM resources WHERE state IS NOT NULL ORDER BY state"),
            ]:
                cur.execute(sql)
                facets[key] = [r["v"] for r in cur.fetchall()]
        return jsonify(facets)
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500


@overview_bp.route("/api/stats/by-tag")
def get_stats_by_tag():
    """Active resource count + monthly run-rate grouped by a tag key."""
    key = request.args.get("key", "Owner")
    if not re.fullmatch(r"[A-Za-z0-9_.\- ]+", key or ""):
        return jsonify({"error": "invalid tag key"}), 400
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COALESCE(NULLIF(json_extract(tags, '$.' || ?), ''), '(none)') AS grp,
                       COUNT(*) AS count,
                       COALESCE(SUM(run_rate_usd), 0) AS run_rate_usd
                FROM resources
                WHERE is_active = 1
                GROUP BY grp
                ORDER BY run_rate_usd DESC, count DESC
                LIMIT 100
                """,
                (key,),
            )
            rows = [
                {"tag": r["grp"], "count": r["count"], "run_rate_usd": round(float(r["run_rate_usd"]), 2)}
                for r in cur.fetchall()
            ]
        return jsonify({"key": key, "groups": rows})
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500


@overview_bp.route("/api/costs/actuals")
def get_cost_actuals():
    """Cost Explorer actuals: daily totals + per-service sums (trailing window in DB)."""
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT date, ROUND(SUM(amount_usd), 2) AS amount FROM cost_actuals GROUP BY date ORDER BY date"
            )
            daily = [{"date": r["date"], "amount_usd": float(r["amount"])} for r in cur.fetchall()]
            cur.execute(
                "SELECT service, ROUND(SUM(amount_usd), 2) AS amount FROM cost_actuals GROUP BY service ORDER BY amount DESC LIMIT 25"
            )
            by_service = [{"service": r["service"], "amount_usd": float(r["amount"])} for r in cur.fetchall()]
        return jsonify({
            "daily": daily,
            "by_service": by_service,
            "total": round(sum(d["amount_usd"] for d in daily), 2),
        })
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500


@overview_bp.route("/api/meta/context")
def get_meta_context():
    """Primary account (most common active) + distinct regions, for the sidebar footer."""
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT account_id, COUNT(*) AS n FROM resources
                WHERE is_active = 1 GROUP BY account_id ORDER BY n DESC LIMIT 1
                """
            )
            row = cur.fetchone()
            primary = row["account_id"] if row else ""
            cur.execute("SELECT DISTINCT region AS v FROM resources WHERE region IS NOT NULL ORDER BY region")
            regions = [r["v"] for r in cur.fetchall()]
            cur.execute("SELECT DISTINCT account_id AS v FROM resources ORDER BY account_id")
            accounts = [r["v"] for r in cur.fetchall()]
        return jsonify({"primary_account": primary, "accounts": accounts, "regions": regions})
    except Exception:
        logger.exception("API error")
        return jsonify({"error": "Internal server error"}), 500
