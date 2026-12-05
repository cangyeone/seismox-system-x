"""Explicit composition of HTTP adapters; never discover routes via another app."""

from importlib import import_module
from ..routing import ROLES

MODULES = {
    "api": "catalog",
    "review": "review",
    "waveforms": "waveforms",
    "analysis": "analysis",
}


def routers(role):
    if role not in ROLES:
        raise ValueError("Unknown API module")
    result = [import_module("backend.http." + MODULES[role]).router]
    if role == "api":
        result.append(import_module("backend.map_tiles").router)
    elif role == "review":
        result.append(import_module("backend.auth").router)
        result.append(import_module("backend.http.science").router)
        result.append(import_module("backend.http.zhihu_review").router)
    return result


def install_routes(app, role):
    for router in routers(role):
        app.include_router(router)
