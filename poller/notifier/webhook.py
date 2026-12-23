"""
Webhook notification sender.

Best-effort HTTP mirror of the SNS alert/resolution notifications.
Reads WEBHOOK_URL from the environment; if unset, returns False. POSTs a
JSON payload via urllib.request (stdlib only, 10s timeout, no new deps).
Returns True only on 2xx. Never raises — failures are logged and the
evaluator's SNS-driven notified flags are untouched.
"""

import json
import os
import urllib.error
import urllib.request

from utils.logger import get_logger

logger = get_logger("poller.notifier.webhook")

_TIMEOUT_SECONDS = 10


def _payload(alert: dict, kind: str) -> dict:
    """Build the webhook JSON payload for an alert or resolution."""
    resource = {
        "id": alert.get("resource_id", ""),
        "name": alert.get("resource_name", alert.get("resource_id", "")),
        "type": alert.get("resource_type", ""),
        "account": alert.get("account_id", ""),
        "region": alert.get("region", ""),
    }
    payload = {
        "type": kind,
        "severity": alert.get("severity", ""),
        "alert_type": alert.get("alert_type", ""),
        "resource": resource,
        "message": alert.get("message", ""),
    }
    if kind == "alert":
        triggered_at = alert.get("triggered_at")
        if triggered_at:
            payload["triggered_at"] = triggered_at
    else:
        resolved_at = alert.get("resolved_at")
        if resolved_at:
            payload["resolved_at"] = resolved_at
    return payload


def _send(url: str, payload: dict) -> bool:
    """POST JSON to the webhook URL. True only on 2xx, never raises."""
    try:
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
            status = response.status
            return 200 <= status < 300
    except urllib.error.HTTPError as e:
        logger.warning(
            f"Webhook returned HTTP {e.code} ({e.reason}) — alert not mirrored"
        )
        return False
    except Exception as e:
        logger.warning(f"Webhook send failed — alert not mirrored: {e}")
        return False


def send_webhook_alert(alert: dict) -> bool:
    """
    Send an alert notification to the webhook.

    Returns True only if WEBHOOK_URL is set and the POST returned 2xx.
    Returns False (and never raises) if the URL is unset or the send fails.
    """
    url = os.environ.get("WEBHOOK_URL", "")
    if not url:
        return False
    return _send(url, _payload(alert, "alert"))


def send_webhook_resolution(alert: dict) -> bool:
    """
    Send a resolution notification to the webhook.

    Returns True only if WEBHOOK_URL is set and the POST returned 2xx.
    Returns False (and never raises) if the URL is unset or the send fails.
    """
    url = os.environ.get("WEBHOOK_URL", "")
    if not url:
        return False
    return _send(url, _payload(alert, "resolution"))
