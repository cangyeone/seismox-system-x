"""Export a fixed-length, dynamic-batch v3 JIT from the pinned catalog model."""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.edge.batch_model import export_model

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--length", type=int, default=10240)
    parser.add_argument("--raw-only", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    export_model(args.output, args.length, not args.raw_only)
    print(f"Saved {args.output}: [B,3,{args.length}] → [B,5,{args.length}]")
