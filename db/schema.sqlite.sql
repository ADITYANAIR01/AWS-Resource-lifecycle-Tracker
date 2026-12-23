-- =============================================================================
-- AWS Resource Lifecycle Tracker — SQLite schema v4
-- Single-writer design: poller is the only writer, dashboard reads via WAL.
-- Timestamps are UTC ISO-8601 text (e.g. 2026-01-01T12:00:00+00:00) written by
-- application code; lexicographic order == chronological order.
-- Safe to run repeatedly (IF NOT EXISTS). Applied automatically on startup by
-- db.connection.init_pool() in both app and poller.
-- =============================================================================

CREATE TABLE IF NOT EXISTS resources (
    resource_id         TEXT    NOT NULL,
    resource_type       TEXT    NOT NULL,
    resource_name       TEXT,
    account_id          TEXT    NOT NULL,
    region              TEXT    NOT NULL,
    state               TEXT,
    created_at          TEXT,
    first_seen          TEXT    NOT NULL,
    last_seen           TEXT    NOT NULL,
    last_modified       TEXT,
    last_activity_at    TEXT,
    tags                TEXT    NOT NULL DEFAULT '{}',
    estimated_cost_usd  REAL    NOT NULL DEFAULT 0,   -- lifetime-to-date accrual (legacy semantics)
    run_rate_usd        REAL    NOT NULL DEFAULT 0,   -- NEW: estimated monthly run-rate
    is_active           INTEGER NOT NULL DEFAULT 1,
    deleted_at          TEXT,
    -- Findings fields (nullable = not evaluated for this type yet)
    is_public           INTEGER,
    encrypted           INTEGER,
    key_age_days        INTEGER,
    PRIMARY KEY (account_id, region, resource_type, resource_id)
);

CREATE TABLE IF NOT EXISTS resource_snapshots (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_id         TEXT    NOT NULL,
    resource_type       TEXT    NOT NULL,
    account_id          TEXT    NOT NULL DEFAULT '',
    region              TEXT    NOT NULL DEFAULT '',
    polled_at           TEXT    NOT NULL,
    state               TEXT,
    tags                TEXT    NOT NULL DEFAULT '{}',
    estimated_cost_usd  REAL    NOT NULL DEFAULT 0,
    run_rate_usd        REAL    NOT NULL DEFAULT 0,
    raw_api_response    TEXT
);

CREATE TABLE IF NOT EXISTS alerts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_id         TEXT    NOT NULL,
    resource_type       TEXT    NOT NULL,
    account_id          TEXT    NOT NULL DEFAULT '',
    region              TEXT    NOT NULL DEFAULT '',
    alert_type          TEXT    NOT NULL,
    severity            TEXT    NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    message             TEXT    NOT NULL,
    triggered_at        TEXT    NOT NULL,
    resolved_at         TEXT,
    notified            INTEGER NOT NULL DEFAULT 0,
    acknowledged        INTEGER NOT NULL DEFAULT 0,
    resolution_notified INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS poller_runs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at          TEXT    NOT NULL,
    completed_at        TEXT,
    resources_found     INTEGER NOT NULL DEFAULT 0,
    resources_new       INTEGER NOT NULL DEFAULT 0,
    resources_updated   INTEGER NOT NULL DEFAULT 0,
    resources_deleted   INTEGER NOT NULL DEFAULT 0,
    alerts_triggered    INTEGER NOT NULL DEFAULT 0,
    alerts_resolved     INTEGER NOT NULL DEFAULT 0,
    status              TEXT CHECK (status IN ('running', 'success', 'partial_failure', 'failed')),
    error_log           TEXT
);

CREATE TABLE IF NOT EXISTS cost_actuals (
    date        TEXT    NOT NULL,
    service     TEXT    NOT NULL,
    amount_usd  REAL    NOT NULL DEFAULT 0,
    PRIMARY KEY (date, service)
);

CREATE TABLE IF NOT EXISTS remediation_actions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT    NOT NULL,
    actor           TEXT,
    account_id      TEXT,
    region          TEXT,
    resource_type   TEXT,
    resource_id     TEXT,
    action          TEXT,
    status          TEXT,
    detail          TEXT
);

CREATE TABLE IF NOT EXISTS schema_meta (
    version INTEGER NOT NULL
);
INSERT OR IGNORE INTO schema_meta(version) VALUES (4);

-- Lookup / list indexes
CREATE INDEX IF NOT EXISTS idx_resources_type         ON resources(resource_type);
CREATE INDEX IF NOT EXISTS idx_resources_active       ON resources(is_active);
CREATE INDEX IF NOT EXISTS idx_resources_account      ON resources(account_id);
CREATE INDEX IF NOT EXISTS idx_resources_region       ON resources(region, is_active);
CREATE INDEX IF NOT EXISTS idx_resources_type_active  ON resources(resource_type, is_active);
CREATE INDEX IF NOT EXISTS idx_resources_state        ON resources(state, is_active);
CREATE INDEX IF NOT EXISTS idx_resources_first_seen   ON resources(first_seen DESC);
CREATE INDEX IF NOT EXISTS idx_resources_created      ON resources(created_at);
CREATE INDEX IF NOT EXISTS idx_resources_iam_activity ON resources(last_activity_at)
    WHERE resource_type = 'iam_user';
CREATE INDEX IF NOT EXISTS idx_snapshots_resource     ON resource_snapshots(resource_id, resource_type);
CREATE INDEX IF NOT EXISTS idx_snapshots_polled_at    ON resource_snapshots(polled_at);
CREATE INDEX IF NOT EXISTS idx_alerts_resource        ON alerts(resource_id, resource_type);
CREATE INDEX IF NOT EXISTS idx_alerts_unresolved      ON alerts(resolved_at) WHERE resolved_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_alerts_unnotified      ON alerts(notified) WHERE notified = 0;
CREATE INDEX IF NOT EXISTS idx_alerts_triggered       ON alerts(triggered_at DESC);
CREATE INDEX IF NOT EXISTS idx_poller_runs_started    ON poller_runs(started_at DESC);
-- Exactly one open alert per (resource, type, alert_type): dedup race impossible
CREATE UNIQUE INDEX IF NOT EXISTS idx_alerts_one_open
    ON alerts(resource_id, resource_type, alert_type) WHERE resolved_at IS NULL;
