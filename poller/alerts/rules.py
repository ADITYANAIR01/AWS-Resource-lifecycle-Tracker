"""
Alert rule definitions.

Each rule is a dict:
    type        → unique string key (used for deduplication in DB)
    severity    → 'info' | 'warning' | 'critical'
    query       → SQL that returns (resource_id, resource_type,
                  resource_name, account_id, region) for matching resources
    get_params  → callable returning tuple of query params (reads from os.environ)
    message_fn  → callable(row) returning the alert message string

All thresholds read from environment variables with safe defaults.
Changing thresholds requires only a .env update — no code change.

Clock + casing contract (audited — do not "simplify"):
  - last_modified moves ONLY on state change (see insert_or_update_resource
    CASE). The four last_modified age rules below (ec2_stopped_too_long,
    ebs_unattached, rds_stopped_too_long, cloudwatch_alarm_stale) therefore
    measure time-in-state, immune to tag/cost drift. Never rewrite them to
    last_seen or unconditional NOW().
  - iam_user_inactive measures last_activity_at (real IAM activity clock
    written by the IAM collector, migration 001). Rows with NULL activity
    are SUPPRESSED (IS NOT NULL guard) — unknown activity must not alert.
  - State casing: collectors normalise before storing, rules match exactly.
    Lowercase family: ec2 running/stopped, ebs_volume available, rds
    stopped, elastic_ip associated/unassociated, security_group in-use/unused.
    Uppercase family (collector applies .upper(), rules use UPPERCASE):
    cloudwatch_alarm INSUFFICIENT_DATA (raw StateValue), eks CREATING/PENDING
    (collector uppercases describe_cluster status; AWS emits CREATING while
    provisioning, so the rule matches CREATING and PENDING), ecs counts-based
    (no state match).
    Keep rule literals in sync with collector normalisation.
  - Age thresholds are bound as ISO cutoff parameters (`field < ?`,
    computed by _cutoff_days/_cutoff_minutes) — portable across dialects,
    never interpolated into SQL text.
"""

import os
import re
from datetime import UTC, datetime, timedelta


def _days(env_var: str, default: int) -> int:
    """Read a threshold from env, return default if not set or invalid."""
    try:
        return int(os.environ.get(env_var, default))
    except ValueError:
        return default


def _minutes(env_var: str, default: int) -> int:
    """Read a minute threshold from env, return default if invalid."""
    try:
        return int(os.environ.get(env_var, default))
    except ValueError:
        return default


def _cutoff_days(env_var: str, default: int) -> str:
    """ISO-8601 UTC cutoff N days ago — bound as a query parameter so rule
    SQL stays dialect-portable (SQLite): `created_at < ?`."""
    return (datetime.now(UTC) - timedelta(days=_days(env_var, default))).isoformat(timespec="seconds")


def _cutoff_minutes(env_var: str, default: int) -> str:
    return (datetime.now(UTC) - timedelta(minutes=_minutes(env_var, default))).isoformat(timespec="seconds")


def _required_tags() -> list:
    """Read required tag keys from env."""
    raw = os.environ.get("REQUIRED_TAGS", "Owner,Project,Environment")
    return [t.strip() for t in raw.split(",") if t.strip()]


_ENV_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _load_exempt_environments() -> list:
    """
    Parse ALERT_EXEMPT_ENVIRONMENTS into a validated list of environment
    values. Comma-separated, default "prod". Values that fail the
    ^[A-Za-z0-9_-]+$ check are dropped so they can never reach the query.
    The values are bound as query parameters (see _exemption_sql_and_params)
    — nothing from this env var is interpolated into SQL text.
    """
    raw = os.environ.get("ALERT_EXEMPT_ENVIRONMENTS", "prod")
    envs = []
    for value in raw.split(","):
        value = value.strip()
        if value and _ENV_NAME_RE.match(value):
            envs.append(value)
    return envs


def _exemption_sql_and_params() -> tuple:
    """
    Build the long-running-resource exemption fragment plus its bound params.

    Policy: long-running resources tagged with an exempt environment (default
    "prod", overridable via ALERT_EXEMPT_ENVIRONMENTS) are excluded from the
    ec2_long_running / nat_gateway_active_too_long /
    load_balancer_active_too_long age rules — production workloads are
    expected to run continuously. Stopped-resource rules
    (ec2_stopped_too_long / rds_stopped_too_long) are deliberately NOT
    exempted: stopped prod resources still waste money.

    Tag keys are matched case-sensitively as AWS returns them, checking the
    two common variants '$.Environment' and '$.environment'.
    Returns (sql_fragment, extra_params). When no valid environments are
    configured the fragment is a no-op ("AND 1=1") with no params.
    """
    envs = _load_exempt_environments()
    if not envs:
        return "AND 1=1", ()
    placeholders = ", ".join("?" for _ in envs)
    fragment = (
        "AND NOT ("
        f"COALESCE(json_extract(tags, '$.Environment'), '') IN ({placeholders})"
        f" OR COALESCE(json_extract(tags, '$.environment'), '') IN ({placeholders})"
        ")"
    )
    return fragment, (*envs, *envs)


# Exemption condition + bound params for the long-running age rules.
# Built once at import — the poller loads env before importing rules.
EXEMPT_ENV_CONDITION, EXEMPT_ENV_PARAMS = _exemption_sql_and_params()


# =============================================================================
# All alert rules
# =============================================================================

ALERT_RULES = [
    # -------------------------------------------------------------------------
    # Age-based
    # -------------------------------------------------------------------------
    {
        "type": "ec2_long_running",
        "severity": "warning",
        "query": (
            """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'ec2'
              AND state         = 'running'
              AND is_active     = 1
              AND created_at    < ?
            """
            + EXEMPT_ENV_CONDITION
        ),
        "get_params": lambda: (_cutoff_days("ALERT_EC2_RUNNING_DAYS", 30), *EXEMPT_ENV_PARAMS),
        "message_fn": lambda row: (
            f"EC2 instance {row['resource_name']} has been running for more than "
            f"{_days('ALERT_EC2_RUNNING_DAYS', 30)} days. "
            f"Verify this is intentional."
        ),
    },
    {
        "type": "ec2_stopped_too_long",
        "severity": "info",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'ec2'
              AND state         = 'stopped'
              AND is_active     = 1
              AND last_modified < ?
        """,
        "get_params": lambda: (_cutoff_days("ALERT_EC2_STOPPED_DAYS", 7),),
        "message_fn": lambda row: (
            f"EC2 instance {row['resource_name']} has been stopped for more than "
            f"{_days('ALERT_EC2_STOPPED_DAYS', 7)} days. "
            f"EBS volumes are still incurring charges. Consider terminating if unused."
        ),
    },
    {
        "type": "ec2_idle_14d",
        "severity": "warning",
        # Finding recorded by the EC2 collector in resources.tags._idle_14d
        # (~14 days of near-zero CPU). Only running instances are tagged;
        # stopped instances have no CloudWatch metrics.
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'ec2'
              AND state         = 'running'
              AND is_active     = 1
              AND COALESCE(json_extract(tags, '$._idle_14d'), '') = 'true'
        """,
        "get_params": lambda: (),
        "message_fn": lambda row: (
            f"EC2 instance {row['resource_name']} has shown near-zero CPU "
            f"(Average < 2% and Maximum < 10%) for ~14 days. "
            f"If it is not needed, stop or terminate it to stop compute charges."
        ),
    },
    {
        "type": "ebs_unattached",
        "severity": "warning",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'ebs_volume'
              AND state         = 'available'
              AND is_active     = 1
              AND last_modified < ?
        """,
        "get_params": lambda: (_cutoff_days("ALERT_EBS_UNATTACHED_DAYS", 7),),
        "message_fn": lambda row: (
            f"EBS volume {row['resource_name']} has been unattached for more than "
            f"{_days('ALERT_EBS_UNATTACHED_DAYS', 7)} days. "
            f"You are being billed for storage with no attached instance."
        ),
    },
    {
        "type": "ebs_snapshot_old",
        "severity": "info",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'ebs_snapshot'
              AND is_active     = 1
              AND created_at    < ?
        """,
        "get_params": lambda: (_cutoff_days("ALERT_EBS_SNAPSHOT_AGE_DAYS", 60),),
        "message_fn": lambda row: (
            f"EBS snapshot {row['resource_name']} is more than "
            f"{_days('ALERT_EBS_SNAPSHOT_AGE_DAYS', 60)} days old. "
            f"Review if this snapshot is still needed."
        ),
    },
    {
        "type": "rds_stopped_too_long",
        "severity": "critical",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'rds'
              AND state         = 'stopped'
              AND is_active     = 1
              AND last_modified < ?
        """,
        "get_params": lambda: (_cutoff_days("ALERT_RDS_STOPPED_DAYS", 7),),
        "message_fn": lambda row: (
            f"RDS instance {row['resource_name']} has been stopped for more than "
            f"{_days('ALERT_RDS_STOPPED_DAYS', 7)} days. "
            f"AWS will automatically restart it after 7 days and resume billing."
        ),
    },
    {
        "type": "rds_snapshot_old",
        "severity": "info",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'rds_snapshot'
              AND is_active     = 1
              AND created_at    < ?
        """,
        "get_params": lambda: (_cutoff_days("ALERT_RDS_SNAPSHOT_AGE_DAYS", 30),),
        "message_fn": lambda row: (
            f"RDS snapshot {row['resource_name']} is more than "
            f"{_days('ALERT_RDS_SNAPSHOT_AGE_DAYS', 30)} days old. "
            f"Review if this snapshot is still needed."
        ),
    },
    {
        "type": "iam_user_inactive",
        "severity": "warning",
        # Measures the real activity clock (migration 001,
        # resources.last_activity_at, written by the IAM collector from
        # console login / access-key last-used), NOT the row's last_modified.
        # NULL-suppress: users with no observed activity never match, so
        # backfill gaps and never-logged-in service accounts don't alert.
        # Age bound via an ISO cutoff parameter (see _cutoff_days).
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'iam_user'
              AND is_active     = 1
              AND last_activity_at IS NOT NULL
              AND last_activity_at < ?
        """,
        "get_params": lambda: (_cutoff_days("ALERT_IAM_INACTIVE_DAYS", 90),),
        "message_fn": lambda row: (
            f"IAM user {row['resource_name']} has had no activity for more than "
            f"{_days('ALERT_IAM_INACTIVE_DAYS', 90)} days. "
            f"Inactive users with active access keys are a security risk."
        ),
    },
    {
        "type": "cloudwatch_alarm_stale",
        "severity": "info",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'cloudwatch_alarm'
              AND state         = 'INSUFFICIENT_DATA'
              AND is_active     = 1
              AND last_modified < ?
        """,
        "get_params": lambda: (_cutoff_days("ALERT_CW_ALARM_STALE_DAYS", 7),),
        "message_fn": lambda row: (
            f"CloudWatch alarm {row['resource_name']} has been in "
            f"INSUFFICIENT_DATA state for more than "
            f"{_days('ALERT_CW_ALARM_STALE_DAYS', 7)} days. "
            f"The metric it monitors may no longer exist."
        ),
    },
    # -------------------------------------------------------------------------
    # State-based
    # -------------------------------------------------------------------------
    {
        "type": "elastic_ip_unassociated",
        "severity": "critical",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'elastic_ip'
              AND state         = 'unassociated'
              AND is_active     = 1
        """,
        "get_params": lambda: (),
        "message_fn": lambda row: (
            f"Elastic IP {row['resource_name']} is unassociated. "
            f"AWS charges $0.005/hr for unassociated Elastic IPs. "
            f"Associate it or release it to stop charges."
        ),
    },
    {
        "type": "security_group_unused",
        "severity": "info",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'security_group'
              AND state         = 'unused'
              AND is_active     = 1
        """,
        "get_params": lambda: (),
        "message_fn": lambda row: (
            f"Security group {row['resource_name']} is not attached to any "
            f"resource. Unused security groups clutter your environment "
            f"and make auditing harder."
        ),
    },
    {
        "type": "ecs_service_unhealthy",
        "severity": "warning",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region,
                   CAST(COALESCE(json_extract(tags, '$._desired_count'), 0) AS INTEGER) AS desired_count,
                   CAST(COALESCE(json_extract(tags, '$._running_count'), 0) AS INTEGER) AS running_count
            FROM resources
            WHERE resource_type = 'ecs'
              AND is_active     = 1
              AND CAST(COALESCE(json_extract(tags, '$._desired_count'), 0) AS INTEGER)
                  <> CAST(COALESCE(json_extract(tags, '$._running_count'), 0) AS INTEGER)
              AND COALESCE(last_modified, first_seen)
                  < ?
        """,
        "get_params": lambda: (_cutoff_minutes("ALERT_ECS_UNHEALTHY_MINS", 10),),
        "message_fn": lambda row: (
            f"ECS service {row['resource_name']} has desired count "
            f"{row.get('desired_count', 0)} but running count "
            f"{row.get('running_count', 0)} for more than "
            f"{_minutes('ALERT_ECS_UNHEALTHY_MINS', 10)} minutes. "
            f"Investigate task failures or capacity."
        ),
    },
    {
        "type": "eks_cluster_pending",
        "severity": "warning",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'eks'
              AND state         IN ('CREATING','PENDING')
              AND is_active     = 1
              AND COALESCE(created_at, first_seen)
                  < ?
        """,
        "get_params": lambda: (_cutoff_minutes("ALERT_EKS_PENDING_MINS", 30),),
        "message_fn": lambda row: (
            f"EKS cluster {row['resource_name']} has remained in CREATING/PENDING state for "
            f"more than {_minutes('ALERT_EKS_PENDING_MINS', 30)} minutes. "
            f"Check control plane and nodegroup provisioning."
        ),
    },
    {
        "type": "cloudfront_disabled",
        "severity": "info",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'cloudfront'
              AND is_active     = 1
              AND COALESCE(json_extract(tags, '$._enabled'), 'true') = 'false'
        """,
        "get_params": lambda: (),
        "message_fn": lambda row: (
            f"CloudFront distribution {row['resource_name']} is disabled. "
            f"Confirm this is intentional to avoid stale CDN endpoints."
        ),
    },
    {
        "type": "nat_gateway_active_too_long",
        "severity": "warning",
        "query": (
            """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'nat_gateway'
              AND state         = 'available'
              AND is_active     = 1
              AND created_at    < ?
            """
            + EXEMPT_ENV_CONDITION
        ),
        "get_params": lambda: (_cutoff_days("ALERT_NAT_GATEWAY_DAYS", 30), *EXEMPT_ENV_PARAMS),
        "message_fn": lambda row: (
            f"NAT Gateway {row['resource_name'] or row['resource_id']} has been available for more than "
            f"{_days('ALERT_NAT_GATEWAY_DAYS', 30)} days. "
            f"NAT Gateways incur high hourly charges even when idle."
        ),
    },
    {
        "type": "load_balancer_active_too_long",
        "severity": "warning",
        "query": (
            """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'load_balancer'
              AND state         = 'active'
              AND is_active     = 1
              AND created_at    < ?
            """
            + EXEMPT_ENV_CONDITION
        ),
        "get_params": lambda: (_cutoff_days("ALERT_LOAD_BALANCER_DAYS", 30), *EXEMPT_ENV_PARAMS),
        "message_fn": lambda row: (
            f"Load Balancer {row['resource_name'] or row['resource_id']} has been active for more than "
            f"{_days('ALERT_LOAD_BALANCER_DAYS', 30)} days. "
            f"Verify if it is still routing traffic."
        ),
    },
    # -------------------------------------------------------------------------
    # Findings (v2): security posture recorded by collectors in
    # resources.is_public / .encrypted / .key_age_days
    # -------------------------------------------------------------------------
    {
        "type": "public_s3_bucket",
        "severity": "critical",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 's3'
              AND is_active     = 1
              AND is_public     = 1
        """,
        "get_params": lambda: (),
        "message_fn": lambda row: (
            f"S3 bucket {row['resource_name']} is publicly accessible via ACL "
            f"(AllUsers/AuthenticatedUsers grant). Review bucket policy and ACLs."
        ),
    },
    {
        "type": "security_group_sensitive_ports_open",
        "severity": "warning",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'security_group'
              AND is_active     = 1
              AND (
                    (',' || COALESCE(json_extract(tags, '$._world_open_ports'), '') || ',') LIKE '%,22,%'
                 OR (',' || COALESCE(json_extract(tags, '$._world_open_ports'), '') || ',') LIKE '%,3389,%'
                 OR (',' || COALESCE(json_extract(tags, '$._world_open_ports'), '') || ',') LIKE '%,3306,%'
                 OR (',' || COALESCE(json_extract(tags, '$._world_open_ports'), '') || ',') LIKE '%,5432,%'
                 OR (',' || COALESCE(json_extract(tags, '$._world_open_ports'), '') || ',') LIKE '%,6379,%'
                 OR (',' || COALESCE(json_extract(tags, '$._world_open_ports'), '') || ',') LIKE '%,27017,%'
                 OR (',' || COALESCE(json_extract(tags, '$._world_open_ports'), '') || ',') LIKE '%,445,%'
                 OR (',' || COALESCE(json_extract(tags, '$._world_open_ports'), '') || ',') LIKE '%,21,%'
                 OR (',' || COALESCE(json_extract(tags, '$._world_open_ports'), '') || ',') LIKE '%,502,%'
                 OR (',' || COALESCE(json_extract(tags, '$._world_open_ports'), '') || ',') LIKE '%,all,%'
              )
        """,
        "get_params": lambda: (),
        "message_fn": lambda row: (
            f"Security group {row['resource_name']} exposes a sensitive port "
            f"to the internet (0.0.0.0/0). Restrict ingress to known sources."
        ),
    },
    {
        "type": "unencrypted_ebs_volume",
        "severity": "info",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'ebs_volume'
              AND is_active     = 1
              AND encrypted     = 0
        """,
        "get_params": lambda: (),
        "message_fn": lambda row: (
            f"EBS volume {row['resource_name']} is not encrypted. "
            f"Encrypt volumes containing sensitive data, or snapshot-and-copy to an encrypted volume."
        ),
    },
    {
        "type": "unencrypted_rds_instance",
        "severity": "warning",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'rds'
              AND is_active     = 1
              AND encrypted     = 0
        """,
        "get_params": lambda: (),
        "message_fn": lambda row: (
            f"RDS instance {row['resource_name']} does not have storage encryption enabled. "
            f"New encrypted copies can be made via snapshot restore."
        ),
    },
    {
        "type": "iam_access_key_old",
        "severity": "warning",
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'iam_user'
              AND is_active     = 1
              AND key_age_days  > ?
        """,
        "get_params": lambda: (_days("ALERT_IAM_KEY_AGE_DAYS", 90),),
        "message_fn": lambda row: (
            f"IAM user {row['resource_name']} has an access key older than "
            f"{_days('ALERT_IAM_KEY_AGE_DAYS', 90)} days. Rotate long-lived keys."
        ),
    },
    {
        "type": "iam_user_no_mfa",
        "severity": "warning",
        # Finding recorded by the IAM collector in resources.tags._mfa_enabled:
        # "true"/"false" for users with a console password, "n/a" without one.
        # Only password-bearing users without MFA match.
        "query": """
            SELECT resource_id, resource_type, resource_name,
                   account_id, region
            FROM resources
            WHERE resource_type = 'iam_user'
              AND is_active     = 1
              AND json_extract(tags, '$._mfa_enabled') = 'false'
        """,
        "get_params": lambda: (),
        "message_fn": lambda row: (
            f"IAM user {row['resource_name']} has a console password but no "
            f"MFA device registered. Enable MFA (or remove the console "
            f"password if not needed) to protect against credential theft."
        ),
    },
    # -------------------------------------------------------------------------
    # Tag-based — checked per required tag key
    # These are built dynamically in the evaluator since the required tag
    # list is configurable and can have any number of keys
    # -------------------------------------------------------------------------
    # See evaluator.py — _evaluate_tag_rules() handles these separately
]
