"""Disposable end-to-end isolation exercise; never opens the production database.

Starts independent modules with temporary data/credentials on alternate loopback
ports, verifies HTTPS proxy identity and durable annotations, then freezes only
analysis and checks automatic recovery. On macOS, also exercises launchd recovery.
"""

import argparse
import json
import os
from pathlib import Path
import plistlib
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def wait_for(predicate, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except (OSError, ValueError, httpx.HTTPError):
            pass
        time.sleep(0.5)
    raise TimeoutError("Isolation verification did not reach its expected state")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=25112)
    parser.add_argument("--base-port", type=int, default=25113)
    args = parser.parse_args()
    from backend.processes import application_commands, probe_for

    with tempfile.TemporaryDirectory(prefix="seismicx-isolation-") as folder:
        root = Path(folder)
        environment = {
            **os.environ,
            "SEISMICX_DATA_DIR": folder,
            "SEISMICX_AUTO_SYNC": "false",
            "SEISMICX_EDGE_ENABLED": "false",
            "SEISMICX_SERVICE_BASE_PORT": str(args.base_port),
        }
        password = secrets.token_urlsafe(24)
        initializer = "from backend.db import init_db; from backend.auth import bootstrap; import sys; init_db(); bootstrap('testoperator', sys.stdin.read())"
        subprocess.run(
            [sys.executable, "-c", initializer],
            cwd=ROOT,
            env=environment,
            input=password,
            text=True,
            check=True,
            capture_output=True,
        )
        processes, handles, installed = [], [], []
        commands = application_commands(sys.executable, "127.0.0.1", args.port)
        label = f"gui/{os.getuid()}/org.seismicx.verify-{os.getpid()}"
        try:
            for name in ("api", "review", "waveforms", "analysis", "display"):
                log = (root / (name + ".log")).open("w")
                handles.append(log)
                if name == "analysis" and sys.platform == "darwin":
                    path = root / "analysis.plist"
                    with path.open("wb") as handle:
                        plistlib.dump(
                            {
                                "Label": label.split("/")[-1],
                                "ProgramArguments": commands[name],
                                "WorkingDirectory": str(ROOT),
                                "EnvironmentVariables": environment,
                                "RunAtLoad": True,
                                "KeepAlive": True,
                                "ThrottleInterval": 2,
                                "ExitTimeOut": 2,
                                "StandardOutPath": str(root / "analysis.log"),
                                "StandardErrorPath": str(root / "analysis.log"),
                            },
                            handle,
                        )
                    subprocess.run(
                        ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)],
                        check=True,
                        capture_output=True,
                    )
                    installed.append(label)
                else:
                    processes.append(
                        subprocess.Popen(
                            commands[name],
                            cwd=ROOT,
                            env=environment,
                            stdout=log,
                            stderr=log,
                            start_new_session=True,
                        )
                    )
            if sys.platform == "darwin":
                config = root / "watchdog.json"
                config.write_text(
                    json.dumps(
                        {
                            "data_dir": folder,
                            "services": {
                                "analysis": {
                                    "label": label,
                                    "probe": probe_for(
                                        "analysis", args.base_port, args.port
                                    ),
                                }
                            },
                        }
                    )
                )
                log = (root / "watchdog.log").open("w")
                handles.append(log)
                processes.append(
                    subprocess.Popen(
                        [
                            sys.executable,
                            "-m",
                            "backend.watchdog",
                            "--config",
                            str(config),
                        ],
                        cwd=ROOT,
                        env=environment,
                        stdout=log,
                        stderr=log,
                        start_new_session=True,
                    )
                )

            def pid(name):
                return json.loads((root / "heartbeats" / (name + ".json")).read_text())[
                    "pid"
                ]

            with httpx.Client(
                base_url=f"http://127.0.0.1:{args.port}",
                timeout=5,
                trust_env=False,
                headers={
                    "Host": "isolation.example:5012",
                    "X-Forwarded-Proto": "https",
                    "Origin": "https://isolation.example:5012",
                },
            ) as client:
                wait_for(lambda: client.get("/api/ready").status_code == 200)
                wait_for(lambda: client.get("/api/auth/session").status_code == 200)
                login = client.post(
                    "/api/auth/login",
                    json={"username": "testoperator", "password": password},
                )
                assert login.status_code == 200, (login.status_code, login.text)
                assert "Secure" in login.headers["set-cookie"]
                token = login.cookies["seismicx_admin"]
                client.headers.update(
                    {
                        "Cookie": "seismicx_admin=" + token,
                        "X-CSRF-Token": login.json()["csrf"],
                    }
                )
                event = client.post(
                    "/api/events",
                    json={
                        "origin_time": "2026-01-01T00:00:00Z",
                        "latitude": 30,
                        "longitude": 100,
                        "depth_km": 10,
                    },
                ).json()
                assert "id" in event, event
                station = client.post(
                    "/api/stations",
                    json={
                        "network": "XX",
                        "station": "ISOTEST",
                        "latitude": 30,
                        "longitude": 100,
                    },
                ).json()
                pick = client.post(
                    f"/api/events/{event['id']}/picks",
                    json={
                        "station_id": station["id"],
                        "phase": "Pg",
                        "time": "2026-01-01T00:00:10Z",
                        "reason": "isolation verification",
                    },
                )
                assert pick.status_code == 200, pick.text
                detail = client.get("/api/events/" + event["id"])
                assert (
                    detail.status_code == 200
                    and detail.json()["picks"][0]["phase"] == "Pg"
                )
                # Identity must not leak through shared upstream connection pools.
                with httpx.Client(
                    base_url=str(client.base_url), trust_env=False
                ) as anonymous:
                    assert (
                        anonymous.get("/api/auth/session").json()["authenticated"]
                        is False
                    )
                    assert anonymous.get("/api/settings").status_code == 401
                assert (
                    client.post("/api/analysis", json={"use_llm": False}).status_code
                    == 200
                )
                before = {
                    name: pid(name)
                    for name in ("api", "review", "waveforms", "display", "analysis")
                }
                if sys.platform == "darwin":
                    started = time.monotonic()
                    os.kill(before["analysis"], signal.SIGSTOP)
                    # A frozen analysis process leaves review, catalogue and display responsive.
                    assert client.get("/").status_code == 200
                    assert client.get("/api/events/" + event["id"]).status_code == 200
                    assert client.get("/api/settings").status_code == 200
                    replacement = wait_for(
                        lambda: pid("analysis")
                        if pid("analysis") != before["analysis"]
                        else None
                    )
                    wait_for(
                        lambda: client.post(
                            "/api/analysis", json={"use_llm": False}
                        ).status_code
                        == 200
                    )
                    for name in ("api", "review", "waveforms", "display"):
                        assert pid(name) == before[name], (
                            name + " unexpectedly restarted"
                        )
                    result = {
                        "launchd_hang_recovery_seconds": round(
                            time.monotonic() - started, 2
                        ),
                        "analysis_pid_changed": replacement != before["analysis"],
                        "other_module_pids_unchanged": True,
                    }
                else:
                    result = {"launchd_test": "macOS only"}
                assert (
                    client.get("/api/events/" + event["id"]).json()["picks"][0]["id"]
                    == pick.json()["id"]
                )
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "https_cookie_csrf": True,
                            "anonymous_isolation": True,
                            "durable_annotation": True,
                            **result,
                        },
                        indent=2,
                    )
                )
        except Exception:
            for name in (
                "api",
                "review",
                "waveforms",
                "analysis",
                "display",
                "watchdog",
            ):
                path = root / (name + ".log")
                if path.exists():
                    print(name + ": " + path.read_text()[-1800:], file=sys.stderr)
            raise
        finally:
            for item in installed:
                subprocess.run(
                    ["launchctl", "bootout", item], capture_output=True, timeout=20
                )
            for process in processes:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            for process in processes:
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
            for handle in handles:
                handle.close()


if __name__ == "__main__":
    main()
