
        CREATE TABLE IF NOT EXISTS stations (
          id TEXT PRIMARY KEY, network TEXT NOT NULL, station TEXT NOT NULL,
          location TEXT NOT NULL DEFAULT '', channel TEXT NOT NULL DEFAULT 'BH?',
          latitude REAL NOT NULL, longitude REAL NOT NULL, elevation_m REAL DEFAULT 0,
          name TEXT DEFAULT '', provider TEXT DEFAULT 'EARTHSCOPE', enabled INTEGER DEFAULT 0,
          last_sample TEXT, last_received TEXT, error TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events (
          id TEXT PRIMARY KEY, origin_time TEXT NOT NULL, latitude REAL NOT NULL,
          longitude REAL NOT NULL, depth_km REAL NOT NULL, magnitude REAL,
          magnitude_type TEXT DEFAULT '', place TEXT DEFAULT '', source TEXT NOT NULL,
          status TEXT DEFAULT 'candidate', rms REAL, n_picks INTEGER DEFAULT 0,
          azimuth_gap REAL, method TEXT DEFAULT '', velocity_model TEXT DEFAULT '',
          version INTEGER DEFAULT 1, monitored INTEGER DEFAULT 0,
          notes TEXT DEFAULT '', provenance TEXT DEFAULT '{}', updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS events_time ON events(origin_time DESC);
        CREATE TABLE IF NOT EXISTS picks (
          id TEXT PRIMARY KEY, event_id TEXT REFERENCES events(id), station_id TEXT NOT NULL,
          phase TEXT NOT NULL, time TEXT NOT NULL, score REAL, residual_s REAL,
          method TEXT NOT NULL, version INTEGER DEFAULT 1, waveform_path TEXT DEFAULT '');
        CREATE INDEX IF NOT EXISTS picks_event ON picks(event_id);
        CREATE TABLE IF NOT EXISTS audit (
          id INTEGER PRIMARY KEY, entity TEXT, entity_id TEXT, before_json TEXT,
          after_json TEXT, reason TEXT, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs (
          id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'queued', progress TEXT DEFAULT '', result TEXT,
          error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, created_at);
        CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS waveform_files (
          path TEXT PRIMARY KEY, station_id TEXT NOT NULL, start TEXT NOT NULL,
          end TEXT NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS waveform_station ON waveform_files(station_id, start, end);
        CREATE TABLE IF NOT EXISTS archive_offsets (
          path TEXT PRIMARY KEY, size INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS realtime_picks (
          id TEXT PRIMARY KEY, station_id TEXT NOT NULL, phase TEXT NOT NULL,
          time TEXT NOT NULL, score REAL, run TEXT, created_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS realtime_pick_station ON realtime_picks(station_id,phase,time);
        CREATE TABLE IF NOT EXISTS broadcast_seen (
          event_id TEXT PRIMARY KEY, seen_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS broadcast_notices (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
          received_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS broadcast_cache (
          cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS broadcast_cache_time ON broadcast_cache(updated_at);
        CREATE TABLE IF NOT EXISTS presentation_tasks (
          task_key TEXT PRIMARY KEY, lane TEXT NOT NULL, payload TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'queued', token TEXT, attempts INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS presentation_queue ON presentation_tasks(lane,status,created_at);
        CREATE TABLE IF NOT EXISTS outbox (
 id TEXT PRIMARY KEY, subject TEXT NOT NULL, payload TEXT NOT NULL,
 created_at TEXT NOT NULL, published_at TEXT, quarantined INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(created_at) WHERE published_at IS NULL;
CREATE TABLE IF NOT EXISTS inbox (
 consumer TEXT NOT NULL, message_id TEXT NOT NULL, processed_at TEXT NOT NULL,
 PRIMARY KEY(consumer,message_id));
CREATE TABLE IF NOT EXISTS message_failures (
 consumer TEXT NOT NULL, message_id TEXT NOT NULL, payload TEXT NOT NULL,
 error TEXT NOT NULL, attempts INTEGER NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(consumer,message_id));
