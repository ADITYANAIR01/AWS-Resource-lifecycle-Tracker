"""
Feature blueprint: remediation actions, dependency graphs, Prometheus metrics.

Auth is enforced globally in app.main before_request, so these endpoints
inherit it (request.authorization is populated by HTTP Basic Auth).
"""

import json
import logging
import os
import threading
from collections import deque
from datetime import UTC, datetime

from db.connection import get_connection, now_iso
from flask import Blueprint, current_app, jsonify, request
from werkzeug.security import check_password_hash
lazy import boto3

features_bp = Blueprint("features", __name__)

logger = logging.getLogger(__name__)

# remediation action -> expected resource type
ALLOWED_ACTIONS = {
    "stop_ec2": "ec2",
    "delete_ebs_volume": "ebs_volume",
    "release_eip": "elastic_ip",
}

REQUIRED_STATE = {
    "stop_ec2": "running",
    "delete_ebs_volume": "available",
    "release_eip": "unassociated",
}

GRAPH_NODE_CAP = 200

# --- remediation hardening (audit H2/H3/H4, M1/M2/M5) ---
# Per-resource in-process execution locks (gunicorn workers each have their
# own; the live-state recheck below is the cross-worker guard).
_RESOURCE_LOCKS = {}
_RESOURCE_LOCKS_GUARD = threading.Lock()
# Per-IP remediation attempt sliding window (10/min).
_ATTEMPTS = {}
_ATTEMPT_WINDOW_SECONDS = 60
_ATTEMPT_MAX = 10


def _resource_lock(key):
    with _RESOURCE_LOCKS_GUARD:
        return _RESOURCE_LOCKS.setdefault(key, threading.Lock())


def _rate_limited(ip: str) -> bool:
    now = datetime.now(UTC).timestamp()
    # Bound memory: _ATTEMPTS gains one entry per distinct source IP ever
    # seen; periodically drop entries whose window has fully expired.
    if len(_ATTEMPTS) > 1024:
        for stale_ip in list(_ATTEMPTS):
            stale_dq = _ATTEMPTS[stale_ip]
            while stale_dq and now - stale_dq[0] > _ATTEMPT_WINDOW_SECONDS:
                stale_dq.popleft()
            if not stale_dq and stale_ip != ip:
                del _ATTEMPTS[stale_ip]
    dq = _ATTEMPTS.setdefault(ip, deque())
    while dq and now - dq[0] > _ATTEMPT_WINDOW_SECONDS:
        dq.popleft()
    if len(dq) >= _ATTEMPT_MAX:
        return True
    dq.append(now)
    return False


def _audit_update(cur, conn, audit_id, status, detail):
    cur.execute(
        "UPDATE remediation_actions SET status = ?, detail = ? WHERE id = ?",
        (status, detail, audit_id),
    )
    conn.commit()


def _json_error(message, status):
    return jsonify({"success": False, "error": message}), status


def _audit(cur, conn, actor, account_id, region, resource_type, resource_id,
           action, status, detail):
    cur.execute(
        """
        INSERT INTO remediation_actions
            (created_at, actor, account_id, region, resource_type, resource_id,
             action, status, detail)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (now_iso(), actor, account_id, region, resource_type, resource_id,
         action, status, detail),
    )
    conn.commit()
    return cur.lastrowid


@features_bp.route(
    "/api/remediate/<resource_type>/<path:resource_id>", methods=["POST"]
)
def remediate(resource_type, resource_id):
    # Guard 1: valid JSON body
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        return _json_error("invalid JSON body", 400)

    action = body.get("action")
    confirm = body.get("confirm")

    # Guard 2: action must be in the allowlist
    if action not in ALLOWED_ACTIONS:
        return _json_error("invalid or missing action", 400)

    # Guard 3: confirm must equal resource_id exactly (typo guard only —
    # NOT an authorisation control: ids are not secrets, see audit H3)
    if confirm != resource_id:
        return _json_error("confirm must equal resource_id", 400)

    # Guard 3b: step-up re-authentication — destructive actions require the
    # dashboard password again in the body (audit H2).
    pw_hash = current_app.config.get("DASHBOARD_PASSWORD_HASH")
    password = body.get("password") or ""
    if not pw_hash or not check_password_hash(pw_hash, password):
        return _json_error("password confirmation required or incorrect", 403)

    # Guard 3c: fail-closed actor (never silently attribute to "admin")
    actor = request.authorization.username if request.authorization else None
    if not actor:
        return _json_error("unauthenticated", 403)

    # Guard 3d: per-IP rate limit on execution attempts
    if _rate_limited(request.remote_addr or "unknown"):
        return _json_error("too many remediation attempts", 429)

    lock = _resource_lock((resource_type, resource_id))
    with lock:
        conn = get_connection()
        with conn.cursor() as cur:
            # Guard 4: resource must exist with matching type
            cur.execute(
                """
                SELECT resource_id, resource_type, resource_name, account_id,
                       region, state
                FROM resources
                WHERE resource_id = ? AND resource_type = ?
                """,
                (resource_id, resource_type),
            )
            row = cur.fetchone()
            if row is None:
                return _json_error("Resource not found", 404)
            resource = dict(row)

            # Guard 5: action must match the resource type
            expected_type = ALLOWED_ACTIONS[action]
            if resource["resource_type"] != expected_type:
                return _json_error(
                    f"action {action} requires resource type {expected_type}", 400
                )

            # Guard 6: DB state precondition (advisory — live rechecked below)
            required_state = REQUIRED_STATE[action]
            if resource.get("state") != required_state:
                return _json_error(
                    f"resource state is {resource.get('state')!r}, "
                    f"expected {required_state!r}",
                    400,
                )

            account_id = resource["account_id"]
            region = resource["region"]

            # Guard 7: cross-account remediation requires the ambient account
            # to match (single-role deployment acts only on its own account)
            ambient_account = os.environ.get("AWS_ACCOUNT_ID", "")
            if ambient_account and account_id != ambient_account:
                return _json_error(
                    "resource belongs to a different AWS account than this deployment", 400
                )

            # Audit FIRST (attempted), then execute, then finalize — an
            # action is never performed without a record (audit M2/H4).
            audit_id = _audit(
                cur, conn, actor, account_id, region,
                resource["resource_type"], resource_id, action, "attempted", "",
            )

            status = "success"
            detail = ""
            error_code = ""
            try:
                ec2 = boto3.Session(region_name=region).client("ec2")
                _live_state_guard(ec2, action, resource_id)
                if action == "stop_ec2":
                    ec2.stop_instances(InstanceIds=[resource_id])
                elif action == "delete_ebs_volume":
                    ec2.delete_volume(VolumeId=resource_id)
                else:  # release_eip
                    if resource_id.startswith("eipalloc-"):
                        ec2.release_address(AllocationId=resource_id)
                    else:
                        ec2.release_address(PublicIp=resource_id)
            except _LiveStateMismatch as exc:
                _audit_update(cur, conn, audit_id, "failed", f"live-state mismatch: {exc}")
                return _json_error(str(exc), 409)
            except Exception as exc:  # AWS errors -> audit + generic 502
                logger.exception("remediation AWS call failed")
                status = "failed"
                error_code = _aws_error_code(exc)
                detail = error_code

            _audit_update(cur, conn, audit_id, status, detail)

            if status != "failed":
                # Reflect the action locally so DB state does not go stale.
                if action == "stop_ec2":
                    cur.execute(
                        "UPDATE resources SET state = 'stopped', last_modified = ? WHERE resource_id = ? AND resource_type = ?",
                        (now_iso(), resource_id, resource_type),
                    )
                else:
                    cur.execute(
                        "UPDATE resources SET is_active = 0, deleted_at = ? WHERE resource_id = ? AND resource_type = ?",
                        (now_iso(), resource_id, resource_type),
                    )
                conn.commit()

    if status == "failed":
        return jsonify({"success": False, "error": "AWS action failed", "code": error_code, "audit_id": audit_id}), 502
    return jsonify({"success": True, "action": action, "audit_id": audit_id}), 200


class _LiveStateMismatch(Exception):
    pass


def _aws_error_code(exc) -> str:
    try:
        return str(exc.response.get("Error", {}).get("Code", "") or type(exc).__name__)
    except Exception:
        return type(exc).__name__


def _live_state_guard(ec2, action, resource_id):
    """Re-read LIVE AWS state immediately before mutating (audit H4):
    the DB state can be up to a poll interval stale."""
    if action == "stop_ec2":
        resp = ec2.describe_instances(InstanceIds=[resource_id])
        states = [
            i.get("State", {}).get("Name")
            for r in resp.get("Reservations", []) for i in r.get("Instances", [])
        ]
        if not states or states[0] != "running":
            raise _LiveStateMismatch(f"live EC2 state is {states[0] if states else 'missing'!r}, expected 'running'")
    elif action == "delete_ebs_volume":
        resp = ec2.describe_volumes(VolumeIds=[resource_id])
        vols = [v for page in [resp] for v in page.get("Volumes", [])]
        if not vols or vols[0].get("State") != "available":
            raise _LiveStateMismatch(f"live volume state is {vols[0].get('State') if vols else 'missing'!r}, expected 'available'")
    else:  # release_eip
        if resource_id.startswith("eipalloc-"):
            resp = ec2.describe_addresses(AllocationIds=[resource_id])
        else:
            resp = ec2.describe_addresses(PublicIps=[resource_id])
        addrs = resp.get("Addresses", [])
        if not addrs:
            raise _LiveStateMismatch("live address not found")
        if addrs[0].get("AssociationId"):
            raise _LiveStateMismatch("live address is associated (in use)")


# ---------------------------------------------------------------------------
# Dependency graphs
# ---------------------------------------------------------------------------

def _latest_raw(cur, resource_type, resource_id):
    """raw_api_response from the newest snapshot for a resource."""
    cur.execute(
        """
        SELECT raw_api_response FROM resource_snapshots
        WHERE resource_id = ? AND resource_type = ?
        ORDER BY polled_at DESC, id DESC LIMIT 1
        """,
        (resource_id, resource_type),
    )
    row = cur.fetchone()
    return row["raw_api_response"] if row else None


def _ec2_links(resource_id, raw):
    """Extract dependency links from an EC2 describe_instances-style payload.

    Returns (nodes: {id: type}, edges: [(source, target, kind)]).
    """
    nodes = {}
    edges = []

    def add(rtype, value, kind):
        if not value:
            return
        nodes[value] = rtype
        edges.append((resource_id, value, kind))

    try:
        data = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        return nodes, edges

    instance = None
    # Collector snapshots store the bare instance dict; tolerate both shapes.
    if data.get("InstanceId") == resource_id:
        instance = data
    else:
        for reservation in data.get("Reservations") or []:
            for candidate in reservation.get("Instances") or []:
                if candidate.get("InstanceId") == resource_id:
                    instance = candidate
                    break
            if instance is not None:
                break
    if instance is None:
        return nodes, edges

    for ni in instance.get("NetworkInterfaces") or []:
        for grp in ni.get("Groups") or []:
            add("security_group", grp.get("GroupId"), "contains")
    add("subnet", instance.get("SubnetId"), "in_subnet")
    add("vpc", instance.get("VpcId"), "in_vpc")
    for bdm in instance.get("BlockDeviceMappings") or []:
        ebs = bdm.get("Ebs") or {}
        add("ebs_volume", ebs.get("VolumeId"), "has_volume")
    return nodes, edges


def _node_for(cur, cache, resource_id, rtype):
    """Resolve label/state for a node from the resources table (fallback: id)."""
    key = (resource_id, rtype)
    if key in cache:
        return cache[key]
    cur.execute(
        """
        SELECT resource_name, state FROM resources
        WHERE resource_id = ? AND resource_type = ?
        """,
        (resource_id, rtype),
    )
    row = cur.fetchone()
    if row:
        node = {
            "id": resource_id,
            "label": row["resource_name"] or resource_id,
            "type": rtype,
            "state": row["state"],
        }
    else:
        node = {"id": resource_id, "label": resource_id, "type": rtype, "state": None}
    cache[key] = node
    return node


@features_bp.route("/api/graph/resource/<resource_type>/<path:resource_id>")
def graph_resource(resource_type, resource_id):
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT resource_id, resource_type, resource_name, state
                FROM resources
                WHERE resource_id = ? AND resource_type = ?
                """,
                (resource_id, resource_type),
            )
            root = cur.fetchone()
            if root is None:
                return jsonify({"error": "Resource not found"}), 404

            cache = {}
            nodes = [_node_for(cur, cache, resource_id, resource_type)]
            edges = []

            # Generic extraction: only EC2 instances have linkable raw API shapes;
            # everything else is returned as a lone node with empty edges.
            if resource_type == "ec2":
                raw = _latest_raw(cur, resource_type, resource_id)
                link_nodes, link_edges = _ec2_links(resource_id, raw)
                for lid, ltype in link_nodes.items():
                    nodes.append(_node_for(cur, cache, lid, ltype))
                edges.extend(link_edges)

            # Deduplicate edges deterministically
            edges = sorted({(s, t, k) for (s, t, k) in edges})

        return jsonify({
            "data_complete": bool(raw) if resource_type == "ec2" else True,
            "nodes": nodes,
            "edges": [
                {"source": s, "target": t, "kind": k} for (s, t, k) in edges
            ],
        })


    except Exception:
        logger.exception("features route failed")
        return jsonify({"error": "Internal server error"}), 500
@features_bp.route("/api/graph")
def graph_overview():
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT resource_id, resource_name, state
                FROM resources
                WHERE is_active = 1 AND resource_type = 'ec2'
                ORDER BY resource_id
                """
            )
            roots = cur.fetchall()

            cache = {}
            nodes = []
            edges = []
            for root in roots:
                rid = root["resource_id"]
                root_node = {
                    "id": rid,
                    "label": root["resource_name"] or rid,
                    "type": "ec2",
                    "state": root["state"],
                }
                cache[(rid, "ec2")] = root_node
                nodes.append(root_node)

                raw = _latest_raw(cur, "ec2", rid)
                link_nodes, link_edges = _ec2_links(rid, raw)
                for lid, ltype in link_nodes.items():
                    if (lid, ltype) not in cache:
                        cache[(lid, ltype)] = _node_for(cur, cache, lid, ltype)
                        nodes.append(cache[(lid, ltype)])
                edges.extend(link_edges)

            # Deterministic cap: ORDER BY resource_id (node id), keep first 200
            seen_node_ids = {n["id"] for n in nodes}
            keep = sorted(seen_node_ids)[:GRAPH_NODE_CAP]
            keep_set = set(keep)
            nodes = [n for n in nodes if n["id"] in keep_set]
            nodes.sort(key=lambda n: n["id"])
            edges = sorted({
                (s, t, k) for (s, t, k) in edges if s in keep_set and t in keep_set
            })

        return jsonify({
            "truncated": len(seen_node_ids) > GRAPH_NODE_CAP,
            "nodes": [
                {"id": n["id"], "label": n["label"], "type": n["type"],
                 "state": n["state"]} for n in nodes
            ],
            "edges": [
                {"source": s, "target": t, "kind": k} for (s, t, k) in edges
            ],
        })


    except Exception:
        logger.exception("features route failed")
        return jsonify({"error": "Internal server error"}), 500
# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------

def _prom_label(value):
    if value is None:
        value = ""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
    )


def _iso_epoch(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


@features_bp.route("/metrics")
def metrics():
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT resource_type, COUNT(*) AS n
                FROM resources WHERE is_active = 1 GROUP BY resource_type
                """
            )
            resources_active = [
                (r["resource_type"], int(r["n"])) for r in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT severity, COUNT(*) AS n
                FROM alerts WHERE resolved_at IS NULL GROUP BY severity
                """
            )
            alerts_open = [
                (r["severity"], int(r["n"])) for r in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT COALESCE(SUM(run_rate_usd), 0) AS total
                FROM resources WHERE is_active = 1
                """
            )
            run_rate_total = float(cur.fetchone()["total"] or 0)

            cur.execute(
                """
                SELECT completed_at FROM poller_runs
                WHERE status IN ('success', 'partial_failure')
                  AND completed_at IS NOT NULL
                ORDER BY completed_at DESC LIMIT 1
                """
            )
            row = cur.fetchone()
            last_success_epoch = 0
            if row and row["completed_at"]:
                last_success_epoch = _iso_epoch(row["completed_at"])

        lines = [
            "# HELP tracker_resources_active Active resources by type",
            "# TYPE tracker_resources_active gauge",
        ]
        for rtype, n in resources_active:
            lines.append(
                f'tracker_resources_active{{resource_type="{_prom_label(rtype)}"}} {n}'
            )
        lines += [
            "",
            "# HELP tracker_alerts_open Open alerts by severity",
            "# TYPE tracker_alerts_open gauge",
        ]
        for sev, n in alerts_open:
            lines.append(
                f'tracker_alerts_open{{severity="{_prom_label(sev)}"}} {n}'
            )
        lines += [
            "",
            "# HELP tracker_cost_run_rate_total_usd "
            "Total monthly run-rate of active resources (USD)",
            "# TYPE tracker_cost_run_rate_total_usd gauge",
            f"tracker_cost_run_rate_total_usd {run_rate_total}",
            "",
            "# HELP tracker_poller_last_success_timestamp_seconds "
            "Unix epoch of the latest successful/partial poller run completion",
            "# TYPE tracker_poller_last_success_timestamp_seconds gauge",
            f"tracker_poller_last_success_timestamp_seconds {last_success_epoch}",
        ]
        text = "\n".join(lines) + "\n"
        return text, 200, {"Content-Type": "text/plain; version=0.0.4"}
    except Exception:
        logger.exception("features route failed")
        return jsonify({"error": "Internal server error"}), 500
