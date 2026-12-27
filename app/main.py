from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.api.routes import router
from app.core.database import SessionLocal
from app.core.exceptions import TutorOpsError

WEB_DIR = Path(__file__).resolve().parent / "web"

app = FastAPI(
    title="TutorOps Agent API",
    version="0.3.0",
    description="中小型教培机构智能排课、混合检索 RAG、MCP 工具生态与多智能体协同 AI Agent 系统",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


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
            "database": "online",
            "checkpointer": settings.checkpointer_backend,
            "coordinator_mode": coord_status["mode"],
            "redis": "online" if coord_status["redis_connected"] else "fallback_memory",
        }
    except Exception:
        return {
            "status": "ok",
            "database": "offline",
            "checkpointer": settings.checkpointer_backend,
            "coordinator_mode": coord_status["mode"],
            "redis": "online" if coord_status["redis_connected"] else "fallback_memory",
        }


app.include_router(router)

if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/", include_in_schema=False)
def serve_web_workbench():
    return FileResponse(WEB_DIR / "index.html")
