-- HIC DHIS2 ingestion schema (PostgreSQL)
-- Dimensional model + staging + ETL audit for idempotent monthly loads.

BEGIN;

CREATE SCHEMA IF NOT EXISTS staging;
CREATE SCHEMA IF NOT EXISTS mart;
CREATE SCHEMA IF NOT EXISTS etl;

-- ---------------------------------------------------------------------------
-- Dimensions
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS mart.dim_org_unit (
    org_unit_id   TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    level         INTEGER NOT NULL,
    level_name    TEXT,
    parent_id     TEXT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS mart.dim_data_element (
    data_element_id   TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    indicator_key     TEXT NOT NULL,
    aggregation_mode  TEXT NOT NULL DEFAULT 'single',
    notes             TEXT,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_dim_de_indicator_key
    ON mart.dim_data_element (indicator_key);

CREATE TABLE IF NOT EXISTS mart.dim_period (
    period_id     TEXT PRIMARY KEY,          -- DHIS2 monthly code, e.g. 202501
    year          INTEGER NOT NULL,
    month         INTEGER NOT NULL CHECK (month BETWEEN 1 AND 12),
    period_start  DATE NOT NULL,
    period_end    DATE NOT NULL
);

-- ---------------------------------------------------------------------------
-- Fact (natural key enforces idempotent upserts)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS mart.fact_dhis2_datavalue (
    data_element_id  TEXT NOT NULL REFERENCES mart.dim_data_element (data_element_id),
    org_unit_id      TEXT NOT NULL REFERENCES mart.dim_org_unit (org_unit_id),
    period_id        TEXT NOT NULL REFERENCES mart.dim_period (period_id),
    indicator_key    TEXT NOT NULL,
    value            DOUBLE PRECISION NOT NULL,
    source_run_id    UUID NOT NULL,
    loaded_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (data_element_id, org_unit_id, period_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_period
    ON mart.fact_dhis2_datavalue (period_id);

CREATE INDEX IF NOT EXISTS idx_fact_org_unit
    ON mart.fact_dhis2_datavalue (org_unit_id);

CREATE INDEX IF NOT EXISTS idx_fact_indicator_key
    ON mart.fact_dhis2_datavalue (indicator_key);

CREATE INDEX IF NOT EXISTS idx_fact_indicator_period
    ON mart.fact_dhis2_datavalue (indicator_key, period_id);

-- ---------------------------------------------------------------------------
-- Staging (period-scoped raw load from CSV / API)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS staging.dhis2_datavalue_raw (
    period            TEXT NOT NULL,
    org_unit_id       TEXT NOT NULL,
    org_unit_name     TEXT,
    data_element_id   TEXT NOT NULL,
    data_element_name TEXT,
    indicator_key     TEXT NOT NULL,
    value             DOUBLE PRECISION NOT NULL,
    extracted_at      TIMESTAMPTZ,
    source_run_id     UUID NOT NULL,
    loaded_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_staging_raw_period
    ON staging.dhis2_datavalue_raw (period);

CREATE INDEX IF NOT EXISTS idx_staging_raw_nk
    ON staging.dhis2_datavalue_raw (data_element_id, org_unit_id, period);

-- ---------------------------------------------------------------------------
-- ETL audit
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS etl.etl_run (
    run_id          UUID PRIMARY KEY,
    started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at     TIMESTAMPTZ,
    status          TEXT NOT NULL CHECK (status IN (
                        'RUNNING', 'SUCCESS', 'FAILED', 'DQ_FAILED', 'RESET_SUSPECTED'
                    )),
    dhis2_base_url  TEXT,
    watermark_from  TEXT,
    watermark_to    TEXT,
    row_count       BIGINT,
    notes           TEXT
);

CREATE TABLE IF NOT EXISTS etl.etl_run_partition (
    run_id          UUID NOT NULL REFERENCES etl.etl_run (run_id),
    period_id       TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN (
                        'RUNNING', 'SUCCESS', 'FAILED', 'DQ_FAILED', 'SKIPPED'
                    )),
    row_count       BIGINT,
    checksum_sha256 TEXT,
    error_message   TEXT,
    started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at     TIMESTAMPTZ,
    PRIMARY KEY (run_id, period_id)
);

-- ---------------------------------------------------------------------------
-- Example upsert (documentation — executed by the loader task)
-- ---------------------------------------------------------------------------
-- INSERT INTO mart.fact_dhis2_datavalue (
--     data_element_id, org_unit_id, period_id, indicator_key,
--     value, source_run_id, loaded_at
-- )
-- SELECT
--     r.data_element_id,
--     r.org_unit_id,
--     r.period,
--     r.indicator_key,
--     r.value,
--     r.source_run_id,
--     NOW()
-- FROM staging.dhis2_datavalue_raw r
-- WHERE r.source_run_id = :run_id
-- ON CONFLICT (data_element_id, org_unit_id, period_id)
-- DO UPDATE SET
--     value = EXCLUDED.value,
--     indicator_key = EXCLUDED.indicator_key,
--     source_run_id = EXCLUDED.source_run_id,
--     loaded_at = NOW();

-- Convenience view for Superset
CREATE OR REPLACE VIEW mart.vw_indicator_monthly_district AS
SELECT
    f.indicator_key,
    d.name AS data_element_name,
    o.name AS org_unit_name,
    o.org_unit_id,
    p.period_id,
    p.year,
    p.month,
    f.value,
    f.loaded_at
FROM mart.fact_dhis2_datavalue f
JOIN mart.dim_data_element d ON d.data_element_id = f.data_element_id
JOIN mart.dim_org_unit o ON o.org_unit_id = f.org_unit_id
JOIN mart.dim_period p ON p.period_id = f.period_id;

COMMIT;
