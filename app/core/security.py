"""
V4 生产级身份鉴权与 RBAC 安全层：
1. 标准 RFC 7519 HS256 JWT 签发与验签（含 exp/iat/sub/role/tenant_id，零外部脆弱依赖）
2. PBKDF2-SHA256 密码校验支持 POST /api/v1/auth/login 登录颁发 Bearer Token
3. 向后兼容开发/自动化测试环境的 X-User-Role 模式；生产环境开启 AUTH_STRICT_JWT=true 后强制拦截任何未签名请求
"""
import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import PermissionDeniedError, TutorOpsError, ValidationError
from app.services.audit_service import record_audit_log


class AuthenticationError(TutorOpsError):
    def __init__(self, message: str = "身份认证失败或凭证已过期", detail: dict | None = None):
        super().__init__(message, status_code=401, detail=detail)


@dataclass(frozen=True)
class ActorContext:
    role: str  # admin | teacher
    name: str
    username: str = "anonymous"
    tenant_id: str = "default"
    auth_method: str = "header"  # jwt | header


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(txt: str) -> bytes:
    pad = "=" * (-len(txt) % 4)
    return base64.urlsafe_b64decode(txt + pad)


def create_access_token(
    *,
    username: str,
    role: str,
    name: str,
    tenant_id: str = "default",
    expires_minutes: int | None = None,
) -> tuple[str, int]:
    """签发标准 HS256 JWT，返回 (token, expires_in_seconds)"""
    now_ts = int(time.time())
    ttl_sec = max(60, int((expires_minutes or settings.jwt_expire_minutes) * 60))
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": username,
        "role": role,
        "name": name,
        "tenant_id": tenant_id,
        "iat": now_ts,
        "exp": now_ts + ttl_sec,
    }
    h_seg = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_seg = _b64url_encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signing_input = f"{h_seg}.{p_seg}".encode("ascii")
    sig = hmac.new(settings.jwt_secret_key.encode("utf-8"), signing_input, hashlib.sha256).digest()
    token = f"{h_seg}.{p_seg}.{_b64url_encode(sig)}"
    return token, ttl_sec


def decode_access_token(token: str) -> dict[str, Any]:
    """校验 HS256 JWT 签名与有效期，失败抛出 401 AuthenticationError"""
    parts = (token or "").strip().split(".")
    if len(parts) != 3:
        raise AuthenticationError("无效的 Bearer Token 格式")
    h_seg, p_seg, sig_seg = parts
    try:
        header = json.loads(_b64url_decode(h_seg).decode("utf-8"))
        if header.get("alg") != "HS256":
            raise AuthenticationError("不支持的 JWT 签名算法")
        signing_input = f"{h_seg}.{p_seg}".encode("ascii")
        expected_sig = hmac.new(
            settings.jwt_secret_key.encode("utf-8"), signing_input, hashlib.sha256
        ).digest()
        actual_sig = _b64url_decode(sig_seg)
        if not hmac.compare_digest(expected_sig, actual_sig):
            raise AuthenticationError("JWT 签名校验失败")
        payload = json.loads(_b64url_decode(p_seg).decode("utf-8"))
    except AuthenticationError:
        raise
    except Exception:
        raise AuthenticationError("无法解析的 Bearer Token")

    exp = int(payload.get("exp") or 0)
    if exp <= int(time.time()):
        raise AuthenticationError("登录凭证已过期，请重新登录")

    role = str(payload.get("role") or "").lower()
    if role not in ("admin", "teacher"):
        raise AuthenticationError("Token 中的角色声明非法")
    return payload


def _hash_password_pbkdf2(password: str, salt: str) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)


def authenticate_user(username: str, password: str) -> ActorContext:
    """校验账号密码（常量时间 PBKDF2 比对），返回认证后的 ActorContext"""
    uname = (username or "").strip().lower()
    pwd = password or ""
    accounts = {
        "admin": ("admin", "教务管理员(姑姑)", settings.demo_admin_password, "tutorops-salt-admin"),
        "teacher": ("teacher", "任课老师(李湘)", settings.demo_teacher_password, "tutorops-salt-teacher"),
    }
    if uname not in accounts:
        raise AuthenticationError("账号或密码错误")

    role, display_name, expected_pwd, salt = accounts[uname]
    d1 = _hash_password_pbkdf2(pwd, salt)
    d2 = _hash_password_pbkdf2(expected_pwd, salt)
    if not hmac.compare_digest(d1, d2):
        raise AuthenticationError("账号或密码错误")
    return ActorContext(
        role=role,
        name=display_name,
        username=uname,
        tenant_id="default",
        auth_method="jwt",
    )


def get_current_actor(
    x_tutorops_token: str | None = Header(default=None, alias="X-TutorOps-Token"),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_user_role: str | None = Header(default=None, alias="X-User-Role"),
    x_actor_name: str | None = Header(default=None, alias="X-Actor-Name"),
) -> ActorContext:
    """
    云网关兼容的双模式安全身份解析：
    1. 优先校验专用头 X-TutorOps-Token（防阿里云魔搭/云函数网关覆盖标准 Authorization 头）
    2. 其次校验标准 Authorization: Bearer <jwt>；若为云平台网关注入的非 HS256 异构 Token 且未开启严格模式，平滑跳过防误伤
    3. 未携带有效 Token 且开启 AUTH_STRICT_JWT=true 时返回 401；兼容模式下回退至 X-User-Role
    """
    if x_tutorops_token and x_tutorops_token.strip():
        raw_tok = x_tutorops_token.strip()
        if raw_tok.lower().startswith("bearer "):
            raw_tok = raw_tok.split(" ", 1)[1].strip()
        claims = decode_access_token(raw_tok)
        return ActorContext(
            role=str(claims["role"]).lower(),
            name=str(claims.get("name") or claims["role"]),
            username=str(claims.get("sub") or claims["role"]),
            tenant_id=str(claims.get("tenant_id") or "default"),
            auth_method="jwt",
        )

    if authorization and authorization.strip():
        parts = authorization.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise AuthenticationError("Authorization 请求头必须采用 Bearer <token> 格式")
        raw_bearer = parts[1].strip()
        # 兼容魔搭创空间等云网关自动注入的 RS256/ES256 平台 Token：仅在非严格模式下忽略异构网关头
        is_foreign_proxy_jwt = False
        if not settings.auth_strict_jwt and raw_bearer.count(".") == 2:
            try:
                hdr = json.loads(_b64url_decode(raw_bearer.split(".")[0]).decode("utf-8"))
                if hdr.get("alg") and hdr.get("alg") != "HS256":
                    is_foreign_proxy_jwt = True
            except Exception:
                pass
        if not is_foreign_proxy_jwt:
            claims = decode_access_token(raw_bearer)
            return ActorContext(
                role=str(claims["role"]).lower(),
                name=str(claims.get("name") or claims["role"]),
                username=str(claims.get("sub") or claims["role"]),
                tenant_id=str(claims.get("tenant_id") or "default"),
                auth_method="jwt",
            )

    if settings.auth_strict_jwt:
        raise AuthenticationError("当前服务已启用严格 JWT 认证，请先调用 /api/v1/auth/login 获取 Bearer Token")

    role = (x_user_role or "admin").strip().lower()
    if role not in ("admin", "teacher"):
        raise ValidationError(
            f"非法的 X-User-Role 请求头: '{x_user_role}'，仅支持 'admin' 或 'teacher'"
        )
    default_name = "教务管理员(姑姑)" if role == "admin" else "任课老师"
    name = (x_actor_name or default_name).strip() or default_name
    return ActorContext(role=role, name=name, username=role, tenant_id="default", auth_method="header")


def require_admin(
    request: Request,
    actor: ActorContext = Depends(get_current_actor),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    db: Session = Depends(get_db),
) -> ActorContext:
    """
    强制校验管理员权限，越权请求自动写入审计日志并抛出 403：
    - 若通过合法 JWT 登录，直接校验 JWT 内的 role == 'admin'（不可伪造）
    - 若走兼容 Header 且服务端配置了 ADMIN_API_TOKEN，则额外强制校验 X-Admin-Token
    """
    token_required = bool(settings.admin_api_token) and actor.auth_method != "jwt"
    token_invalid = token_required and not secrets.compare_digest(
        x_admin_token or "", settings.admin_api_token
    )
    if actor.role != "admin" or token_invalid:
        reason = (
            "缺少有效的管理员密钥 X-Admin-Token"
            if (actor.role == "admin" and token_invalid)
            else f"角色 {actor.role} ({actor.auth_method}) 无管理员权限"
        )
        record_audit_log(
            db,
            actor_role=actor.role,
            actor_name=actor.name,
            action="rbac.denied",
            resource_type="endpoint",
            resource_id=f"{request.method} {request.url.path}",
            summary=f"权限拦截（{reason}）：尝试调用 {request.method} {request.url.path}",
            detail={
                "method": request.method,
                "path": request.url.path,
                "auth_method": actor.auth_method,
                "reason": reason,
            },
            auto_commit=True,
        )
        raise PermissionDeniedError(
            f"权限不足（{reason}）：该操作仅限管理员(admin)执行",
            detail={"role": actor.role, "path": request.url.path},
        )
    return actor
