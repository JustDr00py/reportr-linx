-- Plain PostgreSQL variant (no TimescaleDB): samples stays an ordinary table. Trend
-- queries aggregate raw rows with date_bin() instead of reading continuous aggregates,
-- and retention is enforced by reportr's daily housekeeping job.
CREATE INDEX IF NOT EXISTS samples_timestamp ON samples (timestamp DESC);
