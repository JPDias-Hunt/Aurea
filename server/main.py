import logging
import mimetypes
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config, db, logging_setup
from .errors import ApiError
from .routes import auth, data, households
from .scheduler import Scheduler

logging_setup.setup(config.LOG_LEVEL)
# Don't trust the OS registry: on Windows .js can be registered as text/plain, which the browser
# then refuses to execute (we send X-Content-Type-Options: nosniff).
for _ext, _type in ((".js", "text/javascript"), (".css", "text/css"), (".svg", "image/svg+xml"),
                    (".webmanifest", "application/manifest+json"), (".png", "image/png"),
                    (".html", "text/html")):
    mimetypes.add_type(_type, _ext)
log = logging.getLogger("fm.http")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    app.state.scheduler = None
    if config.SCHEDULER_ENABLED:
        app.state.scheduler = Scheduler(config.SCHEDULER_INTERVAL_SECONDS)
        app.state.scheduler.start()
    yield
    if app.state.scheduler:
        app.state.scheduler.stop()


app = FastAPI(title="Finance Manager", version="1.0.0", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(households.router)
app.include_router(data.router)


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(exc.body(), status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    details = [{"field": ".".join(str(p) for p in e["loc"][1:]), "message": e["msg"]} for e in exc.errors()]
    return JSONResponse({"error": {"code": "validation_error", "message": "Invalid request.",
                                   "details": details}}, status_code=422)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    rid = getattr(request.state, "request_id", "-")
    log.exception("unhandled error", extra={"request_id": rid, "path": request.url.path})
    return JSONResponse({"error": {"code": "internal_error", "message": "Something went wrong.",
                                   "request_id": rid}}, status_code=500)


@app.middleware("http")
async def request_middleware(request: Request, call_next):
    rid = request.headers.get("x-request-id", "")[:64] or uuid.uuid4().hex[:16]
    request.state.request_id = rid
    start = time.monotonic()
    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if not request.url.path.startswith("/api"):
        response.headers["Content-Security-Policy"] = CSP
    else:
        response.headers["Cache-Control"] = "no-store"
    log.info("request", extra={"request_id": rid, "method": request.method, "path": request.url.path,
                               "status": response.status_code,
                               "duration_ms": int((time.monotonic() - start) * 1000)})
    return response


@app.get("/healthz", include_in_schema=False)
def healthz():
    ok = True
    try:
        db.ping()
    except Exception:
        ok = False
    sched = app.state.scheduler.health() if app.state.scheduler else {"enabled": False}
    healthy = ok and not sched.get("stale", False)
    return JSONResponse({"status": "ok" if healthy else "degraded", "database": ok, "scheduler": sched},
                        status_code=200 if healthy else 503)


if WEB_DIR.exists():
    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/sw.js", include_in_schema=False)
    def service_worker():
        return FileResponse(WEB_DIR / "sw.js", media_type="text/javascript",
                            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})

    app.mount("/", StaticFiles(directory=WEB_DIR), name="web")
