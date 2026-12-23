"""
Hermetic unit tests for poller/policy.py (Custodian-lite policy engine).

No AWS and no DB server: filters/matching are tested as pure functions,
and run_policies is tested against a temp SQLite DB built from
db/schema.sqlite.sql with a fake boto3 session that records calls.
"""

import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

# policy.py lives in poller/ and imports relative to that dir at runtime
# (notifier.webhook lazily); tests stay light because policy.py does not
# import db.connection — the connection is passed in.
POLLER_DIR = Path(__file__).parent.parent / "poller"
if str(POLLER_DIR) not in sys.path:
    sys.path.insert(0, str(POLLER_DIR))

import policy as policy_engine  # noqa: E402

NOW = datetime.now(UTC)
ACCOUNT = "123456789012"
REGION = "ap-south-1"


def iso_days_ago(days):
    return (NOW - timedelta(days=days)).isoformat(timespec="seconds")


def make_resource(**overrides):
    resource = {
        "resource_id": "i-0123456789abcdef0",
        "resource_type": "ec2",
        "resource_name": "test-instance",
        "account_id": ACCOUNT,
        "region": REGION,
        "state": "running",
        "created_at": iso_days_ago(30),
        "last_modified": iso_days_ago(30),
        "last_activity_at": None,
        "tags": {"Environment": "dev", "Owner": "alice"},
        "run_rate_usd": 50.0,
        "is_active": 1,
    }
    resource.update(overrides)
    return resource


# ---------------------------------------------------------------------------
# Fake AWS session/client
# ---------------------------------------------------------------------------

class FakeEC2Client:
    """Records every call; describe returns a configurable live state."""

    def __init__(self, live_state="running"):
        self.calls = []  # list of (method_name, kwargs)
        self.live_state = live_state

    def describe_instances(self, **kwargs):
        self.calls.append(("describe_instances", kwargs))
        instance_id = (kwargs.get("InstanceIds") or ["i-unknown"])[0]
        return {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": instance_id,
                            "State": {"Name": self.live_state},
                        }
                    ]
                }
            ]
        }

    def stop_instances(self, **kwargs):
        self.calls.append(("stop_instances", kwargs))
        return {}

    def create_tags(self, **kwargs):
        self.calls.append(("create_tags", kwargs))
        return {}

    def method_names(self):
        return [name for name, _ in self.calls]


class FakeSession:
    def __init__(self, live_state="running"):
        self.ec2 = FakeEC2Client(live_state=live_state)
        self.client_calls = []  # list of (service, kwargs)

    def client(self, service, **kwargs):
        self.client_calls.append((service, kwargs))
        return self.ec2


# ---------------------------------------------------------------------------
# Temp DB helpers (schema straight from db/schema.sqlite.sql)
# ---------------------------------------------------------------------------

@pytest.fixture
def conn():
    schema_path = Path(__file__).parent.parent / "db" / "schema.sqlite.sql"
    connection = sqlite3.connect(":memory:")
    connection.executescript(schema_path.read_text(encoding="utf-8"))
    yield connection
    connection.close()


def insert_resource(conn, **overrides):
    r = make_resource(**overrides)
    conn.execute(
        """
        INSERT INTO resources
            (resource_id, resource_type, resource_name, account_id, region,
             state, created_at, first_seen, last_seen, last_modified,
             last_activity_at, tags, run_rate_usd, is_active)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            r["resource_id"],
            r["resource_type"],
            r["resource_name"],
            r["account_id"],
            r["region"],
            r["state"],
            r["created_at"],
            iso_days_ago(60),
            NOW.isoformat(timespec="seconds"),
            r["last_modified"],
            r["last_activity_at"],
            r["tags"] if isinstance(r["tags"], str) else json.dumps(r["tags"]),
            r["run_rate_usd"],
            r["is_active"],
        ),
    )
    conn.commit()
    return r


def audit_rows(conn):
    cur = conn.execute(
        "SELECT actor, account_id, region, resource_type, resource_id, "
        "action, status, detail FROM remediation_actions ORDER BY id"
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def write_policies(tmp_path, monkeypatch, text, name="policies.yaml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("POLICIES_FILE", str(path))
    return path


DRY_RUN_POLICY = """
policies:
  - name: stop-old-dev-ec2
    resource: ec2
    filters:
      - state: running
      - tag:Environment=dev
      - age_days: "> 7"
    actions:
      - type: notify
      - type: tag
        tags: {ReviewBy: "2026-01-01"}
      - type: stop
    # dry_run omitted on purpose in some tests; explicit here by default
"""


# ---------------------------------------------------------------------------
# Pure filter helpers
# ---------------------------------------------------------------------------

def test_matches_state_exact():
    r = make_resource(state="running")
    assert policy_engine.matches(r, [{"state": "running"}]) is True
    assert policy_engine.matches(r, [{"state": "stopped"}]) is False


def test_matches_tag_equals_and_exists():
    r = make_resource(tags={"Environment": "dev"})
    assert policy_engine.matches(r, [{"tag:Environment": "dev"}]) is True
    # YAML `- tag:Environment=dev` spelling: single key with '=' in it
    assert policy_engine.matches(r, [{"tag:Environment=dev": None}]) is True
    assert policy_engine.matches(r, [{"tag:Environment": "prod"}]) is False
    assert policy_engine.matches(r, [{"tag:Environment": None}]) is True
    assert policy_engine.matches(r, [{"tag:Owner": None}]) is False
    # tags stored as JSON text (as in the DB) work too
    r_json = make_resource(tags=json.dumps({"Environment": "dev"}))
    assert policy_engine.matches(r_json, [{"tag:Environment": "dev"}]) is True


def test_compare_age_operators():
    assert policy_engine.compare_age(10, "> 7") is True
    assert policy_engine.compare_age(5, "> 7") is False
    assert policy_engine.compare_age(7, ">= 7") is True
    assert policy_engine.compare_age(3, "< 7") is True
    assert policy_engine.compare_age(10, 7) is True       # plain = older than
    assert policy_engine.compare_age(7, 7) is False       # plain is strict >
    assert policy_engine.compare_age(None, "> 7") is False
    with pytest.raises(ValueError):
        policy_engine.compare_age(10, "banana")


def test_matches_age_and_last_modified():
    old = make_resource(created_at=iso_days_ago(30), last_modified=iso_days_ago(2))
    assert policy_engine.matches(old, [{"age_days": "> 7"}], now=NOW) is True
    assert policy_engine.matches(old, [{"age_days": "> 90"}], now=NOW) is False
    assert policy_engine.matches(old, [{"last_modified_days": "> 7"}], now=NOW) is False
    assert policy_engine.matches(old, [{"last_modified_days": "< 7"}], now=NOW) is True

    fresh = make_resource(created_at=iso_days_ago(1))
    assert policy_engine.matches(fresh, [{"age_days": "> 7"}], now=NOW) is False
    assert policy_engine.matches(fresh, [{"age_days": 0}], now=NOW) is True

    # missing timestamp never matches an age filter
    no_ts = make_resource(created_at=None)
    assert policy_engine.matches(no_ts, [{"age_days": "> 1"}], now=NOW) is False


def test_matches_run_rate():
    r = make_resource(run_rate_usd=150.0)
    assert policy_engine.matches(r, [{"run_rate_usd": "> 100"}]) is True
    assert policy_engine.matches(r, [{"run_rate_usd": "> 200"}]) is False
    assert policy_engine.matches(r, [{"run_rate_usd": ">= 150"}]) is True
    assert policy_engine.matches(r, [{"run_rate_usd": 100}]) is True


def test_matches_combined_filters_empty_and_unknown():
    r = make_resource()
    assert policy_engine.matches(r, []) is True
    assert policy_engine.matches(r, None) is True
    combined = [{"state": "running"}, {"tag:Environment": "dev"}, {"age_days": "> 7"}]
    assert policy_engine.matches(r, combined, now=NOW) is True
    # unknown filter: never matches, never raises
    assert policy_engine.matches(r, [{"bogus_filter": "x"}]) is False
    with pytest.raises(ValueError):
        policy_engine.parse_filter({"bogus_filter": "x"})
    with pytest.raises(ValueError):
        policy_engine.parse_filter({"age_days": "banana"})
    with pytest.raises(ValueError):
        policy_engine.parse_filter({})


def test_parse_filter_shapes():
    assert policy_engine.parse_filter({"state": "running"})["kind"] == "state"
    tag = policy_engine.parse_filter({"tag:Environment": "dev"})
    assert tag["kind"] == "tag" and tag["key"] == "Environment" and tag["op"] == "eq"
    exists = policy_engine.parse_filter({"tag:Owner": None})
    assert exists["kind"] == "tag" and exists["op"] == "exists"
    eq_spelling = policy_engine.parse_filter({"tag:Environment=dev": None})
    assert eq_spelling["key"] == "Environment" and eq_spelling["value"] == "dev"
    age = policy_engine.parse_filter({"age_days": "> 7"})
    assert age["kind"] == "age_days" and age["op"] == ">" and age["days"] == 7


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def test_load_policies_missing_file_returns_empty(tmp_path, monkeypatch):
    assert policy_engine.load_policies(str(tmp_path / "does-not-exist.yaml")) == []
    monkeypatch.setenv("POLICIES_FILE", str(tmp_path / "also-missing.yaml"))
    assert policy_engine.load_policies() == []


def test_load_policies_dry_run_defaults_true(tmp_path, monkeypatch):
    path = write_policies(tmp_path, monkeypatch, DRY_RUN_POLICY)
    policies = policy_engine.load_policies(str(path))
    assert len(policies) == 1
    assert policies[0]["name"] == "stop-old-dev-ec2"
    assert policies[0]["dry_run"] is True  # omitted in YAML -> must default True


def test_load_policies_invalid_yaml_policy_skipped_not_crashed(tmp_path, monkeypatch):
    # Syntactically invalid YAML -> [] rather than an exception
    path = write_policies(tmp_path, monkeypatch, "policies: [\n  - name: broken\n")
    assert policy_engine.load_policies(str(path)) == []

    # One good policy + several invalid ones -> only the good one loads
    text = """
policies:
  - name: good-notify
    resource: ebs_volume
    filters:
      - state: available
    actions:
      - type: notify
  - name: bad-unknown-filter
    resource: ec2
    filters:
      - frobnicate: yes
    actions:
      - type: stop
  - resource: ec2
    actions:
      - type: stop
  - name: bad-action
    resource: ec2
    actions:
      - type: terminate-everything
"""
    path = write_policies(tmp_path, monkeypatch, text)
    policies = policy_engine.load_policies(str(path))
    assert [p["name"] for p in policies] == ["good-notify"]


# ---------------------------------------------------------------------------
# run_policies: dry-run (the default) must not touch AWS
# ---------------------------------------------------------------------------

def test_run_policies_dry_run_makes_no_aws_calls(conn, tmp_path, monkeypatch):
    write_policies(tmp_path, monkeypatch, DRY_RUN_POLICY)  # dry_run omitted -> True
    insert_resource(conn)  # matches: running, Environment=dev, 30d old
    insert_resource(  # no match: prod tag
        conn, resource_id="i-prod000000000001",
        tags={"Environment": "prod"},
    )
    insert_resource(  # no match: inactive
        conn, resource_id="i-inactive0000001", is_active=0,
    )
    fake = FakeSession()

    result = policy_engine.run_policies(conn, fake, ACCOUNT, REGION)

    assert result == {"matched": 1, "acted": 0, "dry_run": 3, "errors": 0}
    # dry-run: session.client was never even called
    assert fake.client_calls == []
    assert fake.ec2.calls == []

    rows = audit_rows(conn)
    assert len(rows) == 3
    assert all(r["status"] == "dry_run" for r in rows)
    assert all(r["actor"] == "policy-engine" for r in rows)
    assert rows[0]["action"] == "policy:notify:stop-old-dev-ec2"
    assert rows[1]["action"] == "policy:tag:stop-old-dev-ec2"
    assert rows[2]["action"] == "policy:stop:stop-old-dev-ec2"
    assert all(r["resource_id"] == "i-0123456789abcdef0" for r in rows)


def test_run_policies_missing_file_is_noop(conn, tmp_path, monkeypatch):
    monkeypatch.setenv("POLICIES_FILE", str(tmp_path / "missing.yaml"))
    insert_resource(conn)
    fake = FakeSession()
    result = policy_engine.run_policies(conn, fake, ACCOUNT, REGION)
    assert result == {"matched": 0, "acted": 0, "dry_run": 0, "errors": 0}
    assert fake.client_calls == []
    assert audit_rows(conn) == []


def test_run_policies_invalid_policy_file_does_not_crash(conn, tmp_path, monkeypatch):
    write_policies(tmp_path, monkeypatch, "policies: [\n  - name: broken\n")
    insert_resource(conn)
    fake = FakeSession()
    # must not raise
    result = policy_engine.run_policies(conn, fake, ACCOUNT, REGION)
    assert result["matched"] == 0
    assert fake.client_calls == []


def test_run_policies_unknown_filter_policy_skipped(conn, tmp_path, monkeypatch):
    text = """
policies:
  - name: bad-policy
    resource: ec2
    filters:
      - frobnicate: yes
    actions:
      - type: stop
    dry_run: false
  - name: good-notify
    resource: ec2
    filters:
      - state: running
    actions:
      - type: notify
    dry_run: false
"""
    write_policies(tmp_path, monkeypatch, text)
    insert_resource(conn)
    fake = FakeSession()
    result = policy_engine.run_policies(conn, fake, ACCOUNT, REGION)
    # bad policy was dropped at load; good notify matched + acted, no AWS client needed
    assert result["matched"] == 1
    assert result["acted"] == 1
    assert result["errors"] == 0
    rows = audit_rows(conn)
    assert len(rows) == 1 and rows[0]["action"] == "policy:notify:good-notify"
    assert rows[0]["status"] == "success"


# ---------------------------------------------------------------------------
# run_policies: non-dry-run execution against the fake session
# ---------------------------------------------------------------------------

LIVE_POLICY = """
policies:
  - name: tag-and-stop-old-dev
    resource: ec2
    filters:
      - state: running
      - tag:Environment=dev
      - age_days: "> 7"
    actions:
      - type: tag
        tags: {ReviewBy: "2026-01-01"}
      - type: stop
    dry_run: false
"""


def test_run_policies_live_tag_and_stop(conn, tmp_path, monkeypatch):
    write_policies(tmp_path, monkeypatch, LIVE_POLICY)
    insert_resource(conn)
    fake = FakeSession(live_state="running")

    result = policy_engine.run_policies(conn, fake, ACCOUNT, REGION)

    assert result == {"matched": 1, "acted": 2, "dry_run": 0, "errors": 0}
    names = fake.ec2.method_names()
    assert "create_tags" in names
    # live-state recheck happens before stopping
    assert names.index("describe_instances") < names.index("stop_instances")
    tag_kwargs = dict((n, k) for n, k in fake.ec2.calls)["create_tags"]
    assert tag_kwargs["Resources"] == ["i-0123456789abcdef0"]
    assert tag_kwargs["Tags"] == [{"Key": "ReviewBy", "Value": "2026-01-01"}]

    rows = audit_rows(conn)
    assert [r["status"] for r in rows] == ["success", "success"]
    assert rows[0]["action"] == "policy:tag:tag-and-stop-old-dev"
    assert rows[1]["action"] == "policy:stop:tag-and-stop-old-dev"


def test_run_policies_stop_skipped_when_live_state_not_running(conn, tmp_path, monkeypatch):
    write_policies(tmp_path, monkeypatch, LIVE_POLICY)
    insert_resource(conn)
    fake = FakeSession(live_state="stopped")  # DB says running, AWS disagrees

    result = policy_engine.run_policies(conn, fake, ACCOUNT, REGION)

    assert "stop_instances" not in fake.ec2.method_names()
    assert result["acted"] == 1  # tag still succeeded
    assert result["errors"] == 1  # stop audited as failed
    rows = audit_rows(conn)
    stop_rows = [r for r in rows if r["action"].startswith("policy:stop:")]
    assert len(stop_rows) == 1 and stop_rows[0]["status"] == "failed"


def test_run_policies_tag_unsupported_type_fails_audit(conn, tmp_path, monkeypatch):
    text = """
policies:
  - name: tag-an-s3-bucket
    resource: s3
    filters:
      - state: available
    actions:
      - type: tag
        tags: {Owner: "nobody"}
    dry_run: false
"""
    write_policies(tmp_path, monkeypatch, text)
    insert_resource(
        conn, resource_id="my-bucket", resource_type="s3", state="available",
        tags={},
    )
    fake = FakeSession()

    result = policy_engine.run_policies(conn, fake, ACCOUNT, REGION)

    assert result["matched"] == 1
    assert result["acted"] == 0
    assert result["errors"] == 1
    assert fake.ec2.calls == []  # unsupported type: no AWS call attempted
    rows = audit_rows(conn)
    assert len(rows) == 1 and rows[0]["status"] == "failed"
    assert rows[0]["action"] == "policy:tag:tag-an-s3-bucket"


def test_example_policies_file_is_valid_and_safe():
    """config/policies.example.yaml parses; mutating policies stay dry-run."""
    path = Path(__file__).parent.parent / "config" / "policies.example.yaml"
    policies = policy_engine.load_policies(str(path))
    assert len(policies) == 3
    for p in policies:
        action_types = {a["type"] for a in p["actions"]}
        if action_types & {"tag", "stop"}:
            assert p["dry_run"] is True, p["name"]
