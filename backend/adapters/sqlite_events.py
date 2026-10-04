"""SQLite emits the same event outbox contract as the PostgreSQL trigger."""


def install(transaction):
    columns = [
        row[1]
        for row in transaction.execute("PRAGMA table_info(events)")
        if row[1] not in {"updated_at", "provenance"}
    ]
    changed = " OR ".join(f'NEW."{column}" IS NOT OLD."{column}"' for column in columns)
    for action in ("INSERT", "UPDATE"):
        condition = " WHEN " + changed if action == "UPDATE" else ""
        transaction.executescript(f"""
        CREATE TRIGGER IF NOT EXISTS event_outbox_{action.lower()} AFTER {action} ON events{condition}
        BEGIN
          INSERT INTO outbox(id,subject,payload,created_at)
          SELECT mid,'seismicx.event.updated',json_object('id',mid,'schema',1,
            'subject','seismicx.event.updated','partition_key',NEW.id,'time',stamp,
            'payload',json_object('event_id',NEW.id,'version',NEW.version)),stamp
          FROM (SELECT lower(hex(randomblob(16))) AS mid,strftime('%Y-%m-%dT%H:%M:%fZ','now') AS stamp);
        END;
        """)
