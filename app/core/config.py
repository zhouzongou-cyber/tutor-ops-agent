from zoneinfo import ZoneInfo
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = (
        "postgresql+psycopg://tutor_admin:tutor_secret_password@localhost:5432/tutor_ops"
    )
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    app_timezone: str = "Asia/Shanghai"

    # 安全与限流配置
    admin_api_token: str = ""
    agent_rate_limit_per_minute: int = 30
    jwt_secret_key: str = "tutor-ops-dev-jwt-secret-change-in-production"
    jwt_expire_minutes: int = 720
    auth_strict_jwt: bool = False  # 生产环境设为 true 后将强制校验 Bearer JWT，拒绝客户端伪造 X-User-Role
    demo_admin_password: str = "admin123"
    demo_teacher_password: str = "teacher123"
    cors_allowed_origins: str = "*"
    mcp_auth_token: str = ""

    # V3/V4 分布式协调、持久化检查点与 RAG Embedding / Reranker 配置（均为可选，零配置开箱可用）
    redis_url: str = ""
    checkpointer_backend: str = "postgres"  # postgres | memory
    embedding_api_key: str = ""
    embedding_base_url: str = ""
    embedding_model: str = ""
    reranker_api_key: str = ""
    reranker_base_url: str = ""
    reranker_model: str = ""

    # PostgreSQL 连接池调优参数
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_pg_driver(cls, v: str) -> str:
        """自动兼容 Neon / Supabase / Render 等云数据库提供的 postgres:// 或 postgresql:// 连接串"""
        if isinstance(v, str):
            val = v.strip()
            if val.startswith("postgres://"):
                return "postgresql+psycopg://" + val[len("postgres://") :]
            if val.startswith("postgresql://"):
                return "postgresql+psycopg://" + val[len("postgresql://") :]
        return v

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.app_timezone)


settings = Settings()
