"""
Guards for the alert-rule SQL and the triplicated SQLite schema.

- Every ALERT_RULES query must execute against a real (empty) SQLite DB
  with its get_params() — catches placeholder-count mismatches and
  dialect errors before they silently no-op in production.
- ec2_long_running / ec2_stopped_too_long must actually fire for old
  resources (regression: they bound an int day-count where the query
  expects an ISO cutoff string, so TEXT < INTEGER was never true).
- The schema DDL exists in three places (app/db/connection.py,
  poller/db/connection.py, db/schema.sqlite.sql) because the app and
  poller Docker build contexts are disjoint; all three must stay
  byte-identical.
"""

import ast
import sqlite3
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
OLD = "2020-01-01T00:00:00+00:00"


def _schema_sql_from_connection(path: Path) -> str:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "SCHEMA_SQL":
            return ast.literal_eval(node.value)
    raise AssertionError(f"SCHEMA_SQL not found in {path}")


@pytest.fixture()
def db_conn(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "rules-test.db"))
    conn.row_factory = sqlite3.Row
    conn.executescript((PROJECT_ROOT / "db" / "schema.sqlite.sql").read_text())
    return conn


def _insert_ec2(conn, rid, state, tags="{}"):
    conn.execute(
        """
        INSERT INTO resources (resource_id, resource_type, resource_name,
                               account_id, region, state, created_at, first_seen,
                               last_seen, last_modified, tags, is_active)
        VALUES (?, 'ec2', ?, '123456789012', 'ap-south-1', ?, ?, ?, ?, ?, ?, 1)
        """,
        (rid, rid, state, OLD, OLD, OLD, OLD, tags),
    )
    conn.commit()


def _rule(rule_type):
    from alerts.rules import ALERT_RULES

    return next(r for r in ALERT_RULES if r["type"] == rule_type)


def _run(conn, rule_type):
    rule = _rule(rule_type)
    cur = conn.execute(rule["query"], rule["get_params"]())
    return {row["resource_id"] for row in cur.fetchall()}


def test_all_rule_queries_execute(db_conn):
    from alerts.rules import ALERT_RULES

    assert len(ALERT_RULES) == 22
    for rule in ALERT_RULES:
        # Raises ProgrammingError/OperationalError on binding/SQL problems.
        db_conn.execute(rule["query"], rule["get_params"]()).fetchall()


def test_ec2_long_running_fires_and_prod_exempt(db_conn):
    _insert_ec2(db_conn, "i-old", "running")
    _insert_ec2(db_conn, "i-prod", "running", tags='{"Environment": "prod"}')
    assert _run(db_conn, "ec2_long_running") == {"i-old"}


def test_ec2_stopped_too_long_fires(db_conn):
    _insert_ec2(db_conn, "i-stopped", "stopped")
    _insert_ec2(db_conn, "i-running", "running")
    assert _run(db_conn, "ec2_stopped_too_long") == {"i-stopped"}


def test_schema_triplication_identical():
    app_sql = _schema_sql_from_connection(PROJECT_ROOT / "app" / "db" / "connection.py")
    poller_sql = _schema_sql_from_connection(PROJECT_ROOT / "poller" / "db" / "connection.py")
    file_sql = (PROJECT_ROOT / "db" / "schema.sqlite.sql").read_text()
    assert app_sql == poller_sql == file_sql
