"""Cost Explorer actuals ingestion (not a resource collector).

Fetches daily unblended cost by service for the trailing 30 days and
upserts into cost_actuals. Runs inside the poll cycle after collectors;
failures are logged and never fail the cycle (CE may be unavailable in
emulators or without ce:GetCostAndUsage permission).
"""

from datetime import UTC, datetime, timedelta

from db.connection import now_iso
from utils.logger import get_logger

logger = get_logger("poller.collectors.cost_explorer")


def fetch_cost_actuals(session, region: str, days: int = 30) -> list:
    """Return [{date, service, amount_usd}] daily rows from Cost Explorer."""
    client = session.client("ce", region_name=region)
    end = datetime.now(UTC).date()
    start = end - timedelta(days=days)
    rows = []
    kwargs = dict(
        TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
        Granularity="DAILY",
        Metrics=["UnblendedCost"],
        GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
    )
    # get_cost_and_usage has no botocore paginator — loop on NextPageToken.
    pages = []
    token = None
    while True:
        call_kwargs = dict(kwargs)
        if token:
            call_kwargs["NextPageToken"] = token
        page = client.get_cost_and_usage(**call_kwargs)
        pages.append(page)
        token = page.get("NextPageToken")
        if not token:
            break
    for page in pages:
        for result in page.get("ResultsByTime", []):
            date = result.get("TimePeriod", {}).get("Start", "")
            for group in result.get("Groups", []):
                keys = group.get("Keys", [])
                service = keys[0] if keys else "Unknown"
                amount = group.get("Metrics", {}).get("UnblendedCost", {}).get("Amount", "0")
                try:
                    amount_f = float(amount)
                except (TypeError, ValueError):
                    amount_f = 0.0
                rows.append({"date": date, "service": service, "amount_usd": amount_f})
    return rows


def ingest_cost_actuals(conn, session, region: str) -> int:
    """Fetch + upsert actuals. Returns rows written. Never raises."""
    try:
        rows = fetch_cost_actuals(session, region)
    except Exception as e:
        logger.warning(f"Cost Explorer ingestion skipped: {type(e).__name__}: {e}")
        return 0
    if not rows:
        logger.info("Cost Explorer returned no rows (emulator or no billing data yet)")
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO cost_actuals (date, service, amount_usd) VALUES (?, ?, ?)
            ON CONFLICT (date, service) DO UPDATE SET amount_usd = excluded.amount_usd
            """,
            [(r["date"], r["service"], r["amount_usd"]) for r in rows],
        )
        conn.commit()
    logger.info(f"Ingested {len(rows)} Cost Explorer daily rows (as of {now_iso()})")
    return len(rows)
