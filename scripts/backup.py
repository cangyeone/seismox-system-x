"""Create a verified SQLite snapshot; waveform files need a separate stopped-writer copy."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def backup(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if not source.is_file():
        raise ValueError("Source database does not exist")
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    target = destination / "seismicx.sqlite3"
    # Metadata snapshot may contain password hashes and private configuration.
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with (
        sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as src,
        sqlite3.connect(target) as dst,
    ):
        src.backup(dst, pages=256, sleep=0.05)
        if (
            dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or dst.execute("PRAGMA foreign_key_check").fetchall()
        ):
            raise RuntimeError("Backup integrity check failed")
        tables = {
            r[0]
            for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        counts = {
            name: dst.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            for name in ("stations", "events", "picks", "audit")
            if name in tables
        }
    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "counts": counts,
        "scope": "database-only",
        "files_required": ["runs", "edge-runs", "waveforms", "map-tiles"],
        "note": "Full recovery requires matching waveform files and private .env; see docs/运行与部署说明.md.",
    }
    (destination / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    )
    return manifest


if __name__ == "__main__":
    from backend.config import settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="New backup directory; never overwrites",
    )
    args = parser.parse_args()
    print(
        json.dumps(
            backup(settings.data_dir / "seismicx.sqlite3", args.output),
            ensure_ascii=False,
        )
    )
