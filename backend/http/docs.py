"""Authenticated documentation composes schemas lazily, outside module startup."""

from functools import lru_cache
from fastapi import FastAPI
from fastapi.openapi.docs import get_swagger_ui_html
from ..routing import ROLES
from .registry import install_routes
from ..version import VERSION


def documentation():
    return get_swagger_ui_html(
        openapi_url="/api/admin/openapi.json", title="SeismicX API"
    )


@lru_cache(maxsize=1)
def schema():
    # No lifespan is entered: documentation does not start resources or consumers.
    from ..gateway import dashboard

    app = FastAPI(
        title="SeismicX 自动编目平台",
        version=VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    for role in ROLES:
        install_routes(app, role)
    app.add_api_route("/api/dashboard", dashboard, methods=["GET"])
    return app.openapi()


@lru_cache(maxsize=1)
def contract():
    from .contracts import enrich

    return enrich(schema())
