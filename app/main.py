from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.api.routes import router
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.exceptions import TutorOpsError
from app.mcp.http_transport import mcp_http_router

WEB_DIR = Path(__file__).resolve().parent / "web"

app = FastAPI(
    title="TutorOps Agent API",
    version="0.4.0",
    description="中小型教培机构智能排课、混合检索 RAG、MCP Streamable HTTP 与可控 AI Agent 工作台",
)

_raw_origins = [o.strip() for o in settings.cors_allowed_origins.split(",") if o.strip()]
_allow_all_origins = _raw_origins == ["*"] or not _raw_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if _allow_all_origins else _raw_origins,
    allow_credentials=not _allow_all_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def disable_stale_static_cache(request: Request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


@app.exception_handler(TutorOpsError)
async def tutor_ops_exception_handler(_request: Request, exc: TutorOpsError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.message, "detail": exc.detail},
    )


@app.exception_handler(OperationalError)
async def db_operational_exception_handler(_request: Request, exc: OperationalError):
    return JSONResponse(
        status_code=503,
        content={
            "error": "本地 PostgreSQL 16 数据库未连接 (127.0.0.1:5432 拒绝连接)：请先打开 Docker Desktop 并确保 tutor_ops_pg 容器已启动 (docker compose up -d)。",
            "detail": {"raw": str(exc.orig) if getattr(exc, "orig", None) else str(exc)},
        },
    )


@app.get("/health")
def health():
    from app.core.config import settings
    from app.core.redis_coord import coordinator

    coord_status = coordinator.get_backend_status()
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
        return {
            "status": "ok",
            "version": "0.4.0",
            "database": "online",
            "checkpointer": settings.checkpointer_backend,
            "coordinator_mode": coord_status["mode"],
            "redis": "online" if coord_status["redis_connected"] else "fallback_memory",
            "auth_mode": "strict_jwt" if settings.auth_strict_jwt else "jwt_with_demo_compat",
            "mcp_http": "/mcp",
        }
    except Exception:
        return {
            "status": "ok",
            "version": "0.4.0",
            "database": "offline",
            "checkpointer": settings.checkpointer_backend,
            "coordinator_mode": coord_status["mode"],
            "redis": "online" if coord_status["redis_connected"] else "fallback_memory",
            "auth_mode": "strict_jwt" if settings.auth_strict_jwt else "jwt_with_demo_compat",
            "mcp_http": "/mcp",
        }


app.include_router(router)
app.include_router(mcp_http_router)

if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/", include_in_schema=False)
def serve_web_workbench():
    return FileResponse(WEB_DIR / "index.html")
