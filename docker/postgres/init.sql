-- TimescaleDB is required by the target stack. The current models do not yet
-- use hypertables, but enabling the extension now avoids a later migration
-- surprise when candle/metric tables become time-series tables.
CREATE EXTENSION IF NOT EXISTS timescaledb;
