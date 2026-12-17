-- reportr:no-transaction
-- TimescaleDB variant: samples becomes a compressed hypertable with 5-minute and hourly
-- continuous aggregates (real-time, so the newest data shows before materialization).
SELECT create_hypertable('samples', 'timestamp', chunk_time_interval => INTERVAL '7 days',
                         if_not_exists => TRUE, migrate_data => TRUE);

ALTER TABLE samples SET (timescaledb.compress,
                         timescaledb.compress_segmentby = 'node_id',
                         timescaledb.compress_orderby = 'timestamp DESC');

SELECT add_compression_policy('samples', INTERVAL '7 days', if_not_exists => TRUE);

CREATE MATERIALIZED VIEW IF NOT EXISTS samples_5m
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket(INTERVAL '5 minutes', timestamp) AS bucket,
       node_id,
       min(numeric_value) AS min_value,
       max(numeric_value) AS max_value,
       avg(numeric_value) AS avg_value,
       last(numeric_value, timestamp) AS last_value,
       count(*) AS sample_count,
       sum(CASE WHEN quality = 'Good' AND numeric_value IS NOT NULL THEN 1 ELSE 0 END) AS good_count
FROM samples
GROUP BY bucket, node_id
WITH NO DATA;

SELECT add_continuous_aggregate_policy('samples_5m',
    start_offset => INTERVAL '3 days', end_offset => INTERVAL '5 minutes',
    schedule_interval => INTERVAL '5 minutes', if_not_exists => TRUE);

CREATE MATERIALIZED VIEW IF NOT EXISTS samples_1h
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket(INTERVAL '1 hour', timestamp) AS bucket,
       node_id,
       min(numeric_value) AS min_value,
       max(numeric_value) AS max_value,
       avg(numeric_value) AS avg_value,
       last(numeric_value, timestamp) AS last_value,
       count(*) AS sample_count,
       sum(CASE WHEN quality = 'Good' AND numeric_value IS NOT NULL THEN 1 ELSE 0 END) AS good_count
FROM samples
GROUP BY bucket, node_id
WITH NO DATA;

SELECT add_continuous_aggregate_policy('samples_1h',
    start_offset => INTERVAL '7 days', end_offset => INTERVAL '1 hour',
    schedule_interval => INTERVAL '30 minutes', if_not_exists => TRUE);
