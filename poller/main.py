"""
AWS Resource Lifecycle Tracker — Poller
Phase 8: Full poll cycle with static snapshot export to S3.
"""

import os
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
from alerts.evaluator import run_alert_evaluation
from collectors.cloudfront import CloudFrontCollector
from collectors.cloudwatch_alarms import CloudWatchAlarmCollector
from collectors.cost_explorer import ingest_cost_actuals
from collectors.dynamodb_tables import DynamoDBCollector
from collectors.ebs_snapshots import EBSSnapshotCollector
from collectors.ebs_volumes import EBSVolumeCollector
from collectors.ec2 import EC2Collector
from collectors.ecs import ECSCollector
from collectors.eks import EKSCollector
from collectors.elastic_ips import ElasticIPCollector
from collectors.iam_users import IAMUserCollector
from collectors.internet_gateways import InternetGatewayCollector
from collectors.kms_keys import KMSCollector
from collectors.lambda_functions import LambdaCollector
from collectors.load_balancers import LoadBalancerCollector
from collectors.nat_gateways import NatGatewayCollector
from collectors.rds_instances import RDSInstanceCollector
from collectors.rds_snapshots import RDSSnapshotCollector
from collectors.route_tables import RouteTableCollector
from collectors.s3 import S3Collector
from collectors.security_groups import SecurityGroupCollector
from collectors.sqs_queues import SQSCollector
from collectors.subnets import SubnetCollector
from collectors.vpc import VPCCollector
from collectors.vpc_endpoints import VPCEndpointCollector
from db.connection import close_pool, get_connection, init_pool, release_connection
from db.queries import (
    acquire_poll_lock,
    get_active_resource_ids,
    insert_or_update_resource,
    insert_resource_snapshots,
    soft_delete_resources,
    update_poller_run,
)
from export.generator import (
    _query_alerts,
    _query_overview,
    _query_poller,
    _query_resources,
    generate_snapshot,
)
from export.uploader import upload_snapshot
from notifier.sns import send_poller_failure
from utils.cleanup import run_cleanup
from utils.logger import get_logger

logger = get_logger("poller.main")

_shutdown = False

# =============================================================================
# Tiered Poll Cadences
# =============================================================================

# FAST (every cycle): ec2, ebs_volume, elastic_ip, security_group, load_balancer, nat_gateway, rds
_FAST_TYPES = {
    "ec2", "ebs_volume", "elastic_ip", "security_group",
    "load_balancer", "nat_gateway", "rds"
}

# STANDARD (every cycle): route_table, subnet, vpc, internet_gateway, vpc_endpoint
_STANDARD_TYPES = {
    "route_table", "subnet", "vpc", "internet_gateway", "vpc_endpoint"
}

# SLOW (once per day): s3, iam_user, cloudfront, ebs_snapshot, rds_snapshot, lambda,
#                     dynamodb, kms, sqs, ecs, eks, cloudwatch_alarm
_SLOW_TYPES = {
    "s3", "iam_user", "cloudfront", "ebs_snapshot", "rds_snapshot",
    "lambda", "dynamodb", "kms", "sqs", "ecs", "eks", "cloudwatch_alarm"
}


def _get_slow_interval_hours() -> float:
    """Read POLL_SLOW_INTERVAL_HOURS env var, default 24."""
    try:
        return float(os.environ.get("POLL_SLOW_INTERVAL_HOURS", "24"))
    except (ValueError, TypeError):
        return 24.0


def _should_include_slow(conn, current_run_id: int) -> bool:
    """
    Determine if slow collectors should run this cycle.

    Query the latest poller_runs row with id < current_run_id and status in
    (success, partial_failure) with started_at older than threshold.
    If no such row exists (first cycle), return True to collect everything.
    """
    threshold_hours = _get_slow_interval_hours()
    threshold_dt = datetime.now(UTC) - timedelta(hours=threshold_hours)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT started_at FROM poller_runs
            WHERE id < ? AND status IN ('success', 'partial_failure')
            ORDER BY started_at DESC LIMIT 1
            """,
            (current_run_id,)
        )
        row = cur.fetchone()

    if row is None:
        # First cycle - collect everything
        return True

    try:
        started_at_str = str(row[0]).replace("Z", "+00:00")
        started_at = datetime.fromisoformat(started_at_str)
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)
        return started_at < threshold_dt
    except Exception:
        # Fallback to True on any parse error
        return True


def _handle_signal(signum, frame):
    global _shutdown
    logger.info(f"Received signal {signum} — shutting down gracefully")
    _shutdown = True


def _get_aws_session():
    region = os.environ.get("AWS_REGION", "ap-south-1")
    return boto3.Session(region_name=region)


def _get_account_id(session) -> str:
    return session.client("sts").get_caller_identity()["Account"]


def _get_poll_interval() -> int:
    return int(os.environ.get("POLL_INTERVAL_MINUTES", "60")) * 60


def _collect_concurrency() -> int:
    """Read COLLECT_CONCURRENCY env var, default 5, clamp 1..20."""
    val = os.environ.get("COLLECT_CONCURRENCY", "5")
    try:
        val = int(val)
    except ValueError:
        return 5
    return max(1, min(20, val))


def _get_collectors(session, account_id: str, region: str, include_slow: bool = True) -> list:
    """Build list of collectors, optionally excluding slow types."""
    collectors = []

    # FAST types (every cycle)
    collectors.extend([
        EC2Collector(session, account_id, region),
        EBSVolumeCollector(session, account_id, region),
        ElasticIPCollector(session, account_id, region),
        SecurityGroupCollector(session, account_id, region),
        LoadBalancerCollector(session, account_id, region),
        NatGatewayCollector(session, account_id, region),
        RDSInstanceCollector(session, account_id, region),
    ])

    # STANDARD types (every cycle)
    collectors.extend([
        RouteTableCollector(session, account_id, region),
        SubnetCollector(session, account_id, region),
        VPCCollector(session, account_id, region),
        InternetGatewayCollector(session, account_id, region),
        VPCEndpointCollector(session, account_id, region),
    ])

    # SLOW types (once per day, conditional)
    if include_slow:
        collectors.extend([
            EBSSnapshotCollector(session, account_id, region),
            RDSSnapshotCollector(session, account_id, region),
            S3Collector(session, account_id, region),
            IAMUserCollector(session, account_id, region),
            CloudWatchAlarmCollector(session, account_id, region),
            ECSCollector(session, account_id, region),
            EKSCollector(session, account_id, region),
            CloudFrontCollector(session, account_id, region),
            LambdaCollector(session, account_id, region),
            DynamoDBCollector(session, account_id, region),
            KMSCollector(session, account_id, region),
            SQSCollector(session, account_id, region),
        ])

    return collectors


def _collect_only(collector) -> tuple[list[dict], str | None]:
    """
    Phase 1: Call collector.collect() in isolation.
    Returns (resources_list, error_str_or_None).
    No DB access; pure AWS API I/O.
    """
    try:
        resources = collector.collect()
        return (resources, None)
    except Exception as e:
        error_msg = f"[{collector.RESOURCE_TYPE}] {type(e).__name__}: {e}"
        return ([], error_msg)


def _persist_collected(conn, collector, resources: list[dict], pre_error: str | None) -> dict:
    """
    Phase 2: Persist collected resources to DB.
    Called on main thread with SQLite write lock.
    Must be called after _collect_only.
    Returns counts dict matching original _run_collector behavior.
    """
    counts = {
        "found": 0,
        "new": 0,
        "updated": 0,
        "deleted": 0,
        "errors": [],
    }
    resource_type = collector.RESOURCE_TYPE

    # If there was a pre-collect error, return error counts immediately
    # with found=0, preserving the guard semantics (no deletion)
    if pre_error:
        counts["errors"].append(pre_error)
        return counts

    # Deletion detection must be scoped to the account+region this collector
    # actually polls. Global services (listed account-wide in one call) are
    # unscoped by region; everything else is scoped — otherwise switching
    # regions mass-soft-deletes the previous region (proven live).
    _GLOBAL_TYPES = {"s3", "iam_user", "cloudfront"}
    scope_region = None if resource_type in _GLOBAL_TYPES else getattr(collector, "region", None)
    scope_account = getattr(collector, "account_id", None)

    try:
        # db_active_ids must be fetched inside persist (main thread) to keep SQLite single-writer
        db_active_ids = get_active_resource_ids(
            conn, resource_type, region=scope_region, account_id=scope_account
        )
        counts["found"] = len(resources)
        # Empty-collect guard: if AWS returns nothing while the DB still has
        # active records, a collector error (e.g. auth/permission failure)
        # must not be mistaken for "everything was deleted" — abort before any
        # soft-delete. If the DB is also empty, an empty result is legitimate.
        if not resources and db_active_ids:
            error_msg = (
                f"[{resource_type}] collector returned 0 resources but "
                f"{len(db_active_ids)} active DB records exist — aborting "
                f"to avoid mass soft-delete"
            )
            logger.error(error_msg)
            counts["errors"].append(error_msg)
            return counts
        aws_returned_ids = set()

        for resource in resources:
            resource_id = resource["resource_id"]
            aws_returned_ids.add(resource_id)

            result = insert_or_update_resource(conn, resource)
            if result == "inserted":
                counts["new"] += 1
                logger.info(
                    f"New {resource_type}: "
                    f"{resource.get('resource_name', resource_id)}"
                )
            else:
                counts["updated"] += 1

        # One executemany for all snapshots of this collector (was one
        # INSERT + commit per resource).
        insert_resource_snapshots(conn, resources)

        disappeared_ids = db_active_ids - aws_returned_ids
        if disappeared_ids:
            counts["deleted"] = soft_delete_resources(
                conn, resource_type, list(disappeared_ids),
                region=scope_region, account_id=scope_account,
            )

    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        error_msg = f"[{resource_type}] {type(e).__name__}: {e}"
        logger.error(f"Collector failed: {error_msg}", exc_info=True)
        counts["errors"].append(error_msg)

    return counts


def _run_collector(collector, conn) -> dict:
    """
    Compatibility wrapper: runs collection and persistence in sequence.
    Preserves exact external behaviour/signature for compatibility
    (other code/tests call _run_collector(collector, conn) -> counts dict).
    """
    resources, err = _collect_only(collector)
    return _persist_collected(conn, collector, resources, err)


def _run_export(conn) -> None:
    """
    Generate static HTML snapshot and upload to S3.
    Runs after every successful or partial poll cycle.
    Never raises — export failure must not affect the poll result.
    """
    bucket = os.environ.get("S3_SNAPSHOT_BUCKET", "")
    if not bucket:
        logger.debug("S3_SNAPSHOT_BUCKET not set — skipping snapshot export")
        return

    try:
        logger.info("Generating static snapshot")
        pages = generate_snapshot(conn)

        if not pages:
            logger.warning("Snapshot generation produced no pages — skipping upload")
            return

        # Build the data bundle for JSON export
        snapshot_data = {
            "overview": _query_overview(conn),
            "resources": _query_resources(conn),
            "alerts": _query_alerts(conn),
            "poller": _query_poller(conn),
        }

        success = upload_snapshot(pages, snapshot_data)
        if success:
            logger.info("Static snapshot export complete")
        else:
            logger.warning("Static snapshot export completed with errors")

    except Exception as e:
        logger.error(f"Snapshot export failed: {e}", exc_info=True)


def run_poll_cycle(session, account_id: str, region: str) -> None:
    conn = get_connection()
    run_id = None

    try:
        # Atomic: acquire_poll_lock inserts the running row in the same
        # IMMEDIATE transaction it checks for an existing run.
        run_id = acquire_poll_lock(conn)
        if run_id is None:
            return
        logger.info(f"Poll cycle started — run_id={run_id}")

        # Determine slow collector cadence BEFORE building collector list
        include_slow = _should_include_slow(conn, run_id)
        if include_slow:
            logger.info("Including slow collectors this cycle")
        else:
            logger.info("Skipping slow collectors this cycle (not yet time)")

        total_found = 0
        total_new = 0
        total_updated = 0
        total_deleted = 0
        all_errors = []

        collectors = _get_collectors(session, account_id, region, include_slow=include_slow)
        collect_concurrency = _collect_concurrency()

        # Phase 1: Parallel AWS collection
        collected_results: list[tuple[Any, list[dict], str | None, float]] = []

        with ThreadPoolExecutor(max_workers=collect_concurrency) as executor:
            # Submit all collectors for parallel collection
            future_to_collector = {}
            for collector in collectors:
                logger.info(f"Running collector: {collector.RESOURCE_TYPE}")
                start_time = time.time()
                future = executor.submit(_collect_only, collector)
                future_to_collector[future] = (collector, start_time)

            # Gather results as they complete
            for future in as_completed(future_to_collector):
                collector, submit_time = future_to_collector[future]
                try:
                    resources, err = future.result()
                    elapsed = time.time() - submit_time
                    logger.debug(f"Collector {collector.RESOURCE_TYPE} collect completed in {elapsed:.2f}s")
                    collected_results.append((collector, resources, err, elapsed))
                except Exception as e:
                    # Defensive: unexpected future exception
                    elapsed = time.time() - submit_time
                    err = f"[{collector.RESOURCE_TYPE}] Unexpected: {type(e).__name__}: {e}"
                    all_errors.append(err)
                    collected_results.append((collector, [], err, elapsed))

        # Sort collected results back to original collector order for sequential persistence
        collector_order = {id(c): i for i, c in enumerate(collectors)}
        collected_results.sort(key=lambda x: collector_order[id(x[0])])

        # Phase 2: Sequential persistence (single-writer SQLite constraint)
        for collector, resources, err, elapsed in collected_results:
            # Log collect duration at info level similar to existing style
            if err:
                logger.info(f"Collector {collector.RESOURCE_TYPE} failed after {elapsed:.2f}s: {err}")
            else:
                logger.info(f"Collector {collector.RESOURCE_TYPE} collected in {elapsed:.2f}s")

            counts = _persist_collected(conn, collector, resources, err)
            total_found += counts["found"]
            total_new += counts["new"]
            total_updated += counts["updated"]
            total_deleted += counts["deleted"]
            all_errors += counts["errors"]

        collectors_count = len(collectors)
        if len(all_errors) == 0:
            status = "success"
        elif len(all_errors) < collectors_count:
            status = "partial_failure"
        else:
            status = "failed"

        error_log = "\n".join(all_errors) if all_errors else None

        # Cost Explorer actuals (best-effort, never fails the cycle)
        try:
            ingest_cost_actuals(conn, session, region)
        except Exception as ce_err:
            logger.warning(f"Cost Explorer ingestion failed: {ce_err}")

        # Alert evaluation
        alert_counts = {"triggered": 0, "resolved": 0}
        if status in ("success", "partial_failure"):
            alert_counts = run_alert_evaluation(conn)

            # Policy hook (best-effort, never fails the cycle)
            try:
                from policy import run_policies
                run_policies(conn, session, account_id, region)
            except ImportError:
                logger.warning("Policy module not found — skipping policy hook")
            except Exception as policy_err:
                logger.warning(f"Policy hook failed: {policy_err}")

        update_poller_run(
            conn,
            run_id=run_id,
            status=status,
            resources_found=total_found,
            resources_new=total_new,
            resources_updated=total_updated,
            resources_deleted=total_deleted,
            alerts_triggered=alert_counts["triggered"],
            alerts_resolved=alert_counts["resolved"],
            error_log=error_log,
        )

        logger.info(
            f"Poll cycle complete — run_id={run_id} status={status} "
            f"found={total_found} new={total_new} updated={total_updated} "
            f"deleted={total_deleted} alerts_triggered={alert_counts['triggered']} "
            f"alerts_resolved={alert_counts['resolved']}"
        )

        if all_errors:
            logger.warning("Collector errors:\n" + "\n".join(all_errors))
            send_poller_failure(status, "\n".join(all_errors))

        # Cleanup + snapshot export after successful or partial poll
        if status in ("success", "partial_failure"):
            run_cleanup()
            _run_export(conn)

    except Exception as e:
        logger.error(f"Unexpected error in poll cycle: {e}", exc_info=True)
        if run_id is not None:
            try:
                update_poller_run(
                    conn,
                    run_id=run_id,
                    status="failed",
                    error_log=f"Unexpected error: {type(e).__name__}: {e}",
                )
            except Exception:
                pass

    finally:
        release_connection(conn)


def main() -> None:
    logger.info("=" * 60)
    logger.info("AWS Resource Lifecycle Tracker — Poller starting")
    logger.info("=" * 60)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        init_pool()
    except Exception as e:
        logger.error(f"Fatal: could not initialise DB pool: {e}")
        sys.exit(1)

    region = os.environ.get("AWS_REGION", "ap-south-1")
    backoff_sleeps = [2, 4, 8, 16, 32]
    session = None
    account_id = None
    for attempt in range(1, 6):
        if _shutdown:
            logger.info("Shutdown requested during AWS session setup — exiting")
            sys.exit(1)
        try:
            session = _get_aws_session()
            account_id = _get_account_id(session)
            logger.info(f"AWS session ready — account={account_id} region={region}")
            break
        except Exception as e:
            if attempt == 5:
                logger.error(f"Could not establish AWS session after 5 attempts: {e}")
                sys.exit(1)
            sleep_for = backoff_sleeps[attempt - 1]
            logger.warning(
                f"AWS session attempt {attempt}/5 failed: {e} — retrying in {sleep_for}s"
            )
            deadline = time.time() + sleep_for
            while not _shutdown and time.time() < deadline:
                time.sleep(min(0.5, deadline - time.time()))

    poll_interval = _get_poll_interval()
    bucket = os.environ.get("S3_SNAPSHOT_BUCKET", "not set")
    logger.info(f"Poll interval: {poll_interval // 60} minutes")
    logger.info(f"Snapshot bucket: {bucket}")

    while not _shutdown:
        try:
            run_poll_cycle(session, account_id, region)
        except Exception as e:
            logger.error(f"Unexpected error outside poll cycle: {e}", exc_info=True)

        logger.info(f"Sleeping {poll_interval // 60} minutes until next poll")

        for _ in range(poll_interval):
            if _shutdown:
                break
            time.sleep(1)

    logger.info("Poller shutting down")
    close_pool()
    logger.info("Poller stopped cleanly")


if __name__ == "__main__":
    main()