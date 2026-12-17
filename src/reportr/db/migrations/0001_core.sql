-- reportr core schema. samples/anomalies keep OPC-AD's column layout so both tools
-- can read the same database. Point keys are "<device name>|<OPC UA NodeId>".

CREATE TABLE IF NOT EXISTS devices (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE CHECK (name <> '' AND position('|' in name) = 0 AND position('/' in name) = 0),
    endpoint        TEXT NOT NULL,
    security_mode   TEXT NOT NULL DEFAULT 'sign_encrypt' CHECK (security_mode IN ('none', 'sign_encrypt')),
    security_policy TEXT NOT NULL DEFAULT 'Basic256Sha256',
    username        TEXT NOT NULL DEFAULT '',
    password_enc    TEXT NOT NULL DEFAULT '',
    server_cert     TEXT NOT NULL DEFAULT '',   -- file name under <data_dir>/pki/servers
    sampling_ms     INTEGER NOT NULL DEFAULT 1000 CHECK (sampling_ms >= 100),
    enabled         BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS points (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    device_id    BIGINT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    node_id      TEXT NOT NULL,                -- raw OPC UA NodeId, e.g. ns=2;s=...
    key          TEXT NOT NULL UNIQUE,         -- "<device>|<node_id>", the samples key
    path         TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL,
    data_type    TEXT NOT NULL DEFAULT 'Unknown',
    unit         TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL DEFAULT 'analog'
                 CHECK (kind IN ('analog', 'binary', 'multistate', 'energy_counter', 'power', 'text')),
    enabled      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (device_id, node_id)
);

CREATE TABLE IF NOT EXISTS samples (
    node_id          TEXT NOT NULL,
    timestamp        TIMESTAMPTZ NOT NULL,
    value_json       JSONB NOT NULL,
    numeric_value    DOUBLE PRECISION,
    quality          TEXT NOT NULL,
    source_timestamp TIMESTAMPTZ,
    PRIMARY KEY (node_id, timestamp)
);

CREATE TABLE IF NOT EXISTS anomalies (
    id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id   TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL,
    value     DOUBLE PRECISION NOT NULL,
    score     DOUBLE PRECISION NOT NULL,
    threshold DOUBLE PRECISION NOT NULL,
    baseline  DOUBLE PRECISION NOT NULL,
    kind      TEXT NOT NULL DEFAULT 'outlier'
);
ALTER TABLE anomalies ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'outlier';
CREATE INDEX IF NOT EXISTS anomalies_node_time ON anomalies (node_id, timestamp DESC);

CREATE TABLE IF NOT EXISTS users (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'viewer' CHECK (role IN ('admin', 'viewer')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login    TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value JSONB NOT NULL
);

CREATE TABLE IF NOT EXISTS trend_views (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,
    point_ids  BIGINT[] NOT NULL,
    range_name TEXT NOT NULL DEFAULT '24h'
);

-- Tenant energy billing -----------------------------------------------------

CREATE TABLE IF NOT EXISTS tenants (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    emails        TEXT[] NOT NULL DEFAULT '{}',
    rate_schedule TEXT NOT NULL DEFAULT 'default',
    notes         TEXT NOT NULL DEFAULT '',
    active        BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS tenant_meters (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id       BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    kwh_point_id    BIGINT NOT NULL REFERENCES points(id),   -- cumulative, e.g. nvoPowerSumNR
    power_point_id  BIGINT REFERENCES points(id),            -- W/kW, e.g. nvoPowerSum
    check_point_id  BIGINT REFERENCES points(id),            -- device's own monthly kWh (cross-check)
    kwh_scale       NUMERIC(18, 9) NOT NULL DEFAULT 1,      -- counter units -> kWh (0.001 for Wh)
    power_scale     NUMERIC(18, 9) NOT NULL DEFAULT 0.001,  -- power units -> kW (0.001 for W)
    multiplier      NUMERIC(18, 9) NOT NULL DEFAULT 1,      -- CT ratio / billing multiplier
    active_from     DATE,
    active_to       DATE,
    UNIQUE (tenant_id, name)
);

CREATE TABLE IF NOT EXISTS rates (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    schedule       TEXT NOT NULL DEFAULT 'default',
    price_per_kwh  NUMERIC(12, 6) NOT NULL CHECK (price_per_kwh >= 0),
    currency       TEXT NOT NULL DEFAULT 'USD',
    effective_from DATE NOT NULL,
    note           TEXT NOT NULL DEFAULT '',
    UNIQUE (schedule, effective_from)
);

-- Readings typed in by hand (e.g. the counter at the start of the first billing period).
CREATE TABLE IF NOT EXISTS manual_readings (
    id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    meter_id BIGINT NOT NULL REFERENCES tenant_meters(id) ON DELETE CASCADE,
    at       TIMESTAMPTZ NOT NULL,
    reading  DOUBLE PRECISION NOT NULL,
    note     TEXT NOT NULL DEFAULT '',
    UNIQUE (meter_id, at)
);

CREATE TABLE IF NOT EXISTS invoices (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    period_start DATE NOT NULL,
    period_end   DATE NOT NULL,              -- exclusive
    status       TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'final')),
    kwh          NUMERIC(18, 3) NOT NULL,
    rate         NUMERIC(12, 6) NOT NULL,
    amount       NUMERIC(14, 2) NOT NULL,
    currency     TEXT NOT NULL DEFAULT 'USD',
    details      JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    finalized_at TIMESTAMPTZ,
    finalized_by TEXT,
    emailed_at   TIMESTAMPTZ,
    UNIQUE (tenant_id, period_start)
);

-- Reports -------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS report_definitions (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name              TEXT NOT NULL UNIQUE,
    kind              TEXT NOT NULL CHECK (kind IN ('trend', 'billing')),
    point_ids         BIGINT[] NOT NULL DEFAULT '{}',
    tenant_ids        BIGINT[] NOT NULL DEFAULT '{}',   -- empty = all active tenants
    period            TEXT NOT NULL DEFAULT 'daily' CHECK (period IN ('daily', 'weekly', 'monthly')),
    send_hour         INTEGER NOT NULL DEFAULT 6 CHECK (send_hour BETWEEN 0 AND 23),
    send_day          INTEGER NOT NULL DEFAULT 1,       -- weekly: 0=Mon..6=Sun; monthly: 1..28
    recipients        TEXT[] NOT NULL DEFAULT '{}',
    formats           TEXT[] NOT NULL DEFAULT '{pdf,csv}',
    include_anomalies BOOLEAN NOT NULL DEFAULT TRUE,
    enabled           BOOLEAN NOT NULL DEFAULT TRUE,
    last_run_for      TIMESTAMPTZ                        -- scheduled time of the last run
);

CREATE TABLE IF NOT EXISTS report_runs (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    definition_id BIGINT REFERENCES report_definitions(id) ON DELETE SET NULL,
    name          TEXT NOT NULL,
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ,
    status        TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'ok', 'failed')),
    period_start  TIMESTAMPTZ NOT NULL,
    period_end    TIMESTAMPTZ NOT NULL,
    files         TEXT[] NOT NULL DEFAULT '{}',
    emailed_to    TEXT[] NOT NULL DEFAULT '{}',
    error         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS report_runs_started ON report_runs (started_at DESC);
