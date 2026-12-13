"""FastAPI application factory and ASGI entrypoint."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api import router
from .config import get_settings
from .jobs import JobQueueUnavailable
from .store import ReportConcurrencyError, ReportStoreUnavailable


def _resolve_frontend_dir() -> Path:
    env_dir = os.environ.get("AEGIS_FRONTEND_DIR")
    if env_dir:
        return Path(env_dir)
    candidates = [
        Path(__file__).resolve().parents[3] / "frontend",
        Path.cwd() / "frontend",
        Path(__file__).resolve().parent / "frontend",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


FRONTEND_DIR = _resolve_frontend_dir()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description=(
            "AEGIS — Evidence-Grounded Root-Cause Intelligence for Cloud-Native Systems. "
            "Investigates metrics, logs, OpenTelemetry traces, Kubernetes rollouts, "
            "and deployments; validates fixes with ML-selected regression tests; "
            "and enforces human-controlled remediation approval."
        ),
    )
    app.include_router(router)

    @app.exception_handler(ReportStoreUnavailable)
    async def report_storage_unavailable(_: Request, exc: ReportStoreUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(JobQueueUnavailable)
    async def job_queue_unavailable(_: Request, exc: JobQueueUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(ReportConcurrencyError)
    async def report_concurrency_conflict(_: Request, exc: ReportConcurrencyError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Validation inputs can include credentials copied from an alert.
        details = [
            {key: error[key] for key in ("loc", "msg", "type")}
            for error in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": details})

    frontend_dir = _resolve_frontend_dir()
    if frontend_dir.is_dir():
        app.mount("/static", StaticFiles(directory=frontend_dir), name="static")

    @app.get("/ui", include_in_schema=False)
    def ui() -> FileResponse:
        return FileResponse(_resolve_frontend_dir() / "index.html")

    @app.get("/", tags=["system"], response_model=None)
    def root(request: Request) -> FileResponse | JSONResponse:
        accept = request.headers.get("accept", "")
        fdir = _resolve_frontend_dir()
        if "text/html" in accept:
            home_file = fdir / "home.html"
            if home_file.is_file():
                return FileResponse(home_file)
            if (fdir / "index.html").is_file():
                return FileResponse(fdir / "index.html")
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
