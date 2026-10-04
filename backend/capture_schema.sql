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
