class TutorOpsError(Exception):
    """业务领域异常基类"""

    def __init__(self, message: str, status_code: int = 400, detail: dict | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.detail = detail or {}


class ClassroomConflictError(TutorOpsError):
    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message, status_code=409, detail=detail)


class PersonConflictError(ClassroomConflictError):
    """老师或学生时间区间冲突异常（继承 ClassroomConflictError 以保持 409 与旧调用方向后兼容）"""

    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message, detail=detail)


class PermissionDeniedError(TutorOpsError):
    """RBAC 权限不足异常"""

    def __init__(self, message: str = "当前角色无权执行此操作，需管理员(admin)权限", detail: dict | None = None):
        super().__init__(message, status_code=403, detail=detail)


class ResourceNotFoundError(TutorOpsError):
    def __init__(self, message: str):
        super().__init__(message, status_code=404)


class BillingError(TutorOpsError):
    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message, status_code=422, detail=detail)


class ValidationError(TutorOpsError):
    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message, status_code=422, detail=detail)


class RateLimitExceededError(TutorOpsError):
    """接口滑动窗口限流异常 (HTTP 429)"""

    def __init__(
        self,
        message: str = "Agent 对话请求过于频繁，请稍后再试",
        detail: dict | None = None,
    ):
        super().__init__(message, status_code=429, detail=detail)
