"""Small DB-API boundary, bounded process-local pools and explicit schema setup.

No SQL dialect guessing: call sites use standard upserts and named transaction locks.
The lexer only adapts qmark parameters and the legacy lowercase `end` identifier.
"""

import hashlib
import json
import os
import re
import threading
from contextlib import contextmanager
from psycopg import OperationalError
from psycopg_pool import ConnectionPool, PoolTimeout
from .config import settings

_lock = threading.Lock()
_pools = {}


class Row(dict):
    def __getitem__(self, key):
        return (
            list(self.values())[key]
            if isinstance(key, int)
            else super().__getitem__(key)
        )


def row_factory(cursor):
    names = [col.name for col in cursor.description] if cursor.description else []
    return lambda values: Row(zip(names, values))


# Quoted SQL values/identifiers are opaque. Literal percent signs are escaped for psycopg.
_TOKENS = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|\?|\bend\b")


def sql(query):
    return _TOKENS.sub(
        lambda m: "%s" if m[0] == "?" else '"end"' if m[0] == "end" else m[0],
        query.replace("%", "%%"),
    )


class Connection:
    postgres = True

    def __init__(self, raw):
        self.raw = raw

    def execute(self, query, params=()):
        return self.raw.execute(
            sql(query), tuple(int(x) if isinstance(x, bool) else x for x in params)
        )

    def executemany(self, query, values):
        with self.raw.cursor() as cursor:
            cursor.executemany(sql(query), values)

    def executescript(self, script):
        for query in script.replace("REAL", "DOUBLE PRECISION").split(";"):
            if query.strip():
                self.execute(query)


def pool():
    key = (os.getpid(), settings.database_url)
    with _lock:
        if key not in _pools:
            _pools[key] = ConnectionPool(
                settings.database_url,
                open=True,
                min_size=0,
                max_size=settings.database_pool_size,
                max_waiting=32,
                timeout=3,
                max_idle=60,
                reconnect_timeout=10,
                kwargs={
                    "connect_timeout": 3,
                    "row_factory": row_factory,
                    "application_name": "seismicx",
                    "prepare_threshold": None,
                },
                check=ConnectionPool.check_connection,
            )
        return _pools[key]


@contextmanager
def connection(timeout=30):
    # Pool waits, statements, and lock waits are all bounded. Callers own retry policy.
    with pool().connection(timeout=min(timeout, 3)) as raw:
        with raw.transaction():
            raw.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (str(max(1, int(timeout * 1000))),),
            )
            raw.execute(
                "SELECT set_config('lock_timeout', %s, true)",
                (str(max(1, int(min(timeout, 3) * 1000))),),
            )
            raw.execute("SET LOCAL idle_in_transaction_session_timeout = '30s'")
            yield Connection(raw)


SCHEMA_REVISION = "schema:postgresql:v1"


def _schema_is_current(db, fingerprint):
    state_exists = db.raw.execute("SELECT to_regclass('state') IS NOT NULL").fetchone()[
        0
    ]
    if not state_exists:
        return False
    revision = db.execute(
        "SELECT value FROM state WHERE key=?", (SCHEMA_REVISION,)
    ).fetchone()
    return bool(revision and revision[0] == json.dumps(fingerprint))


def initialize(schema, *, events=False):
    schema = schema.replace("REAL", "DOUBLE PRECISION")
    schema = schema.replace(
        "seq INTEGER PRIMARY KEY AUTOINCREMENT", "seq BIGSERIAL PRIMARY KEY"
    )
    schema = schema.replace(
        "id INTEGER PRIMARY KEY, entity", "id BIGSERIAL PRIMARY KEY, entity"
    )
    schema = schema.replace("size INTEGER NOT NULL", "size BIGINT NOT NULL")
    functions = EPOCH_SQL + (
        EVENT_TRIGGER_SQL + EVENT_TRIGGER_DEFINITION if events else ""
    )
    fingerprint = hashlib.sha256((schema + functions).encode()).hexdigest()
    with connection() as db:
        if _schema_is_current(db, fingerprint):
            return
        db.execute("SELECT pg_advisory_xact_lock(7105012)")
        if _schema_is_current(db, fingerprint):
            return
        db.executescript(schema)
        db.raw.execute(EPOCH_SQL)
        if events:
            db.raw.execute(EVENT_TRIGGER_SQL)
            db.raw.execute(EVENT_TRIGGER_DEFINITION)
        db.execute(
            "INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (SCHEMA_REVISION, json.dumps(fingerprint)),
        )


STORAGE_ERRORS = (OperationalError, PoolTimeout)


EPOCH_SQL = """CREATE OR REPLACE FUNCTION sx_epoch(text) RETURNS double precision
    LANGUAGE sql STABLE STRICT AS $$ SELECT extract(epoch FROM $1::timestamptz)::double precision $$"""

# Transactional event publication includes imports, manual changes and algorithm results.
EVENT_TRIGGER_SQL = """CREATE OR REPLACE FUNCTION seismicx_event_outbox() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE mid text; stamp text;
        BEGIN
          IF TG_OP = 'UPDATE' AND (to_jsonb(NEW)-'updated_at'-'provenance') = (to_jsonb(OLD)-'updated_at'-'provenance') THEN RETURN NEW; END IF;
          mid := md5(random()::text || clock_timestamp()::text || NEW.id);
          stamp := to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"');
          INSERT INTO outbox(id,subject,payload,created_at) VALUES(mid,'seismicx.event.updated',
            json_build_object('id',mid,'schema',1,'subject','seismicx.event.updated','partition_key',NEW.id,'time',stamp,
            'payload',json_build_object('event_id',NEW.id,'version',NEW.version))::text,stamp);
          RETURN NEW;
        END $$"""
EVENT_TRIGGER_DEFINITION = (
    "CREATE OR REPLACE TRIGGER event_outbox AFTER INSERT OR UPDATE ON events FOR EACH ROW "
    "EXECUTE FUNCTION seismicx_event_outbox()"
)
