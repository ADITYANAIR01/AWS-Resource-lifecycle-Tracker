"""
AWS Resource Lifecycle Tracker — Flask Dashboard
Phase 7: Full UI with templates, static files, auth enforcement.
"""

import logging
import os
import sys
from datetime import UTC, datetime

from db.connection import get_connection, init_pool, release_connection
from flask import Flask, jsonify, request
from flask_httpauth import HTTPBasicAuth
from routes.alerts import alerts_bp
from routes.features import features_bp
from routes.overview import overview_bp
from routes.poller import poller_bp
from routes.resources import resources_bp
from werkzeug.security import check_password_hash, generate_password_hash

logging.basicConfig(
    format="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=logging.INFO,
)
logger = logging.getLogger("app.main")

app = Flask(__name__, static_folder="static", template_folder="templates")
auth = HTTPBasicAuth()

def _read_app_version() -> str:
    """Read VERSION file. Never raises — falls back to 'unknown'."""
    candidates = [
        os.environ.get("APP_VERSION", ""),
        os.path.join(os.path.dirname(__file__), "VERSION"),
        os.path.join(os.path.dirname(__file__), "..", "VERSION"),
        os.path.join(os.getcwd(), "VERSION"),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        # Plain version string (env override) vs file path
        if os.path.isfile(candidate):
            try:
                with open(candidate, encoding="utf-8") as f:
                    value = f.read().strip()
                if value:
                    return value
            except OSError:
                continue
        elif "/" not in candidate and "\\" not in candidate:
            return candidate.strip() or "unknown"
    return "unknown"


APP_VERSION = _read_app_version()


@app.context_processor
def inject_env_meta():
    return {
        "app_version": APP_VERSION,
        "aws_account_id": os.environ.get("AWS_ACCOUNT_ID", "—"),
        "aws_region": os.environ.get("AWS_REGION", "—"),
    }


DASHBOARD_USER = os.environ.get("DASHBOARD_USER", "admin")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")

if not DASHBOARD_PASSWORD:
    logger.warning("DASHBOARD_PASSWORD not set — auth fails closed (all authenticated routes return 401)")

_password_hash = (
    generate_password_hash(DASHBOARD_PASSWORD) if DASHBOARD_PASSWORD else None
)

# Exposed for step-up re-authentication on destructive endpoints
# (routes/features.py verifies the dashboard password again per action).
app.config["DASHBOARD_PASSWORD_HASH"] = _password_hash


@auth.verify_password
def verify_password(username, password):
    if not _password_hash:
        return None
    if username == DASHBOARD_USER and check_password_hash(_password_hash, password):
        return username
    return None


@app.teardown_appcontext
def teardown_db(exception):
    release_connection(exception)


_pool_init_attempted = False


def _init_pool_once() -> None:
    """Initialise the DB pool at most once per process.

    Never raises: import in environments without DB env/reachability must not
    explode. Routes will error individually; /health reports actual status.
    """
    global _pool_init_attempted
    if _pool_init_attempted:
        logger.info("DB pool init already attempted — skipping duplicate init")
        return
    _pool_init_attempted = True
    try:
        init_pool()
    except Exception as e:
        logger.warning(f"DB pool init deferred/failed: {e}")


# Gunicorn / `flask run` import this module without __main__ — init the pool here.
_init_pool_once()

app.register_blueprint(overview_bp)
app.register_blueprint(resources_bp)
app.register_blueprint(alerts_bp)
app.register_blueprint(poller_bp)
app.register_blueprint(features_bp)


@app.before_request
def require_auth():
    if request.path == "/health":
        return None
    if request.path.startswith("/static/"):
        return None
    return auth.login_required(lambda: None)()


@app.after_request
def set_security_headers(response):
    response.headers.pop("Server", None)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self' data:; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    )
    response.headers["Cache-Control"] = "private, no-store, must-revalidate"
    return response


@app.route("/health")
def health():
    try:
        conn = get_connection()
        poller_stale = False
        last_success = None
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
                cur.execute(
                    "SELECT completed_at FROM poller_runs WHERE status IN ('success','partial_failure') AND completed_at IS NOT NULL ORDER BY completed_at DESC LIMIT 1"
                )
                _row = cur.fetchone()
                if _row and _row[0]:
                    last_success = str(_row[0])
                    _done = datetime.fromisoformat(last_success.replace("Z", "+00:00"))
                    if _done.tzinfo is None:
                        _done = _done.replace(tzinfo=UTC)
                    _interval_min = int(os.environ.get("POLL_INTERVAL_MINUTES", "60") or 60)
                    poller_stale = (datetime.now(UTC) - _done).total_seconds() > 2 * _interval_min * 60
                else:
                    poller_stale = True
        except Exception:
            pass
        return jsonify({"status": "ok", "db": "connected", "poller_stale": poller_stale, "poller_last_success": last_success}), 200
    except Exception as e:
        logger.error(f"DB health check failed: {e}")
        return jsonify({"status": "error", "db": "unreachable"}), 500


if __name__ == "__main__":
    debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    if not DASHBOARD_PASSWORD and not debug:
        logger.error(
            "DASHBOARD_PASSWORD is not set and FLASK_DEBUG is not 'true' — "
            "refusing to start. Set DASHBOARD_PASSWORD, or set FLASK_DEBUG=true "
            "for local development only."
        )
        sys.exit(2)
    if not DASHBOARD_PASSWORD:
        logger.warning("DASHBOARD_PASSWORD not set — running in local dev mode (FLASK_DEBUG=true)")
    _init_pool_once()
    logger.info("Dashboard: http://0.0.0.0:5000")
    logger.info("Health:    http://0.0.0.0:5000/health")
    app.run(host="0.0.0.0", port=5000, debug=debug)
