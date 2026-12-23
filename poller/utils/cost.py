"""
Cost estimation for AWS resources.

All estimates are MONTHLY RUN-RATE approximations (rate x 730h for hourly
services) based on ap-south-1 (Mumbai) on-demand pricing.
These are APPROXIMATIONS only — they do not reflect:
  - Reserved Instances or Savings Plans
  - Spot pricing
  - Data transfer costs
  - Free tier credits

Always check AWS Cost Explorer for actual billing.
S3 cost estimation is not available in v1 — requires Storage Lens.
"""

from datetime import UTC, datetime
from decimal import Decimal

from utils.logger import get_logger

logger = get_logger("poller.utils.cost")

# ---------------------------------------------------------------------------
# EC2 on-demand hourly rates — ap-south-1 (USD)
# ---------------------------------------------------------------------------
EC2_HOURLY_RATES = {
    "t2.nano": Decimal("0.0058"),
    "t2.micro": Decimal("0.0116"),
    "t2.small": Decimal("0.0232"),
    "t2.medium": Decimal("0.0464"),
    "t2.large": Decimal("0.0928"),
    "t2.xlarge": Decimal("0.1856"),
    "t2.2xlarge": Decimal("0.3712"),
    "t3.nano": Decimal("0.0052"),
    "t3.micro": Decimal("0.0104"),
    "t3.small": Decimal("0.0208"),
    "t3.medium": Decimal("0.0416"),
    "t3.large": Decimal("0.0832"),
    "t3.xlarge": Decimal("0.1664"),
    "t3.2xlarge": Decimal("0.3328"),
    "t3a.nano": Decimal("0.0047"),
    "t3a.micro": Decimal("0.0094"),
    "t3a.small": Decimal("0.0188"),
    "t3a.medium": Decimal("0.0376"),
    "t3a.large": Decimal("0.0752"),
    "m5.large": Decimal("0.0960"),
    "m5.xlarge": Decimal("0.1920"),
    "m5.2xlarge": Decimal("0.3840"),
    "m5.4xlarge": Decimal("0.7680"),
    "m6i.large": Decimal("0.1010"),
    "m6i.xlarge": Decimal("0.2020"),
    "m6i.2xlarge": Decimal("0.4040"),
    "c5.large": Decimal("0.0850"),
    "c5.xlarge": Decimal("0.1700"),
    "c5.2xlarge": Decimal("0.3400"),
    "c5.4xlarge": Decimal("0.6800"),
    "c6i.large": Decimal("0.0890"),
    "c6i.xlarge": Decimal("0.1780"),
    "r5.large": Decimal("0.1260"),
    "r5.xlarge": Decimal("0.2520"),
    "r5.2xlarge": Decimal("0.5040"),
    "r6i.large": Decimal("0.1320"),
    "r6i.xlarge": Decimal("0.2640"),
}

# ---------------------------------------------------------------------------
# RDS on-demand hourly rates — ap-south-1 (USD)
# ---------------------------------------------------------------------------
RDS_HOURLY_RATES = {
    "db.t3.micro": Decimal("0.017"),
    "db.t3.small": Decimal("0.034"),
    "db.t3.medium": Decimal("0.068"),
    "db.t3.large": Decimal("0.136"),
    "db.t3.xlarge": Decimal("0.272"),
    "db.t3.2xlarge": Decimal("0.544"),
    "db.t4g.micro": Decimal("0.016"),
    "db.t4g.small": Decimal("0.032"),
    "db.t4g.medium": Decimal("0.064"),
    "db.t4g.large": Decimal("0.128"),
    "db.m5.large": Decimal("0.171"),
    "db.m5.xlarge": Decimal("0.342"),
    "db.m5.2xlarge": Decimal("0.684"),
    "db.m5.4xlarge": Decimal("1.368"),
    "db.m6g.large": Decimal("0.156"),
    "db.m6g.xlarge": Decimal("0.312"),
    "db.r5.large": Decimal("0.240"),
    "db.r5.xlarge": Decimal("0.480"),
    "db.r5.2xlarge": Decimal("0.960"),
    "db.r6g.large": Decimal("0.216"),
    "db.r6g.xlarge": Decimal("0.432"),
}

# ---------------------------------------------------------------------------
# EBS monthly rates per GB — ap-south-1 (USD)
# ---------------------------------------------------------------------------
EBS_MONTHLY_RATE_PER_GB = {
    "gp2": Decimal("0.10"),
    "gp3": Decimal("0.08"),
    "io1": Decimal("0.125"),
    "io2": Decimal("0.125"),
    "st1": Decimal("0.045"),
    "sc1": Decimal("0.025"),
    "standard": Decimal("0.05"),
}

EBS_SNAPSHOT_RATE_PER_GB = Decimal("0.05")
ELASTIC_IP_HOURLY_RATE = Decimal("0.005")
FARGATE_VCPU_HOURLY_RATE = Decimal("0.04676")
FARGATE_GB_HOURLY_RATE = Decimal("0.00520")
EKS_CLUSTER_HOURLY_RATE = Decimal("0.10")
ALB_HOURLY_RATE = Decimal("0.0270")
NLB_HOURLY_RATE = Decimal("0.0250")
GLB_HOURLY_RATE = Decimal("0.0125")
NAT_GATEWAY_HOURLY_RATE = Decimal("0.0500")
VPC_ENDPOINT_INTERFACE_HOURLY_RATE = Decimal("0.0100")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _hours_since(dt: datetime) -> Decimal:
    """Hours elapsed since a datetime. Returns 0 if dt is None."""
    if dt is None:
        return Decimal("0")
    now = datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    elapsed = now - dt
    return Decimal(str(round(max(elapsed.total_seconds() / 3600, 0), 4)))


def _days_since(dt: datetime) -> Decimal:
    """Days elapsed since a datetime. Returns 0 if dt is None."""
    if dt is None:
        return Decimal("0")
    now = datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    elapsed = now - dt
    return Decimal(str(round(max(elapsed.total_seconds() / 86400, 0), 4)))


# ---------------------------------------------------------------------------
# Estimation functions
# ---------------------------------------------------------------------------


HOURS_PER_MONTH = Decimal("730")


def estimate_ec2_cost(instance_type: str, launch_time: datetime = None, state: str = None) -> Decimal:
    """Monthly run-rate estimate (v3 semantics: estimated_cost_usd is a
    per-month run-rate, NOT lifetime accrual since creation). Stopped /
    terminated instances incur no compute charge -> 0."""
    if (state or "").lower() in ("stopped", "terminated", "shutting-down", "shutdown"):
        return Decimal("0")
    rate = EC2_HOURLY_RATES.get(instance_type)
    if rate is None:
        logger.warning(f"No hourly rate for EC2 type '{instance_type}' — cost set to 0")
        return Decimal("0")
    return round(rate * HOURS_PER_MONTH, 4)


def estimate_rds_cost(db_class: str, create_time: datetime = None, state: str = None) -> Decimal:
    """Monthly run-rate. Stopped instances bill storage only (not modelled) -> 0."""
    if (state or "").lower() in ("stopped", "terminated", "shutting-down"):
        return Decimal("0")
    rate = RDS_HOURLY_RATES.get(db_class)
    if rate is None:
        logger.warning(f"No hourly rate for RDS class '{db_class}' — cost set to 0")
        return Decimal("0")
    return round(rate * HOURS_PER_MONTH, 4)


def estimate_ebs_volume_cost(
    size_gb: int, volume_type: str, create_time: datetime
) -> Decimal:
    rate = EBS_MONTHLY_RATE_PER_GB.get(volume_type)
    if rate is None:
        logger.warning(f"No monthly rate for EBS type '{volume_type}' — cost set to 0")
        return Decimal("0")
    return round(Decimal(str(size_gb)) * rate, 4)


def estimate_ebs_snapshot_cost(size_gb: int, start_time: datetime = None) -> Decimal:
    return round(Decimal(str(size_gb)) * EBS_SNAPSHOT_RATE_PER_GB, 4)


def estimate_elastic_ip_cost() -> Decimal:
    """
    Estimate ongoing cost of an unassociated Elastic IP.
    AWS charges $0.005/hr — we estimate based on 1 hour as a floor.
    Actual duration tracked via last_modified in the DB.
    """
    return round(ELASTIC_IP_HOURLY_RATE * HOURS_PER_MONTH, 4)


def estimate_load_balancer_cost(lb_type: str, created_at: datetime) -> Decimal:
        """
        Estimate ELB base hourly cost by load balancer type.

        Notes:
            - Uses rough on-demand hourly rates and excludes LCU/NLCU/GLCU charges.
            - Intended for directional visibility, not exact billing parity.
        """
        lb_key = (lb_type or "application").lower()
        rates = {
                "application": ALB_HOURLY_RATE,
                "network": NLB_HOURLY_RATE,
                "gateway": GLB_HOURLY_RATE,
        }
        rate = rates.get(lb_key, ALB_HOURLY_RATE)
        return round(rate * HOURS_PER_MONTH, 4)


def estimate_nat_gateway_cost(created_at: datetime) -> Decimal:
        """
        Estimate NAT Gateway base hourly cost.

        Notes:
            - Excludes data processing ($/GB) charges.
            - Shows baseline runtime cost from create time.
        """
        return round(NAT_GATEWAY_HOURLY_RATE * HOURS_PER_MONTH, 4)


def estimate_fargate_task_cost(
    cpu_units: int,
    memory_mib: int,
    start_time: datetime,
    task_count: int = 1,
) -> Decimal:
    """
    Estimate ECS Fargate task cost.

    Pricing model (ap-south-1):
      - vCPU-hours:  $0.04676
      - GB-hours:    $0.00520
    """
    if cpu_units <= 0 or memory_mib <= 0 or task_count <= 0:
        return Decimal("0")

    vcpu = Decimal(str(cpu_units)) / Decimal("1024")
    memory_gb = Decimal(str(memory_mib)) / Decimal("1024")
    per_task_hourly = (vcpu * FARGATE_VCPU_HOURLY_RATE) + (
        memory_gb * FARGATE_GB_HOURLY_RATE
    )

    return round(per_task_hourly * HOURS_PER_MONTH * Decimal(str(task_count)), 4)


def estimate_eks_cluster_cost(created_at: datetime = None) -> Decimal:
    """Monthly EKS control-plane run-rate ($0.10/hr x 730h)."""
    return round(EKS_CLUSTER_HOURLY_RATE * HOURS_PER_MONTH, 4)


def estimate_eks_nodegroup_cost(
    instance_type: str,
    desired_size: int,
    created_at: datetime,
) -> Decimal:
    """
    Estimate EKS nodegroup EC2 cost.
    Uses the EC2 on-demand rate table and desired node count.
    """
    # Node instances are EC2 instances collected by the EC2 collector;
    # charging them here too double-counts in every total.
    return Decimal("0")


def estimate_vpc_endpoint_cost(endpoint_type: str, created_at: datetime) -> Decimal:
    """
    Estimate VPC endpoint base hourly cost.

    Notes:
        - Gateway endpoints (S3/DynamoDB) have no hourly charge.
        - Interface / GatewayLoadBalancer endpoints incur an hourly
          charge per endpoint (data processing excluded).
        - Intended for directional visibility, not exact billing parity.
    """
    ep_key = (endpoint_type or "Gateway").lower()
    if ep_key == "gateway":
        return Decimal("0")
    return round(VPC_ENDPOINT_INTERFACE_HOURLY_RATE * HOURS_PER_MONTH, 4)
