from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import ORJSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .api_admin import router as admin_router
from .api_auth import router as auth_router
from .api_user import router as user_router
from .bot import queue_telegram_update, setup_bot, shutdown_bot
from .config import get_settings
from .database import SessionLocal
from .seed import cleanup_transient_data, initialize_database

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)
settings = get_settings()


async def maintenance_loop() -> None:
    while True:
        await asyncio.sleep(3600)
        try:
            await asyncio.to_thread(cleanup_transient_data)
        except Exception:  # noqa: BLE001
            logger.exception("Davriy ma'lumot tozalash bajarilmadi")


@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ANN201, ARG001
    await asyncio.to_thread(initialize_database)
    await setup_bot()
    maintenance_task = asyncio.create_task(maintenance_loop())
    try:
        yield
    finally:
        maintenance_task.cancel()
        await asyncio.gather(maintenance_task, return_exceptions=True)
        await shutdown_bot()


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    default_response_class=ORJSONResponse,
    docs_url="/api/docs" if settings.debug else None,
    redoc_url=None,
    lifespan=lifespan,
)

origins = settings.allowed_origins or [settings.normalized_webapp_url]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Telegram-Bot-Api-Secret-Token"],
)
trusted_hosts = settings.trusted_hosts or ["*"]
app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_hosts)
app.add_middleware(GZipMiddleware, minimum_size=1000)

app.include_router(auth_router)
app.include_router(user_router)
app.include_router(admin_router)


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(request: Request, exc: SQLAlchemyError) -> ORJSONResponse:
    logger.error(
        "Baza amali bajarilmadi: %s %s",
        request.method,
        request.url.path,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return ORJSONResponse(status_code=503, content={"detail": "Ma'lumotlar bazasi vaqtincha band. Bir ozdan keyin qayta urinib ko‘ring."})


@app.middleware("http")
async def uptime_head_middleware(request: Request, call_next):  # noqa: ANN001, ANN201
    if request.method == "HEAD" and request.url.path in {"/", "/health"}:
        return Response(status_code=200)
    started_at = perf_counter()
    request_id = request.headers.get("X-Request-ID") or uuid4().hex[:16]
    response = await call_next(request)
    elapsed_ms = round((perf_counter() - started_at) * 1000)
    path = request.url.path
    response.headers["Server-Timing"] = f"app;dur={elapsed_ms}"
    response.headers["X-Request-ID"] = request_id
    if elapsed_ms >= 2000:
        logger.warning("Sekin HTTP so'rov: request_id=%s %s %s status=%s duration_ms=%s", request_id, request.method, path, response.status_code, elapsed_ms)
    if "/assets/" in path:
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path.endswith((".png", ".jpg", ".webp", ".woff2")):
        response.headers["Cache-Control"] = "public, max-age=86400"
    elif path.startswith(("/app", "/admin")):
        response.headers["Cache-Control"] = "no-cache"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.url.scheme == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if path.startswith("/admin"):
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
        )
    return response


@app.get("/api/health")
def health() -> dict:
    with SessionLocal() as db:
        db.execute(text("SELECT 1"))
    return {"status": "ok", "service": settings.app_name}


@app.head("/api/health", include_in_schema=False)
def health_head() -> Response:
    with SessionLocal() as db:
        db.execute(text("SELECT 1"))
    return Response(status_code=200)


@app.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
def uptime_health() -> Response:
    return Response(content="OK", media_type="text/plain", status_code=200)


@app.post("/api/telegram/webhook", include_in_schema=False)
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict:
    if not settings.bot_token:
        raise HTTPException(status_code=503, detail="Bot sozlanmagan")
    if not settings.webhook_secret or x_telegram_bot_api_secret_token != settings.webhook_secret:
        raise HTTPException(status_code=403, detail="Webhook secret noto'g'ri")
    payload = await request.json()
    await queue_telegram_update(payload)
    return {"ok": True}


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False, response_model=None)
def root(request: Request) -> Response:
    if request.method == "HEAD":
        return Response(status_code=200)
    return RedirectResponse(url="/app/")


static_root = Path("static")
user_static = static_root / "user"
admin_static = static_root / "admin"

if user_static.exists():
    app.mount("/app", StaticFiles(directory=user_static, html=True), name="user-app")
else:
    logger.warning("User frontend build topilmadi: %s", user_static)

if admin_static.exists():
    app.mount("/admin", StaticFiles(directory=admin_static, html=True), name="admin-app")
else:
    logger.warning("Admin frontend build topilmadi: %s", admin_static)
