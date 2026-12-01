"""FastAPI application factory and ASGI entrypoint."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api import router
from .config import get_settings

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description=(
            "An AI agent that investigates DevOps incidents across metrics, "
            "logs, Kubernetes, deployments and CI/CD, then reports a probable "
            "root cause with a recommended fix. Human approval required — "
            "nothing auto-executes."
        ),
    )
    app.include_router(router)
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/ui", include_in_schema=False)
    def ui() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/", tags=["system"], response_model=None)
    def root(request: Request) -> FileResponse | JSONResponse:
        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            home_file = STATIC_DIR / "home.html"
            if home_file.is_file():
                return FileResponse(home_file)
            if (STATIC_DIR / "index.html").is_file():
                return FileResponse(STATIC_DIR / "index.html")
        return JSONResponse(
            {
                "name": settings.app_name,
                "version": __version__,
                "ui": "/ui",
                "docs": "/docs",
                "investigate": "POST /investigate",
            }
        )

    return app


app = create_app()
