-- Trend reports: kWh used x rate in the summary table, for the energy counters picked here.
ALTER TABLE report_definitions ADD COLUMN IF NOT EXISTS cost_point_ids BIGINT[] NOT NULL DEFAULT '{}';
ALTER TABLE report_definitions ADD COLUMN IF NOT EXISTS cost_schedule TEXT NOT NULL DEFAULT 'default';
