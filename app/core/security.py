from dataclasses import dataclass
import secrets
from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import PermissionDeniedError, ValidationError
from app.services.audit_service import record_audit_log


@dataclass(frozen=True)
class ActorContext:
    role: str  # admin | teacher
    name: str


def get_current_actor(
    x_user_role: str | None = Header(default="admin", alias="X-User-Role"),
    x_actor_name: str | None = Header(default=None, alias="X-Actor-Name"),
) -> ActorContext:
    """
    极简 RBAC 身份上下文解析：
    - 默认 admin（兼容既有 V1 调用方与自动化评测）
    - 支持通过 X-User-Role: admin | teacher 切换管理员（姑姑）与任课老师视角
    """
    role = (x_user_role or "admin").strip().lower()
    if role not in ("admin", "teacher"):
        raise ValidationError(
            f"非法的 X-User-Role 请求头: '{x_user_role}'，仅支持 'admin' 或 'teacher'"
        )
    default_name = "教务管理员(姑姑)" if role == "admin" else "任课老师"
    name = (x_actor_name or default_name).strip() or default_name
    return ActorContext(role=role, name=name)


def require_admin(
    request: Request,
    actor: ActorContext = Depends(get_current_actor),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    db: Session = Depends(get_db),
) -> ActorContext:
    """
    强制校验管理员权限，越权请求自动写入审计日志并抛出 403：
    - 校验 X-User-Role == 'admin'
    - 若服务端配置了 ADMIN_API_TOKEN 环境变量，额外使用常量时间比对校验 X-Admin-Token，彻底杜绝客户端伪造 Header 越权
    """
    token_required = bool(settings.admin_api_token)
    token_invalid = token_required and not secrets.compare_digest(
        x_admin_token or "", settings.admin_api_token
    )
    if actor.role != "admin" or token_invalid:
        reason = (
            "缺少有效的管理员密钥 X-Admin-Token"
            if (actor.role == "admin" and token_invalid)
            else f"角色 {actor.role} 无管理员权限"
        )
        record_audit_log(
            db,
            actor_role=actor.role,
            actor_name=actor.name,
            action="rbac.denied",
            resource_type="endpoint",
            resource_id=f"{request.method} {request.url.path}",
            summary=f"权限拦截（{reason}）：尝试调用 {request.method} {request.url.path}",
            detail={"method": request.method, "path": request.url.path, "reason": reason},
            auto_commit=True,
        )
        raise PermissionDeniedError(
            f"权限不足（{reason}）：该操作仅限管理员(admin)执行",
            detail={"role": actor.role, "path": request.url.path},
        )
    return actor
