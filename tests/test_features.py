"""Unit tests for app/routes/features.py (remediation, graph, metrics).

Hermetic: temp SQLite DB (real schema v4) + fake boto3 EC2 client injected
via sys.modules. Designed for the Docker app image (python3.11 + flask);
the remediation endpoint requires a dashboard-password re-authentication
field ("password") in the body — see audit hardening H2.
"""

import importlib.util
import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
APP_DIR = PROJECT_ROOT / "app"
for _p in (str(APP_DIR), str(PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

PASSWORD = "pw123456"


def _load_features():
    spec = importlib.util.spec_from_file_location(
        "features_route_ut", APP_DIR / "routes" / "features.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# --- sqlite conn with the app's cursor-wrapper contract -------------------
class _CtxCursor:
    def __init__(self, cur):
        self._cur = cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self._cur.close()
        return False

    def execute(self, sql, params=()):
        self._cur.execute(sql, params)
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

    def executescript(self, sql):
        return self._cur.executescript(sql)


class _Conn(sqlite3.Connection):
    def cursor(self, *a, **k):
        return _CtxCursor(super().cursor(*a, **k))


def _make_conn(path):
    conn = sqlite3.connect(path, factory=_Conn)
    conn.row_factory = sqlite3.Row
    schema = (PROJECT_ROOT / "db" / "schema.sqlite.sql").read_text()
    conn.executescript(schema)
    conn.commit()
    return conn


def _insert_resource(conn, rid, rtype, state="running", region="eu-central-1", name=None):
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO resources (resource_id, resource_type, resource_name, account_id,
                               region, state, created_at, first_seen, last_seen,
                               last_modified, tags, estimated_cost_usd, run_rate_usd, is_active)
        VALUES (?, ?, ?, '123456789012', ?, ?, '2026-01-01T00:00:00+00:00',
                '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00',
                '2026-01-01T00:00:00+00:00', '{}', 0, 0, 1)
        """,
        (rid, rtype, name or rid, region, state),
    )
    conn.commit()


class _FakeEC2:
    calls = []
    live_instance_state = "running"
    live_volume_state = "available"
    live_eip_associated = False

    @classmethod
    def reset(cls):
        cls.calls = []
        cls.live_instance_state = "running"
        cls.live_volume_state = "available"
        cls.live_eip_associated = False

    def describe_instances(self, InstanceIds=None):
        return {"Reservations": [{"Instances": [{"InstanceId": (InstanceIds or ["?"])[0], "State": {"Name": self.live_instance_state}}]}]}

    def describe_volumes(self, VolumeIds=None):
        return {"Volumes": [{"VolumeId": (VolumeIds or ["?"])[0], "State": self.live_volume_state}]}

    def describe_addresses(self, AllocationIds=None, PublicIps=None):
        addr = {"PublicIp": (PublicIps or ["203.0.113.5"])[0]}
        if self.live_eip_associated:
            addr["AssociationId"] = "eipassoc-123"
        return {"Addresses": [addr]}

    def stop_instances(self, InstanceIds):
        self.calls.append(("stop_instances", tuple(InstanceIds)))

    def delete_volume(self, VolumeId):
        self.calls.append(("delete_volume", VolumeId))

    def release_address(self, **kw):
        self.calls.append(("release_address", kw))


class _FakeSession:
    def __init__(self, region_name=None):
        pass

    def client(self, name, **kw):
        assert name == "ec2"
        return _FakeEC2()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    from flask import Flask
    from werkzeug.security import generate_password_hash

    features = _load_features()
    db_file = str(tmp_path / "features-test.db")
    conn = _make_conn(db_file)
    monkeypatch.setattr(features, "get_connection", lambda: conn)

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.Session = _FakeSession
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    _FakeEC2.reset()
    monkeypatch.delenv("AWS_ACCOUNT_ID", raising=False)

    app = Flask("features_test")
    app.config["TESTING"] = True
    app.config["DASHBOARD_PASSWORD_HASH"] = generate_password_hash(PASSWORD)
    app.register_blueprint(features.features_bp)
    client = app.test_client()
    return {"features": features, "conn": conn, "client": client}


def _post(client, rtype, rid, body):
    return client.post(
        f"/api/remediate/{rtype}/{rid}",
        json=body,
        headers={"Authorization": "Basic YWRtaW46d2hhdGV2ZXI="},  # admin:whatever (identity only)
    )


# --- remediation guards ------------------------------------------------------

def test_wrong_confirm_rejected(env):
    _insert_resource(env["conn"], "i-1", "ec2")
    r = _post(env["client"], "ec2", "i-1", {"action": "stop_ec2", "confirm": "nope", "password": PASSWORD})
    assert r.status_code == 400
    assert _FakeEC2.calls == []


def test_wrong_password_rejected(env):
    _insert_resource(env["conn"], "i-1", "ec2")
    r = _post(env["client"], "ec2", "i-1", {"action": "stop_ec2", "confirm": "i-1", "password": "wrong"})
    assert r.status_code == 403
    assert _FakeEC2.calls == []


def test_unknown_action_rejected(env):
    _insert_resource(env["conn"], "i-1", "ec2")
    r = _post(env["client"], "ec2", "i-1", {"action": "terminate", "confirm": "i-1", "password": PASSWORD})
    assert r.status_code == 400


def test_missing_resource_404(env):
    r = _post(env["client"], "ec2", "i-missing", {"action": "stop_ec2", "confirm": "i-missing", "password": PASSWORD})
    assert r.status_code == 404


def test_wrong_type_for_action(env):
    _insert_resource(env["conn"], "i-1", "ec2")
    r = _post(env["client"], "ec2", "i-1", {"action": "delete_ebs_volume", "confirm": "i-1", "password": PASSWORD})
    assert r.status_code == 400


def test_db_state_guard(env):
    _insert_resource(env["conn"], "i-1", "ec2", state="stopped")
    r = _post(env["client"], "ec2", "i-1", {"action": "stop_ec2", "confirm": "i-1", "password": PASSWORD})
    assert r.status_code == 400
    assert _FakeEC2.calls == []


def test_live_state_mismatch_409_and_audit(env):
    _insert_resource(env["conn"], "i-1", "ec2", state="running")
    _FakeEC2.live_instance_state = "stopped"  # DB says running, AWS disagrees
    r = _post(env["client"], "ec2", "i-1", {"action": "stop_ec2", "confirm": "i-1", "password": PASSWORD})
    assert r.status_code == 409
    assert _FakeEC2.calls == []
    cur = env["conn"].cursor()
    cur.execute("SELECT status, detail FROM remediation_actions")
    rows = cur.fetchall()
    assert len(rows) == 1 and rows[0]["status"] == "failed" and "live" in rows[0]["detail"]


def test_successful_stop_writes_back_and_audits(env):
    _insert_resource(env["conn"], "i-1", "ec2", state="running")
    r = _post(env["client"], "ec2", "i-1", {"action": "stop_ec2", "confirm": "i-1", "password": PASSWORD})
    assert r.status_code == 200
    assert r.get_json()["success"] is True
    assert ("stop_instances", ("i-1",)) in _FakeEC2.calls
    cur = env["conn"].cursor()
    cur.execute("SELECT state FROM resources WHERE resource_id='i-1'")
    assert cur.fetchone()["state"] == "stopped"
    cur.execute("SELECT status, actor FROM remediation_actions")
    row = cur.fetchone()
    assert row["status"] == "success" and row["actor"] == "admin"


def test_release_eip_by_public_ip(env):
    _insert_resource(env["conn"], "203.0.113.5", "elastic_ip", state="unassociated")
    r = _post(env["client"], "elastic_ip", "203.0.113.5",
              {"action": "release_eip", "confirm": "203.0.113.5", "password": PASSWORD})
    assert r.status_code == 200
    assert ("release_address", {"PublicIp": "203.0.113.5"}) in _FakeEC2.calls


# --- graph -------------------------------------------------------------------

def test_graph_resource_edges(env):
    conn = env["conn"]
    _insert_resource(conn, "i-9", "ec2", state="running", name="web-01")
    _insert_resource(conn, "sg-9", "security_group", state="in-use", name="web-sg")
    _insert_resource(conn, "vol-9", "ebs_volume", state="in-use")
    raw = {"InstanceId": "i-9", "SubnetId": "subnet-9", "VpcId": "vpc-9",
           "NetworkInterfaces": [{"Groups": [{"GroupId": "sg-9"}]}],
           "BlockDeviceMappings": [{"Ebs": {"VolumeId": "vol-9"}}]}
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO resource_snapshots (resource_id, resource_type, account_id, region, polled_at, state, tags, raw_api_response) VALUES ('i-9','ec2','123456789012','eu-central-1','2026-01-02T00:00:00+00:00','running','{}',?)",
        (json.dumps(raw),),
    )
    conn.commit()
    r = env["client"].get("/api/graph/resource/ec2/i-9", headers={"Authorization": "Basic YWRtaW46eA=="})
    assert r.status_code == 200
    data = r.get_json()
    kinds = {e["kind"] for e in data["edges"]}
    assert {"contains", "in_subnet", "in_vpc", "has_volume"} <= kinds
    labels = {n["id"]: n["label"] for n in data["nodes"]}
    assert labels["sg-9"] == "web-sg" and labels["i-9"] == "web-01"
    assert data["data_complete"] is True


def test_graph_missing_resource_404(env):
    r = env["client"].get("/api/graph/resource/ec2/i-nope", headers={"Authorization": "Basic YWRtaW46eA=="})
    assert r.status_code == 404


# --- metrics -----------------------------------------------------------------

def test_metrics_format(env):
    _insert_resource(env["conn"], "i-1", "ec2")
    r = env["client"].get("/metrics", headers={"Authorization": "Basic YWRtaW46eA=="})
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert 'tracker_resources_active{resource_type="ec2"} 1' in body
    assert "tracker_poller_last_success_timestamp_seconds" in body
