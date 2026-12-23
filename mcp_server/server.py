"""Tracker lifecycle MCP server (stdio, read-only SQLite).

Complements the official AWS MCP servers (awslabs.core-mcp-server,
awslabs.cost-explorer-mcp-server), which answer questions against *live*
AWS APIs with your configured AWS credentials. This server answers
questions about *history*: age-in-state, snapshot trends, fired alerts,
estimated run-rate, and Cost Explorer actuals ingested by the poller.
It needs no AWS credentials — it opens DATABASE_PATH read-only.

Run:  DATABASE_PATH=/path/to/lifecycle.db python3 mcp_server/server.py
"""

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("aws-resource-lifecycle-tracker")


def _connect() -> sqlite3.Connection:
    path = os.environ.get("DATABASE_PATH") or os.environ.get("DB_PATH") or "lifecycle.db"
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _clamp(limit: int) -> int:
    try:
        return max(1, min(int(limit), 200))
    except Exception:
        return 20


def _row_dict(row) -> dict:
    d = dict(row)
    if isinstance(d.get("tags"), str):
        try:
            d["tags"] = json.loads(d["tags"])
        except Exception:
            pass
    for f in ("is_active", "is_public", "encrypted", "notified", "acknowledged", "resolution_notified"):
        if d.get(f) is not None:
            d[f] = bool(d[f])
    return d


@mcp.tool()
def list_resources(resource_type: str = "", region: str = "", state: str = "", limit: int = 20) -> list:
    """List active tracked resources, optionally filtered by type/region/state."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT resource_id, resource_type, resource_name, account_id, region, state,
                   created_at, first_seen, last_seen, last_modified, last_activity_at,
                   tags, run_rate_usd FROM resources
            WHERE is_active = 1
              AND (? = '' OR resource_type = ?)
              AND (? = '' OR region = ?)
              AND (? = '' OR LOWER(state) = LOWER(?))
            ORDER BY first_seen DESC LIMIT ?
            """,
            (resource_type, resource_type, region, region, state, state, _clamp(limit)),
        )
        return [_row_dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


@mcp.tool()
def get_resource(resource_type: str, resource_id: str) -> dict:
    """One resource with its alerts and snapshot count/latest poll."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM resources WHERE resource_type = ? AND resource_id = ? ORDER BY is_active DESC LIMIT 1",
            (resource_type, resource_id),
        )
        row = cur.fetchone()
        if not row:
            return {"error": "resource not found"}
        out = _row_dict(row)
        cur.execute(
            """
            SELECT alert_type, severity, message, triggered_at, resolved_at, acknowledged
            FROM alerts WHERE resource_type = ? AND resource_id = ?
            ORDER BY triggered_at DESC LIMIT 50
            """,
            (resource_type, resource_id),
        )
        out["alerts"] = [_row_dict(r) for r in cur.fetchall()]
        cur.execute(
            """
            SELECT COUNT(*) AS n, MAX(polled_at) AS last_polled FROM resource_snapshots
            WHERE resource_type = ? AND resource_id = ?
            """,
            (resource_type, resource_id),
        )
        agg = cur.fetchone()
        out["snapshot_count"] = agg["n"]
        out["last_polled_at"] = agg["last_polled"]
        return out
    finally:
        conn.close()


@mcp.tool()
def list_alerts(status: str = "active", severity: str = "", limit: int = 20) -> list:
    """List alerts. status: active|resolved|all. severity: '', info, warning, critical."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT a.alert_type, a.severity, a.message, a.triggered_at, a.resolved_at,
                   a.acknowledged, a.resource_id, a.resource_type, a.region,
                   r.resource_name
            FROM alerts a
            LEFT JOIN resources r ON r.resource_id = a.resource_id AND r.resource_type = a.resource_type
            WHERE (? = '' OR a.severity = ?)
              AND (CASE ?
                   WHEN 'active' THEN a.resolved_at IS NULL
                   WHEN 'resolved' THEN a.resolved_at IS NOT NULL
                   ELSE 1 END)
            ORDER BY a.triggered_at DESC LIMIT ?
            """,
            (severity, severity, status, _clamp(limit)),
        )
        return [_row_dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def _clamp_days(days) -> int:
    try:
        return max(1, min(int(days), 3650))
    except Exception:
        return 30


def _cutoff(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


@mcp.tool()
def forgotten_resources(running_days: int = 30, limit: int = 20) -> list:
    """Likely-forgotten resources: EC2 running longer than running_days,
    EC2 stopped >7 days (state age), obsolete EBS volumes unattached >7 days."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT resource_id, resource_type, resource_name, region, state,
                   created_at, last_modified, run_rate_usd,
                   CASE
                     WHEN resource_type = 'ec2' AND state = 'running' THEN 'long-running EC2'
                     WHEN resource_type = 'ec2' AND state = 'stopped' THEN 'stopped EC2 (EBS still billed)'
                     WHEN resource_type = 'ebs_volume' THEN 'unattached EBS volume'
                     ELSE 'forgotten candidate'
                   END AS reason
            FROM resources
            WHERE is_active = 1 AND (
                (resource_type = 'ec2' AND state = 'running' AND created_at < ?)
                OR (resource_type = 'ec2' AND state = 'stopped' AND last_modified < ?)
                OR (resource_type = 'ebs_volume' AND state = 'available' AND last_modified < ?)
            )
            ORDER BY run_rate_usd DESC LIMIT ?
            """,
            (_cutoff(_clamp_days(running_days)), _cutoff(7), _cutoff(7), _clamp(limit)),
        )
        return [_row_dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


@mcp.tool()
def cost_summary() -> dict:
    """Estimated monthly run-rate total + by type, plus Cost Explorer actuals total when ingested."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT COALESCE(SUM(run_rate_usd), 0) AS run_rate FROM resources WHERE is_active = 1"
        )
        run_rate = float(cur.fetchone()["run_rate"])
        cur.execute(
            """
            SELECT resource_type, COUNT(*) AS count, ROUND(SUM(run_rate_usd), 2) AS run_rate_usd
            FROM resources WHERE is_active = 1 GROUP BY resource_type ORDER BY run_rate_usd DESC
            """
        )
        by_type = [_row_dict(r) for r in cur.fetchall()]
        actuals_total = None
        try:
            cur.execute("SELECT ROUND(SUM(amount_usd), 2) AS total FROM cost_actuals")
            val = cur.fetchone()["total"]
            actuals_total = float(val) if val is not None else None
        except sqlite3.Error:
            actuals_total = None
        return {
            "estimated_monthly_run_rate_usd": round(run_rate, 2),
            "by_type": by_type,
            "cost_explorer_actuals_total_usd": actuals_total,
            "note": "Run-rate is an on-demand estimate; actuals come from Cost Explorer ingestion by the poller.",
        }
    finally:
        conn.close()


@mcp.tool()
def poller_status(limit: int = 5) -> list:
    """Most recent poller runs (status, counts, duration)."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, status, started_at, completed_at, resources_found, resources_new,
                   resources_updated, resources_deleted, alerts_triggered, alerts_resolved,
                   CAST((julianday(completed_at) - julianday(started_at)) * 86400 AS REAL) AS duration_seconds,
                   error_log
            FROM poller_runs ORDER BY started_at DESC LIMIT ?
            """,
            (_clamp(limit),),
        )
        return [_row_dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


if __name__ == "__main__":
    mcp.run()
