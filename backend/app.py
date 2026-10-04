"""Optional aggregate application for compatibility; production owns one role per process."""

from fastapi import FastAPI
from .http.registry import install_routes
from .http.resources import resources as lifespan
from .http.security import install_security
from .routing import ROLES
from .web import mount_web
from .version import VERSION

app = FastAPI(
    title="SeismicX 自动编目平台",
    version=VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
install_security(app)
for role in ROLES:
    install_routes(app, role)
mount_web(app)
