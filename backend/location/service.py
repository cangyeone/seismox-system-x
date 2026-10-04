"""Uniform grid/Bayesian entry point; heavyweight inference stays in a child process."""

import json
import os
import subprocess
import sys
from ..runtime_settings import location_args


def locate(*, picks, stations, velocity, work, data, run_skill):
    values = data["_configuration"]["config"]["location"]
    if values["method"] == "grid":
        run_skill(
            [
                "locate",
                "--method",
                "grid",
                "-p",
                picks,
                "-s",
                stations,
                "-v",
                velocity,
                "-o",
                work / "located.csv",
                *location_args(data),
            ],
            work,
        )
        from ..algorithms import read_csv

        return read_csv(work / "located.csv")
    request = {
        "values": values,
        "model": data["_location_model"],
        "picks": str(picks),
        "stations": str(stations),
        "output": str(work / "bayes"),
    }
    path = work / "location-request.json"
    path.write_text(json.dumps(request, ensure_ascii=False))
    command = [sys.executable, "-m", "backend.location.runner", "--request", str(path)]
    with (work / "commands.jsonl").open("a") as handle:
        handle.write(json.dumps(command) + "\n")
    with (work / "engine.log").open("a") as log:
        try:
            result = subprocess.run(
                command,
                stdout=log,
                stderr=log,
                timeout=900,
                env={**os.environ, "OMP_NUM_THREADS": "2", "MKL_NUM_THREADS": "2"},
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                "贝叶斯定位超过 15 分钟限额；请减少每批事件数或采样数"
            ) from exc
    if result.returncode:
        raise RuntimeError(
            "贝叶斯定位失败："
            + (work / "engine.log").read_text(errors="replace")[-2000:]
        )
    result = json.loads((work / "bayes/results.json").read_text())
    from ..algorithms import write_csv

    if result:
        write_csv(
            work / "located.csv",
            [
                {
                    **row,
                    "location_detail": json.dumps(
                        row["location_detail"], ensure_ascii=False
                    ),
                }
                for row in result
            ],
        )
    return result


def method(data, *, automatic=False):
    if data["_configuration"]["config"]["location"]["method"] == "bayes":
        return ("PNSN v3 → Python REAL → " if automatic else "") + "Bayes Location"
    return (
        "PNSN v3 → Python REAL → grid" if automatic else "SeismicX grid / current picks"
    )


def model_name(data):
    return (
        data["_location_model"]["name"]
        if data.get("_location_model")
        else data["velocity_name"]
    )
