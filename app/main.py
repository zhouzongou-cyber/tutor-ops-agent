from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import router
from app.core.exceptions import TutorOpsError

app = FastAPI(
    title="TutorOps Agent API",
    version="0.1.0",
    description="中小型教培机构智能排课、教室资源防撞与双边财务结算 AI Agent 后端服务",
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


@app.get("/health")
def health():
    return {"status": "ok"}


app.include_router(router)
