"""Manage separately trained travel-time models; imports never activate a production model."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    train = sub.add_parser(
        "train",
        help="Train a new model from xr/xs/tp/ts NPZ and an explicit contract JSON",
    )
    for flag in ("pairs", "contract", "output"):
        train.add_argument("--" + flag, required=True)
    train.add_argument("--validation")
    train.add_argument("--epochs", type=int, default=20)
    train.add_argument("--hidden-dim", type=int, default=128)
    train.add_argument("--batch-size", type=int, default=256)
    train.add_argument("--lr", type=float, default=1e-4)
    train.add_argument("--seed", type=int, default=93017)
    train.add_argument("--device", choices=["cpu", "mps", "cuda"], default="cpu")
    ev = sub.add_parser("evaluate")
    for flag in ("checkpoint", "pairs", "output"):
        ev.add_argument("--" + flag, required=True)
    ev.add_argument("--device", choices=["cpu", "mps", "cuda"], default="cpu")
    ev.add_argument("--batch-size", type=int, default=256)
    conv = sub.add_parser(
        "convert-upstream",
        help="Wrap compatible upstream projected weights with their verified geometry",
    )
    conv.add_argument("--checkpoint", required=True)
    conv.add_argument("--geometry")
    conv.add_argument(
        "--phase-definition", choices=["first_arrival", "unspecified"], required=True
    )
    conv.add_argument("--output", required=True)
    layered = sub.add_parser(
        "create-layered",
        help="Create an IASP91 regional layered P/S model without training",
    )
    layered.add_argument(
        "--contract", help="Optional regional or projected contract JSON"
    )
    layered.add_argument("--output", required=True)
    imp = sub.add_parser(
        "import", help="Register an immutable model ID in this deployment"
    )
    imp.add_argument("--checkpoint", required=True)
    imp.add_argument("--id", required=True)
    imp.add_argument("--name", required=True)
    sub.add_parser("list")
    pred = sub.add_parser(
        "predict",
        help="Input JSON: receiver/source (N,3) arrays in the checkpoint coordinate units",
    )
    pred.add_argument("--checkpoint", required=True)
    pred.add_argument("--input", required=True)
    pred.add_argument("--output", required=True)
    args = p.parse_args()
    if args.command in ("train", "evaluate", "convert-upstream"):
        from backend.location import training

        training.load()
        getattr(training, args.command.replace("-", "_"))(args)
    elif args.command == "create-layered":
        import torch
        from backend.location.contract import ModelContract
        from backend.location.models import make_model

        values = (
            json.loads(Path(args.contract).read_text())
            if args.contract
            else {
                "coordinate_mode": "geographic",
                "source_bounds": [[-180, 180], [-88.9, 88.9], [0, 70]],
                "receiver_bounds": [[-180, 180], [-88.9, 88.9], [-10, 10]],
            }
        )
        contract = ModelContract.model_validate(
            {
                **values,
                "layer_profile": "iasp91-crust-mantle-v1",
                "phase_definition": "first_arrival",
            }
        )
        model = make_model(contract, 0)
        destination = Path(args.output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as output:
            torch.save(
                {
                    "format": "seismicx-travel-time-v1",
                    "architecture": contract.architecture,
                    "contract": contract.model_dump(mode="json"),
                    "model_state": model.state_dict(),
                },
                output,
            )
    elif args.command in ("import", "list"):
        from backend.db import init_db
        from backend.location.registry import register, listing

        init_db()
        if args.command == "import":
            model = register(args.checkpoint, args.id, args.name)
            print(
                json.dumps(
                    {k: model[k] for k in ("id", "name", "sha256", "architecture")},
                    ensure_ascii=False,
                )
            )
        else:
            print(json.dumps(listing(), ensure_ascii=False, indent=2))
    else:
        from backend.location.models import load_checkpoint, predict

        model, contract, _ = load_checkpoint(args.checkpoint)
        data = json.loads(Path(args.input).read_text())
        result = predict(model, contract, data["receiver"], data["source"])
        Path(args.output).write_text(
            json.dumps(
                {
                    "coordinate_mode": contract.coordinate_mode,
                    "input_units": contract.units,
                    "output_phases": ["P", "S"],
                    "output_units": "s",
                    "travel_times": result.tolist(),
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
