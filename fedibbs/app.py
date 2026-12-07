from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import __version__
from .ap import wants_activitypub
from .ap.delivery import worker
from .ap.routes import router as ap_router
from .config import settings
from .db import SessionLocal, init_db
from .services import ServiceError
from .web.deps import LoginRequired, current_user, render
from .web.routes import router as web_router

log = logging.getLogger("fedibbs")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if settings.run_delivery:
        worker.start()
    log.info("fedibbs %s serving %s", __version__, settings.base_url)
    yield
    if settings.run_delivery:
        worker.stop()


def _setup_logging() -> None:
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False


def create_app() -> FastAPI:
    _setup_logging()
    app = FastAPI(title="fedibbs", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret,
        session_cookie="fedibbs_session",
        same_site="lax",
        https_only=settings.secure_cookies,
        max_age=60 * 60 * 24 * 30,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src * data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'",
        )
        return response

    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    app.include_router(ap_router)
    app.include_router(web_router)

    def _user(request: Request):
        db = SessionLocal()
        try:
            return current_user(request, db)
        finally:
            db.close()

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired):
        return RedirectResponse(f"/login?next={quote(request.url.path)}", status_code=303)

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError):
        return render(request, "error.html", _user(request), status_code=exc.status, message=exc.message)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if wants_activitypub(request.headers.get("accept")) or request.method == "POST" and \
                request.url.path.endswith("inbox") or request.url.path.startswith(("/.well-known", "/nodeinfo")):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        message = exc.detail if isinstance(exc.detail, str) else "Error"
        return render(request, "error.html", _user(request), status_code=exc.status_code, message=message)

    return app


app = create_app()
