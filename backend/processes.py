"""Executable service boundaries shared by local and production supervisors."""

from .routing import ROLES, port_for


def application_commands(python, host="127.0.0.1", port=5012):
    from .config import settings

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
            for name in ("worker", "feeds", "briefs", "storage")
        },
        "collector": [python, "-m", "backend.collector", "--mode", "seedlink"],
        "edge": [python, "-m", "backend.edge.realtime"],
        **(
            {
                **{
                    "bus-" + role: [python, "-m", "backend.bus", "--role", role]
                    for role in ("publish", "waveforms", "association", "catalog")
                },
                "metrics": [python, "-m", "backend.metrics"],
            }
            if settings.nats_url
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
