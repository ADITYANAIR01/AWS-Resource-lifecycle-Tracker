"""
Database cleanup jobs — data retention enforcement (SQLite).

Runs after every successful poll cycle. All queries are idempotent.
Age bounds are ISO cutoff parameters computed in Python (dialect-portable).

Retention policy:
  resource_snapshots  → full granularity for 7 days
                        1 row per resource per day for 7-90 days
                        deleted after 90 days
  raw_api_response    → nulled out after 48 hours (storage saving)
  alerts              → deleted after 1 year
  poller_runs         → deleted after 90 days
"""

import os
import sqlite3
from datetime import UTC, datetime, timedelta

from db.connection import db_path, get_connection, release_connection

# PEP 810: boto3 (heavy) only loads if a backup upload actually runs.
lazy import boto3

from utils.logger import get_logger

logger = get_logger("poller.utils.cleanup")


def _cutoff(**kwargs) -> str:
    return (datetime.now(UTC) - timedelta(**kwargs)).isoformat(timespec="seconds")


def run_cleanup() -> None:
    """Run all cleanup jobs. Errors are logged but never raised."""
    conn = get_connection()
    try:
        _cleanup_raw_api_responses(conn)
        _cleanup_old_snapshots(conn)
        _cleanup_old_alerts(conn)
        _cleanup_old_poller_runs(conn)
        _backup_sqlite(conn)
        logger.info("Cleanup jobs completed")
    except Exception as e:
        logger.error(f"Cleanup job error: {e}", exc_info=True)
    finally:
        release_connection(conn)


def _cleanup_raw_api_responses(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE resource_snapshots
            SET raw_api_response = NULL
            WHERE polled_at < ? AND raw_api_response IS NOT NULL
            """,
            (_cutoff(hours=48),),
        )
        count = cur.rowcount
        conn.commit()
    if count > 0:
        logger.info(f"Nulled raw_api_response on {count} snapshot row(s) older than 48h")


def _cleanup_old_snapshots(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM resource_snapshots WHERE polled_at < ?",
            (_cutoff(days=90),),
        )
        deleted_old = cur.rowcount

        cur.execute(
            """
            DELETE FROM resource_snapshots
            WHERE polled_at < ? AND polled_at >= ?
              AND id NOT IN (
                  SELECT MIN(id) FROM resource_snapshots
                  WHERE polled_at < ? AND polled_at >= ?
                  GROUP BY resource_id, resource_type, date(polled_at)
              )
            """,
            (_cutoff(days=7), _cutoff(days=90), _cutoff(days=7), _cutoff(days=90)),
        )
        deleted_thinned = cur.rowcount
        conn.commit()

    total = deleted_old + deleted_thinned
    if total > 0:
        logger.info(
            f"Snapshot cleanup: deleted {deleted_old} rows > 90 days, "
            f"thinned {deleted_thinned} rows in 7-90 day range"
        )


def _cleanup_old_alerts(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM alerts WHERE triggered_at < ?",
            (_cutoff(days=365),),
        )
        count = cur.rowcount
        conn.commit()
    if count > 0:
        logger.info(f"Deleted {count} alert(s) older than 1 year")


def _backup_sqlite(conn) -> None:
    """Daily online backup (replaces RDS PITR removed in the SQLite port).

    Uses sqlite3's online backup API into <db dir>/backups/, then uploads to
    s3://$S3_SNAPSHOT_BUCKET/backups/lifecycle-YYYY-MM-DD.db (one object per
    day; skipped if today's already exists). Keeps the newest 7 local files.
    No-op with a warning when the bucket env is unset. Never raises."""
    if os.environ.get("SQLITE_BACKUP_ENABLED", "true").lower() == "false":
        return
    bucket = os.environ.get("S3_SNAPSHOT_BUCKET", "")
    if not bucket:
        logger.warning("S3_SNAPSHOT_BUCKET not set — skipping SQLite backup upload")
        return
    try:
        db_file = db_path()
        backup_dir = os.path.join(os.path.dirname(os.path.abspath(db_file)), "backups")
        os.makedirs(backup_dir, exist_ok=True)
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        local_path = os.path.join(backup_dir, f"lifecycle-{day}.db")
        key = f"backups/lifecycle-{day}.db"

        s3 = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "ap-south-1"))
        try:
            s3.head_object(Bucket=bucket, Key=key)
            logger.info(f"SQLite backup for {day} already exists (s3://{bucket}/{key}) — skipping")
            return
        except Exception:
            pass  # not uploaded yet today

        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass
        dest = sqlite3.connect(local_path)
        try:
            conn.backup(dest)
        finally:
            dest.close()
        with open(local_path, "rb") as fh:
            s3.put_object(Bucket=bucket, Key=key, Body=fh.read())
        logger.info(f"SQLite backup uploaded to s3://{bucket}/{key}")

        # Prune local backups to the newest 7 files
        files = sorted(
            (os.path.join(backup_dir, f) for f in os.listdir(backup_dir) if f.endswith(".db")),
            key=os.path.getmtime, reverse=True,
        )
        for old in files[7:]:
            try:
                os.remove(old)
            except OSError:
                pass
    except Exception as e:
        logger.error(f"SQLite backup failed: {e}", exc_info=True)


def _cleanup_old_poller_runs(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM poller_runs WHERE started_at < ?",
            (_cutoff(days=90),),
        )
        count = cur.rowcount
        conn.commit()
    if count > 0:
        logger.info(f"Deleted {count} poller_run record(s) older than 90 days")
