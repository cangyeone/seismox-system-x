import json
import sqlite3

from deploy.macos.migrate_database import migrate


def test_migration_preserves_catalog_audit_credentials_and_relocates_evidence(tmp_path):
    path = tmp_path / "snapshot.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE stations(id TEXT PRIMARY KEY);
        CREATE TABLE events(id TEXT PRIMARY KEY, provenance TEXT);
        CREATE TABLE picks(id TEXT PRIMARY KEY, event_id TEXT REFERENCES events(id), waveform_path TEXT);
        CREATE TABLE jobs(id TEXT PRIMARY KEY, status TEXT, error TEXT, payload TEXT);
        CREATE TABLE audit(id INTEGER PRIMARY KEY, before_json TEXT);
        CREATE TABLE state(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE admin_account(username TEXT, password_hash TEXT);
        CREATE TABLE admin_sessions(token_hash TEXT);
        CREATE TABLE admin_users(id TEXT, username TEXT, role TEXT, password_hash TEXT);
        CREATE TABLE admin_user_sessions(token_hash TEXT);
        CREATE TABLE admin_setup(token_hash TEXT);
        INSERT INTO stations VALUES ('XX.TEST.');
        INSERT INTO events VALUES ('event', '{}');
        INSERT INTO picks VALUES ('pick','event','/data/seismicx/runtime/runs/a.mseed');
        INSERT INTO jobs VALUES ('job','queued',NULL,'{"path":"/data/seismicx/runtime/picks.csv"}');
        INSERT INTO audit VALUES (1, '/data/seismicx/runtime/original-evidence');
        INSERT INTO admin_account VALUES ('operator','hashed-secret');
        INSERT INTO admin_sessions VALUES ('old-session');
        INSERT INTO admin_users VALUES ('u1','operator','owner','digest:/data/seismicx');
        INSERT INTO admin_user_sessions VALUES ('new-session');
        INSERT INTO admin_setup VALUES ('setup-code-hash');
        INSERT INTO state VALUES ('npu','{"backend":"BM1684X"}');
        """)
        config = {"revision": 7, "config": {"system": {"broadcast_llm_provider": "cloud"}, "phase": {"p_threshold": 0.7}}}
        db.execute("INSERT INTO state VALUES ('runtime:configuration',?)", (json.dumps(config),))
    counts = migrate(path, "/data/seismicx", "/Users/operator/SeismicX")
    assert counts == {"stations": 1, "events": 1, "picks": 1, "jobs": 1, "audit": 1}
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT waveform_path FROM picks").fetchone()[0] == "/Users/operator/SeismicX/runtime/runs/a.mseed"
        assert json.loads(db.execute("SELECT payload FROM jobs").fetchone()[0])["path"] == "/Users/operator/SeismicX/runtime/picks.csv"
        assert db.execute("SELECT status FROM jobs").fetchone()[0] == "queued"
        assert db.execute("SELECT before_json FROM audit").fetchone()[0] == "/data/seismicx/runtime/original-evidence"
        assert db.execute("SELECT * FROM admin_account").fetchone() == ("operator", "hashed-secret")
        assert db.execute("SELECT count(*) FROM admin_sessions").fetchone()[0] == 0
        assert db.execute("SELECT * FROM admin_users").fetchone() == ("u1", "operator", "owner", "digest:/data/seismicx")
        assert db.execute("SELECT count(*) FROM admin_user_sessions").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM admin_setup").fetchone()[0] == 0
        assert not db.execute("SELECT value FROM state WHERE key='npu'").fetchone()
        migrated = json.loads(db.execute("SELECT value FROM state WHERE key='runtime:configuration'").fetchone()[0])
        assert migrated["revision"] == 8
        assert migrated["config"]["phase"]["p_threshold"] == 0.7
        assert migrated["config"]["system"]["broadcast_llm_provider"] == "cloud"
        assert migrated["config"]["system"]["llm_model"] == "Qwen3-4B-MLX-4bit"
