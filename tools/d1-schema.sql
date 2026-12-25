-- HiEQ HOME: site traffic counters + board telemetry (Cloudflare D1 / SQLite)
-- Run once in Cloudflare Dashboard -> D1 -> your database -> Console,
-- or: wrangler d1 execute <db-name> --remote --file=tools/d1-schema.sql

CREATE TABLE IF NOT EXISTS site_stats (
  key TEXT PRIMARY KEY,
  value INTEGER NOT NULL
);
INSERT OR IGNORE INTO site_stats(key, value) VALUES ('views', 0);

CREATE TABLE IF NOT EXISTS site_visitors (
  id TEXT PRIMARY KEY,
  last_seen INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_site_visitors_seen ON site_visitors(last_seen);

CREATE TABLE IF NOT EXISTS telemetry (
  ts INTEGER PRIMARY KEY,
  data TEXT NOT NULL
);
