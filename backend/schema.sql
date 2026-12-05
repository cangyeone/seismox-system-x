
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

CREATE TABLE IF NOT EXISTS job_claims (
 job_id TEXT PRIMARY KEY REFERENCES jobs(id), owner TEXT NOT NULL, token TEXT NOT NULL,
 expires_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 1, heartbeat REAL NOT NULL);
CREATE INDEX IF NOT EXISTS job_claim_expiry ON job_claims(expires_at);
CREATE TABLE IF NOT EXISTS job_artifacts (
 job_id TEXT NOT NULL REFERENCES jobs(id), token TEXT NOT NULL, manifest TEXT NOT NULL,
 created_at TEXT NOT NULL, PRIMARY KEY(job_id,token));

CREATE TABLE IF NOT EXISTS capture_file_pins (
 message_id TEXT NOT NULL REFERENCES outbox(id) ON DELETE CASCADE, path TEXT NOT NULL,
 PRIMARY KEY(message_id,path));
CREATE INDEX IF NOT EXISTS capture_pin_path ON capture_file_pins(path);

CREATE TABLE IF NOT EXISTS admin_users (
 id TEXT PRIMARY KEY, username TEXT NOT NULL, username_key TEXT NOT NULL UNIQUE,
 password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('owner','admin')),
 enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
 version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS admin_user_sessions (
 token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES admin_users(id),
 csrf TEXT NOT NULL, expires REAL NOT NULL);
CREATE INDEX IF NOT EXISTS admin_user_session_owner ON admin_user_sessions(user_id);
CREATE INDEX IF NOT EXISTS admin_user_session_expiry ON admin_user_sessions(expires);
CREATE TABLE IF NOT EXISTS admin_setup (
 id INTEGER PRIMARY KEY CHECK(id=1), token_hash TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS zhihu_review_sessions (
 token_hash TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
 state_hash TEXT, expires REAL NOT NULL);
CREATE INDEX IF NOT EXISTS zhihu_review_session_expiry ON zhihu_review_sessions(expires);

CREATE TABLE IF NOT EXISTS stream_domains (
 kind TEXT PRIMARY KEY, partitions INTEGER NOT NULL, storage_identity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stream_nodes (
 kind TEXT NOT NULL, owner TEXT NOT NULL, session TEXT NOT NULL, weight REAL NOT NULL,
 expires_at REAL NOT NULL, report TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(kind,owner));
CREATE INDEX IF NOT EXISTS stream_node_expiry ON stream_nodes(kind,expires_at);
CREATE TABLE IF NOT EXISTS stream_leases (
 kind TEXT NOT NULL, partition_id INTEGER NOT NULL, owner TEXT NOT NULL, token TEXT NOT NULL,
 expires_at REAL NOT NULL, PRIMARY KEY(kind,partition_id));
CREATE INDEX IF NOT EXISTS stream_lease_expiry ON stream_leases(kind,expires_at);
CREATE TABLE IF NOT EXISTS stream_checkpoints (
 station_id TEXT PRIMARY KEY, contract TEXT NOT NULL, checkpoint TEXT NOT NULL,
 watermark REAL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS association_cursors (
 group_id TEXT PRIMARY KEY, end_time REAL NOT NULL, updated_at REAL NOT NULL,
 retry_after REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, error TEXT);
CREATE INDEX IF NOT EXISTS realtime_station_time ON realtime_picks(station_id,time);

CREATE TABLE IF NOT EXISTS science_requests (
 id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id), kind TEXT NOT NULL,
 event_version INTEGER NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS event_assessments (
 event_id TEXT PRIMARY KEY REFERENCES events(id), event_version INTEGER NOT NULL,
 report TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS phase_refinements (
 event_id TEXT PRIMARY KEY REFERENCES events(id), event_version INTEGER NOT NULL,
 report TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS event_labels (
 event_id TEXT PRIMARY KEY REFERENCES events(id), event_version INTEGER NOT NULL,
 label TEXT NOT NULL, reason TEXT NOT NULL, actor TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS training_datasets (
 id TEXT PRIMARY KEY, manifest TEXT NOT NULL, summary TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS science_models (
 id TEXT PRIMARY KEY, target TEXT NOT NULL, artifact TEXT NOT NULL, manifest TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'candidate', created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS science_request_event ON science_requests(event_id,kind);
CREATE TABLE IF NOT EXISTS event_science_index (
 event_id TEXT PRIMARY KEY REFERENCES events(id), event_version INTEGER NOT NULL,
 quality TEXT NOT NULL, label TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS event_science_quality ON event_science_index(quality,label);
