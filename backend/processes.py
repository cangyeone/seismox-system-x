"""Executable service boundaries shared by local and production supervisors."""

from .routing import ROLES, port_for


def application_commands(python, host="127.0.0.1", port=5012):
    from .config import settings
    from .message_bus import enabled as message_bus_enabled

    return {
        "display": [
            python,
            "-m",
            "uvicorn",
            "backend.gateway:app",
            "--host",
            host,
            "--port",
            str(port),
            "--no-access-log",
            "--timeout-graceful-shutdown",
            "15",
        ],
        **{
            role: [python, "-m", "backend.api_server", "--role", role] for role in ROLES
        },
        **{
            name: [python, "-m", "backend." + name]
            for name in ("feeds", "briefs", "storage")
        },
        "worker": [
            python,
            "-m",
            "backend.worker",
            "--kinds",
            "detect",
            "relocate",
            "sync",
        ],
        "magnitude": [
            python,
            "-m",
            "backend.worker",
            "--id",
            "magnitude",
            "--kinds",
            "magnitude",
        ],
        "archive": [python, "-m", "backend.waveform_archive"],
        "quality": [
            python,
            "-m",
            "backend.worker",
            "--id",
            "quality",
            "--kinds",
            "quality",
        ],
        "refinement": [
            python,
            "-m",
            "backend.worker",
            "--id",
            "refinement",
            "--kinds",
            "refine",
        ],
        "training": [
            python,
            "-m",
            "backend.worker",
            "--id",
            "training",
            "--kinds",
            "dataset",
            "train",
        ],
        "collector": [python, "-m", "backend.collector", "--mode", "seedlink"],
        **(
            {"backfill": [python, "-m", "backend.backfill"]}
            if settings.backfill_enabled
            else {}
        ),
        "edge": [python, "-m", "backend.edge.realtime"],
        "edge-association": [python, "-m", "backend.edge.stream_association"],
        **(
            {
                **{
                    "bus-" + role: [python, "-m", "backend.bus", "--role", role]
                    for role in ("publish", "waveforms", "association", "catalog")
                },
                "metrics": [python, "-m", "backend.metrics"],
            }
            if message_bus_enabled()
            else {}
        ),
    }


def probe_for(name, base_port, display_port):
    if name in ROLES:
        return f"http://127.0.0.1:{port_for(name, base_port)}/internal/health"
    if name == "display":
        return f"http://127.0.0.1:{display_port}/api/health"
    if name == "model":
        return "http://127.0.0.1:8012/health"
    return None
