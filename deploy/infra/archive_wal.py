"""PostgreSQL archive_command: durable, atomic, idempotent, refuses conflicting WAL."""

import hashlib
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile


def archive(source, destination, name):
    if not re.fullmatch(r"[A-Za-z0-9.]{1,64}", name):
        raise ValueError("Invalid WAL name")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = destination / name

    def digest(p):
        h = hashlib.sha256()
        with p.open("rb") as f:
            for b in iter(lambda: f.read(1024 * 1024), b""):
                h.update(b)
        return h.digest()

    if target.exists():
        if digest(target) != digest(source):
            raise RuntimeError("Conflicting WAL archive")
        with target.open("rb") as f:
            os.fsync(f.fileno())
        return
    with tempfile.NamedTemporaryFile(
        dir=destination, prefix=".wal-", delete=False
    ) as output:
        temporary = Path(output.name)
        with source.open("rb") as inp:
            shutil.copyfileobj(inp, output)
        output.flush()
        os.fsync(output.fileno())
    try:
        os.link(temporary, target)  # Never overwrite a previously archived record.
        fd = os.open(destination, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    archive(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
