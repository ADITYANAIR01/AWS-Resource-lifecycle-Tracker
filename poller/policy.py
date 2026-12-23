"""
Custodian-lite policy engine (safe by default).

Loads YAML policies (POLICIES_FILE env var, else ./config/policies.yaml),
matches them against active rows in the resources table, and — unless a
policy is explicitly not dry-run — only logs/audits what it *would* do.
Every action attempt (dry-run, success, or failure) is written to the
remediation_actions audit table with actor='policy-engine'.

This module never raises out of run_policies(): a bad policy, unknown
filter, or failed AWS call is logged, audited where possible, counted in
the returned errors tally, and processing continues with the next
resource/policy.

Supported filters (each a single-key mapping in the filters list):
    state: <exact state string>
    tag:Key=value          tag value equality
    tag:Key                tag key exists
    age_days: "> 7"        created_at older than N days; also >=, <, <=
                           and a plain number meaning "older than N"
    last_modified_days: "> 7"   same operators against last_modified
    run_rate_usd: "> 100"  same operators against run_rate_usd

Supported actions:
    notify   log + audit (+ best-effort webhook if WEBHOOK_URL is set)
    tag      boto3 EC2 create_tags — ec2 / ebs_volume / elastic_ip only
    stop     EC2 stop_instances — ec2 only, live state re-checked first
"""

import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

try:
    import yaml
except Exception:  # pragma: no cover - PyYAML is a poller requirement
    yaml = None

try:
    from utils.logger import get_logger

    logger = get_logger("poller.policy")
except Exception:  # pragma: no cover - standalone import fallback
    import logging

    logger = logging.getLogger("poller.policy")

__all__ = ["load_policies", "parse_filter", "matches", "compare_age", "run_policies"]

_KNOWN_ACTIONS = {"notify", "tag", "stop"}
_TAGGABLE_TYPES = {"ec2", "ebs_volume", "elastic_ip"}
_COMPARISON_RE = re.compile(
    r"^\s*(>=|<=|==|!=|>|<|=)?\s*(-?\d+(?:\.\d+)?)\s*$"
)


# ---------------------------------------------------------------------------
# Pure helpers (exported for tests)
# ---------------------------------------------------------------------------

def parse_comparison(expr, default_op=">"):
    """Parse '>= 7', '> 7', '<=7', '7', 7, 7.5 ... into (op, float).

    A plain number (no operator) uses default_op ('>' — i.e. older /
    greater than N). Raises ValueError on malformed input.
    """
    if isinstance(expr, bool):
        raise ValueError(f"Invalid comparison expression: {expr!r}")
    if isinstance(expr, (int, float)):
        return default_op, float(expr)
    if isinstance(expr, str):
        m = _COMPARISON_RE.match(expr)
        if not m:
            raise ValueError(f"Invalid comparison expression: {expr!r}")
        op = m.group(1) or default_op
        if op == "=":
            op = "=="
        return op, float(m.group(2))
    raise ValueError(f"Invalid comparison expression: {expr!r}")


def _apply_op(value, op, threshold):
    if op == ">":
        return value > threshold
    if op == ">=":
        return value >= threshold
    if op == "<":
        return value < threshold
    if op == "<=":
        return value <= threshold
    if op == "==":
        return value == threshold
    if op == "!=":
        return value != threshold
    raise ValueError(f"Unknown comparison operator: {op!r}")


def compare_age(value, expr):
    """Compare an age in days against an expression like '> 7' or '7'.

    Plain number means strictly older than: compare_age(10, 7) is True,
    compare_age(7, 7) is False. None value never matches. Raises
    ValueError on a malformed expression.
    """
    op, threshold = parse_comparison(expr, default_op=">")
    if value is None:
        return False
    try:
        return _apply_op(float(value), op, threshold)
    except (TypeError, ValueError):
        return False


def parse_filter(f):
    """Parse one filter entry into a normalized dict.

    Accepts a single-key dict such as {"state": "running"},
    {"tag:Environment": "dev"}, {"tag:Owner": None} (key-exists form via a
    'tag:Key' key with no '=value'), {"age_days": "> 7"}, or the string
    form "tag:Environment=dev". Raises ValueError for unknown filters or
    malformed entries (including multi-key dicts — use one key per entry).
    """
    # String form: "tag:Environment=dev" / "tag:Owner" / "state=running"
    if isinstance(f, str):
        text = f.strip()
        if text.startswith("tag:"):
            rest = text[4:]
            if not rest:
                raise ValueError(f"Malformed tag filter: {f!r}")
            if "=" in rest:
                key, value = rest.split("=", 1)
                return {"kind": "tag", "key": key, "op": "eq", "value": value}
            return {"kind": "tag", "key": rest, "op": "exists", "value": None}
        if "=" in text:
            key, value = text.split("=", 1)
            f = {key.strip(): value.strip()}
        else:
            raise ValueError(f"Unknown filter: {f!r}")

    if not isinstance(f, dict) or len(f) != 1:
        raise ValueError(f"Filter must be a single-key mapping, got: {f!r}")

    key, value = next(iter(f.items()))
    if not isinstance(key, str):
        raise ValueError(f"Filter key must be a string, got: {f!r}")
    key = key.strip()

    if key == "state":
        return {"kind": "state", "op": "eq", "value": str(value)}

    if key.startswith("tag:"):
        rest = key[4:]
        if not rest:
            raise ValueError(f"Malformed tag filter: {f!r}")
        # tag:Key=value written as the mapping key (YAML example style:
        # - tag:Environment=dev parses as {"tag:Environment": "dev"} in
        # some spellings, or {"tag:Environment=dev": None} in others —
        # support both).
        if "=" in rest:
            tag_key, tag_value = rest.split("=", 1)
            if value is not None:
                # Both sides given and disagreeing is ambiguous; prefer
                # the explicit mapping value only if the key has no '='.
                tag_value = str(value)
            return {"kind": "tag", "key": tag_key, "op": "eq", "value": tag_value}
        if value is None:
            return {"kind": "tag", "key": rest, "op": "exists", "value": None}
        return {"kind": "tag", "key": rest, "op": "eq", "value": str(value)}

    if key in ("age_days", "last_modified_days"):
        op, threshold = parse_comparison(value, default_op=">")
        return {"kind": key, "op": op, "days": threshold, "value": threshold}

    if key == "run_rate_usd":
        op, threshold = parse_comparison(value, default_op=">")
        return {"kind": "run_rate_usd", "op": op, "value": threshold}

    raise ValueError(f"Unknown filter: {key!r}")


def _expand_filter(entry):
    """Expand one filters-list entry into a list of parsed filters."""
    if isinstance(entry, dict) and len(entry) > 1:
        return [parse_filter({k: v}) for k, v in entry.items()]
    return [parse_filter(entry)]


def _parse_timestamp(value):
    """Parse an ISO-8601 string/datetime into an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _parse_tags(raw):
    """Normalize a tags value (dict, JSON text, or junk) to a dict."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _tag_str(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _age_days(resource, field, now):
    ts = _parse_timestamp(resource.get(field))
    if ts is None:
        return None
    return (now - ts).total_seconds() / 86400.0


def matches(resource, filters, now=None):
    """Return True iff resource satisfies every filter.

    Unknown or malformed filters never match (False) rather than raising,
    so a bad policy cannot crash a run. Resource may be a dict or a
    sqlite3.Row; tags may be a dict or JSON text; timestamps ISO text.
    """
    if resource is None:
        return False
    try:
        # sqlite3.Row / mapping support
        resource = resource if isinstance(resource, dict) else dict(resource)
    except Exception:
        return False
    if not filters:
        return True
    now = datetime.now(UTC) if now is None else _parse_timestamp(now) or now

    tags = _parse_tags(resource.get("tags"))

    for entry in filters:
        try:
            parsed_filters = _expand_filter(entry)
        except Exception:
            return False
        for pf in parsed_filters:
            kind = pf["kind"]
            if kind == "state":
                if str(resource.get("state")) != pf["value"]:
                    return False
            elif kind == "tag":
                if pf["op"] == "exists":
                    if pf["key"] not in tags:
                        return False
                else:
                    if pf["key"] not in tags:
                        return False
                    if _tag_str(tags[pf["key"]]) != _tag_str(pf["value"]):
                        return False
            elif kind == "age_days":
                age = _age_days(resource, "created_at", now)
                if age is None or not _apply_op(age, pf["op"], pf["days"]):
                    return False
            elif kind == "last_modified_days":
                age = _age_days(resource, "last_modified", now)
                if age is None or not _apply_op(age, pf["op"], pf["days"]):
                    return False
            elif kind == "run_rate_usd":
                try:
                    rate = float(resource.get("run_rate_usd") or 0)
                except (TypeError, ValueError):
                    return False
                if not _apply_op(rate, pf["op"], pf["value"]):
                    return False
            else:  # pragma: no cover - parse_filter only yields known kinds
                return False
    return True


# ---------------------------------------------------------------------------
# Loading / validation
# ---------------------------------------------------------------------------

def _as_bool(value, default=True):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "yes", "1", "on"):
            return True
        if low in ("false", "no", "0", "off"):
            return False
        return default
    return bool(value)


def _validate_policy(raw):
    """Return a normalized policy dict, or None if the policy is invalid."""
    if not isinstance(raw, dict):
        logger.warning(f"Policy skipped (not a mapping): {raw!r}")
        return None

    name = raw.get("name")
    resource = raw.get("resource", raw.get("resource_type"))
    if not isinstance(name, str) or not name.strip():
        logger.warning(f"Policy skipped (missing/invalid name): {raw!r}")
        return None
    if not isinstance(resource, str) or not resource.strip():
        logger.warning(f"Policy skipped ({name}: missing/invalid resource)")
        return None

    filters = raw.get("filters")
    if filters is None:
        filters = []
    elif isinstance(filters, dict):
        filters = [filters]
    if not isinstance(filters, list):
        logger.warning(f"Policy skipped ({name}: filters is not a list)")
        return None
    for entry in filters:
        try:
            _expand_filter(entry)
        except Exception as e:
            logger.warning(f"Policy skipped ({name}: {e})")
            return None

    actions = raw.get("actions")
    if not isinstance(actions, list) or not actions:
        logger.warning(f"Policy skipped ({name}: missing/empty actions)")
        return None
    normalized_actions = []
    for action in actions:
        if isinstance(action, str):
            action = {"type": action}
        if not isinstance(action, dict):
            logger.warning(f"Policy skipped ({name}: invalid action {action!r})")
            return None
        atype = str(action.get("type", "")).strip().lower()
        if atype not in _KNOWN_ACTIONS:
            logger.warning(f"Policy skipped ({name}: unknown action type {atype!r})")
            return None
        normalized = dict(action)
        normalized["type"] = atype
        if atype == "tag":
            tags = normalized.get("tags", normalized.get("tag"))
            if not isinstance(tags, dict) or not tags:
                logger.warning(f"Policy skipped ({name}: tag action needs a tags mapping)")
                return None
            normalized["tags"] = {str(k): _tag_str(v) for k, v in tags.items()}
        normalized_actions.append(normalized)

    return {
        "name": name.strip(),
        "resource": resource.strip(),
        "filters": list(filters),
        "actions": normalized_actions,
        # Safe by default: dry-run unless explicitly disabled.
        "dry_run": _as_bool(raw.get("dry_run"), default=True),
    }


def _default_policy_path():
    """./config/policies.yaml relative to cwd, else relative to repo root."""
    cwd_path = Path.cwd() / "config" / "policies.yaml"
    if cwd_path.exists():
        return cwd_path
    repo_path = Path(__file__).resolve().parent.parent / "config" / "policies.yaml"
    if repo_path.exists():
        return repo_path
    return cwd_path


def load_policies(path=None):
    """Load and validate policies. Missing/unreadable/invalid file -> [].

    Path resolution: explicit ``path`` argument, else $POLICIES_FILE,
    else config/policies.yaml (cwd-relative, then repo-root-relative).
    The example file is never loaded implicitly.
    """
    if path is None:
        env_path = os.environ.get("POLICIES_FILE", "").strip()
        path = env_path or _default_policy_path()

    path = Path(path)
    if not path.exists():
        logger.debug(f"No policies file at {path} — policy engine is a no-op")
        return []
    if yaml is None:
        logger.warning("PyYAML is not available — policy engine is a no-op")
        return []

    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except Exception as e:
        logger.warning(f"Could not parse policies file {path}: {e} — skipping all policies")
        return []

    if data is None:
        return []
    if not isinstance(data, dict):
        logger.warning(f"Policies file {path} is not a mapping — skipping all policies")
        return []
    raw_policies = data.get("policies")
    if raw_policies is None:
        return []
    if not isinstance(raw_policies, list):
        logger.warning(f"Policies file {path}: 'policies' is not a list — skipping all policies")
        return []

    policies = []
    for raw in raw_policies:
        validated = _validate_policy(raw)
        if validated is not None:
            policies.append(validated)
    return policies


# ---------------------------------------------------------------------------
# Auditing
# ---------------------------------------------------------------------------

def _audit(conn, resource, policy_name, action_type, status, detail):
    """Insert one remediation_actions row and commit. Never raises."""
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        conn.execute(
            """
            INSERT INTO remediation_actions
                (created_at, actor, account_id, region, resource_type,
                 resource_id, action, status, detail)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_iso,
                "policy-engine",
                resource.get("account_id"),
                resource.get("region"),
                resource.get("resource_type"),
                resource.get("resource_id"),
                f"policy:{action_type}:{policy_name}",
                status,
                detail,
            ),
        )
        conn.commit()
    except Exception as e:
        logger.warning(f"Policy audit insert failed: {e}")


# ---------------------------------------------------------------------------
# Action execution (non-dry-run only)
# ---------------------------------------------------------------------------

def _ec2_client(session, region):
    try:
        return session.client("ec2", region_name=region)
    except TypeError:
        return session.client("ec2")


def _live_ec2_state(client, resource_id):
    """Best-effort live state via describe_instances; None if unknown."""
    resp = client.describe_instances(InstanceIds=[resource_id])
    if not isinstance(resp, dict):
        return None
    # Standard shape: {"Reservations": [{"Instances": [{"State": {"Name": ...}}]}]}
    for reservation in resp.get("Reservations", []) or []:
        if not isinstance(reservation, dict):
            continue
        for inst in reservation.get("Instances", []) or []:
            if isinstance(inst, dict):
                state = inst.get("State")
                if isinstance(state, dict) and state.get("Name"):
                    return state["Name"]
                if inst.get("InstanceId") == resource_id and isinstance(state, str):
                    return state
    # Flat fallbacks some fakes/clients may produce
    for inst in resp.get("Instances", []) or []:
        if isinstance(inst, dict):
            state = inst.get("State")
            if isinstance(state, dict) and state.get("Name"):
                return state["Name"]
    state = resp.get("State")
    if isinstance(state, dict) and state.get("Name"):
        return state["Name"]
    return None


def _execute_notify(session, resource, policy, action):
    """Log + best-effort webhook. Returns (True, detail)."""
    name = policy["name"]
    message = action.get("message") or (
        f"Policy '{name}' matched {resource.get('resource_type')}/"
        f"{resource.get('resource_id')}"
    )
    logger.info(f"POLICY NOTIFY {message}")
    detail = str(message)
    # Best-effort webhook mirror, only when configured. Imported lazily
    # (and poller dir ensured on sys.path) so importing this module stays
    # light for tests calling policies from any working directory.
    if os.environ.get("WEBHOOK_URL"):
        try:
            poller_dir = str(Path(__file__).resolve().parent)
            if poller_dir not in sys.path:
                sys.path.insert(0, poller_dir)
            from notifier.webhook import send_webhook_alert

            alert = {
                "resource_id": resource.get("resource_id"),
                "resource_name": resource.get("resource_name") or resource.get("resource_id"),
                "resource_type": resource.get("resource_type"),
                "account_id": resource.get("account_id"),
                "region": resource.get("region"),
                "severity": "warning",
                "alert_type": f"policy:{name}",
                "message": detail,
                "triggered_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            if send_webhook_alert(alert):
                detail += " (webhook sent)"
        except Exception as e:
            logger.warning(f"Policy notify webhook failed (best-effort): {e}")
    return True, detail


def _execute_tag(session, resource, policy, action, region):
    """Apply tags via EC2 create_tags. Returns (ok, detail)."""
    resource_type = resource.get("resource_type")
    resource_id = resource.get("resource_id")
    if resource_type not in _TAGGABLE_TYPES:
        return False, f"tag action unsupported for resource type {resource_type!r} (supported: ec2, ebs_volume, elastic_ip)"
    tags = action.get("tags") or action.get("tag") or {}
    if not isinstance(tags, dict) or not tags:
        return False, "tag action has no tags mapping"
    client = _ec2_client(session, region)
    client.create_tags(
        Resources=[resource_id],
        Tags=[{"Key": str(k), "Value": _tag_str(v)} for k, v in tags.items()],
    )
    return True, f"tagged {resource_type}/{resource_id} with {tags}"


def _execute_stop(session, resource, policy, action, region):
    """Stop an EC2 instance after a live-state recheck. Returns (ok, detail)."""
    resource_type = resource.get("resource_type")
    resource_id = resource.get("resource_id")
    if resource_type != "ec2":
        return False, f"stop action supported only for ec2, got {resource_type!r}"
    client = _ec2_client(session, region)
    live_state = _live_ec2_state(client, resource_id)
    if live_state != "running":
        return False, (
            f"live state recheck: {resource_id} is {live_state!r}, not 'running' — "
            f"stop skipped"
        )
    client.stop_instances(InstanceIds=[resource_id])
    return True, f"stop requested for ec2/{resource_id} (live state was running)"


def _execute_action(session, resource, policy, action, region):
    atype = action["type"]
    if atype == "notify":
        return _execute_notify(session, resource, policy, action)
    if atype == "tag":
        return _execute_tag(session, resource, policy, action, region)
    if atype == "stop":
        return _execute_stop(session, resource, policy, action, region)
    return False, f"unknown action type {atype!r}"


def _describe_action(action):
    atype = action.get("type", "?")
    if atype == "tag":
        return f"tag {action.get('tags') or action.get('tag')}"
    return atype


# ---------------------------------------------------------------------------
# Engine entry point (called from poller/main.py)
# ---------------------------------------------------------------------------

def run_policies(conn, session, account_id, region):
    """Evaluate all policies against active resources for account/region.

    Returns {"matched": int, "acted": int, "dry_run": int, "errors": int}:
    matched = policy/resource matches, acted = successfully executed
    (non-dry-run) actions, dry_run = actions audited as dry-run,
    errors = failed actions plus invalid policies skipped.
    Never raises.
    """
    result = {"matched": 0, "acted": 0, "dry_run": 0, "errors": 0}

    try:
        policies = load_policies()
    except Exception as e:  # load_policies is defensive; belt-and-braces
        logger.warning(f"Policy loading failed: {e}")
        result["errors"] += 1
        return result
    if not policies:
        return result

    now = datetime.now(UTC)

    for policy in policies:
        # Re-validate filters defensively (loaders already did; policies
        # could only reach here via load_policies, but never crash).
        try:
            for entry in policy.get("filters") or []:
                _expand_filter(entry)
        except Exception as e:
            logger.warning(f"Policy '{policy.get('name')}' skipped: {e}")
            result["errors"] += 1
            continue

        clauses = ["resource_type = ?", "is_active = 1"]
        params = [policy["resource"]]
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)
        if region:
            clauses.append("region = ?")
            params.append(region)
        sql = (
            "SELECT resource_id, resource_type, resource_name, account_id, "
            "region, state, created_at, last_modified, last_activity_at, "
            f"tags, run_rate_usd, is_active FROM resources "
            f"WHERE {' AND '.join(clauses)}"
        )
        try:
            cursor = conn.execute(sql, params)
            columns = [d[0] for d in cursor.description] if cursor.description else []
            rows = [dict(zip(columns, row, strict=False)) for row in cursor.fetchall()]
        except Exception as e:
            logger.warning(
                f"Policy '{policy['name']}' resource query failed: {e}"
            )
            result["errors"] += 1
            continue

        for resource in rows:
            try:
                if not matches(resource, policy.get("filters") or [], now=now):
                    continue
            except Exception as e:
                logger.warning(
                    f"Policy '{policy['name']}' match error on "
                    f"{resource.get('resource_id')}: {e}"
                )
                result["errors"] += 1
                continue

            result["matched"] += 1
            is_dry_run = _as_bool(policy.get("dry_run"), default=True)

            for action in policy.get("actions") or []:
                atype = action.get("type", "?")
                label = f"{resource.get('resource_type')}/{resource.get('resource_id')}"
                try:
                    if is_dry_run:
                        logger.info(
                            f"POLICY DRY-RUN would {_describe_action(action)} "
                            f"{label} (policy {policy['name']})"
                        )
                        _audit(
                            conn, resource, policy["name"], atype, "dry_run",
                            f"would {_describe_action(action)} {label}",
                        )
                        result["dry_run"] += 1
                    else:
                        ok, detail = _execute_action(
                            session, resource, policy, action, region
                        )
                        if ok:
                            _audit(conn, resource, policy["name"], atype, "success", detail)
                            result["acted"] += 1
                        else:
                            _audit(conn, resource, policy["name"], atype, "failed", detail)
                            result["errors"] += 1
                except Exception as e:
                    detail = f"{type(e).__name__}: {e}"
                    logger.warning(
                        f"Policy '{policy['name']}' {atype} failed on {label}: {detail}"
                    )
                    _audit(conn, resource, policy["name"], atype, "failed", detail)
                    result["errors"] += 1

    if result["matched"] or result["errors"]:
        logger.info(
            f"Policy engine: matched={result['matched']} "
            f"acted={result['acted']} dry_run={result['dry_run']} "
            f"errors={result['errors']}"
        )
    return result
