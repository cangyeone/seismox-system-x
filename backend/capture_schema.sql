CREATE TABLE IF NOT EXISTS stations (
          id TEXT PRIMARY KEY, network TEXT NOT NULL, station TEXT NOT NULL,
          location TEXT NOT NULL DEFAULT '', channel TEXT NOT NULL DEFAULT 'BH?',
          latitude REAL NOT NULL, longitude REAL NOT NULL, elevation_m REAL DEFAULT 0,
          name TEXT DEFAULT '', provider TEXT DEFAULT 'EARTHSCOPE', enabled INTEGER DEFAULT 0,
          last_sample TEXT, last_received TEXT, error TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS waveform_files (
          path TEXT PRIMARY KEY, station_id TEXT NOT NULL, start TEXT NOT NULL,
          end TEXT NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS waveform_station ON waveform_files(station_id, start, end);
CREATE TABLE IF NOT EXISTS archive_offsets (
          path TEXT PRIMARY KEY, size INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
 id TEXT PRIMARY KEY, subject TEXT NOT NULL, payload TEXT NOT NULL,
 created_at TEXT NOT NULL, published_at TEXT, quarantined INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(created_at) WHERE published_at IS NULL;

CREATE TABLE IF NOT EXISTS capture_channels (
 station_id TEXT NOT NULL, channel_id TEXT NOT NULL, received_end REAL NOT NULL,
 repair_until REAL NOT NULL, seen_at REAL NOT NULL, pending_start REAL, pending_end REAL,
 planned_at REAL NOT NULL DEFAULT 0, unrecoverable_seconds REAL NOT NULL DEFAULT 0,
 PRIMARY KEY(station_id,channel_id));
CREATE INDEX IF NOT EXISTS capture_channel_plan ON capture_channels(planned_at);
CREATE TABLE IF NOT EXISTS capture_gaps (
 id TEXT PRIMARY KEY, station_id TEXT NOT NULL, channel_id TEXT NOT NULL, provider TEXT NOT NULL,
 since_time REAL NOT NULL, until_time REAL NOT NULL, remaining TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
 token TEXT, lease_until REAL, next_attempt REAL NOT NULL, last_error TEXT,
 recovered_bytes INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS capture_gap_queue ON capture_gaps(status,next_attempt);
CREATE INDEX IF NOT EXISTS capture_gap_station ON capture_gaps(station_id,channel_id,since_time);

CREATE TABLE IF NOT EXISTS capture_file_pins (
 message_id TEXT NOT NULL REFERENCES outbox(id) ON DELETE CASCADE, path TEXT NOT NULL,
 PRIMARY KEY(message_id,path));
CREATE INDEX IF NOT EXISTS capture_pin_path ON capture_file_pins(path);
