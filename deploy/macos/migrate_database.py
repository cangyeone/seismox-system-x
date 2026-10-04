"""Relocate a stopped SQLite backup and configure its new Mac deployment."""

import argparse
import json
from pathlib import Path
import sqlite3
from datetime import datetime, timezone


def migrate(database, source_root, target_root, benchmark=None):
    with sqlite3.connect(database) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            if table == "audit" or table.startswith(("admin_", "login_", "stream_", "association_")):  # Preserve the historical audit evidence verbatim.
                continue
            columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")') if r[2].upper() == "TEXT"]
            for column in columns:
                db.execute(
                    f'UPDATE "{table}" SET "{column}"=replace("{column}",?,?) WHERE instr("{column}",?)>0',
                    (source_root, target_root, source_root),
                )
        saved = db.execute("SELECT value FROM state WHERE key='runtime:configuration'").fetchone()
        if saved:
            value = json.loads(saved[0])
            value["config"]["system"].update({
                "platform_name": "SeismicX Mac mini",
                "llm_base_url": "http://127.0.0.1:8012/v1",
                "llm_model": "Qwen3-4B-MLX-4bit",
                "llm_context_tokens": 7900,
                "llm_output_tokens": 768,
            })
            value["revision"] += 1
            value["updated_at"] = datetime.now(timezone.utc).isoformat()
            db.execute("UPDATE state SET value=? WHERE key='runtime:configuration'", (json.dumps(value, ensure_ascii=False),))
        db.execute("DELETE FROM state WHERE key IN ('edge','npu','llm','edge-benchmark','worker','collector') OR key LIKE 'collector:%'")
        if benchmark:
            db.execute("INSERT OR REPLACE INTO state VALUES ('edge-benchmark',?)", (json.dumps(benchmark),))
        for table in ("admin_sessions", "admin_user_sessions", "admin_setup", "stream_nodes", "stream_leases"):
            if table in tables:
                db.execute(f"DELETE FROM {table}")
        db.execute("UPDATE jobs SET status='failed',error='服务器迁移时任务中断，请重试' WHERE status='running'")
        counts = {t: db.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in ("stations", "events", "picks", "jobs", "audit")}
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("--source-root", default="/data/seismicx")
    parser.add_argument("--target-root", required=True)
    parser.add_argument("--benchmark", type=Path)
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("Copy a consistent source database backup first")
    benchmark = json.loads(args.benchmark.read_text()) if args.benchmark else None
    print(json.dumps(migrate(args.database, args.source_root, args.target_root, benchmark)))
