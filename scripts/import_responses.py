"""Register immutable StationXML for magnitude workers; no private files enter Git."""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--inventory")
    source.add_argument("--use-fdsn", action="store_true")
    args = p.parse_args()
    from backend.db import init_db
    from backend.magnitude_io import import_inventory

    init_db()
    if args.use_fdsn:
        from backend.db import connect

        with connect() as db:
            db.execute("DELETE FROM state WHERE key='magnitude:inventory'")
        print("Future magnitude tasks use FDSN responses")
        raise SystemExit(0)
    result = import_inventory(args.inventory)
    print("StationXML registered; SHA-256: " + result["sha256"])
