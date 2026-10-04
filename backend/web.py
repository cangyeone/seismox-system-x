"""Display assets have no database, scientific computation or model dependency."""

from fastapi import Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from .config import ROOT


def mount_web(app):
    for name in ("assets", "cesium"):
        if (ROOT / "dist" / name).is_dir():
            app.mount(
                "/" + name, StaticFiles(directory=ROOT / "dist" / name), name=name
            )

    @app.get("/map-cache-worker.js")
    @app.get("/map-cache-policy.js")
    async def map_cache_script(request: Request):
        return FileResponse(
            ROOT / "public" / request.url.path.lstrip("/"),
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    @app.get("/map-sources.html")
    def sources():
        return FileResponse(ROOT / "public/map-sources.html")

    @app.get("/world.geojson")
    def world():
        return FileResponse(ROOT / "public/world.geojson")

    @app.get("/plates.geojson")
    def plates():
        return FileResponse(ROOT / "public/plates.geojson")

    @app.get("/admin")
    @app.get("/")
    def index():
        if (ROOT / "dist/index.html").exists():
            return FileResponse(ROOT / "dist/index.html")
        return {"message": "运行 npm run build 构建界面"}
