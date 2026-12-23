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


class ResourceNotFoundError(TutorOpsError):
    def __init__(self, message: str):
        super().__init__(message, status_code=404)


class BillingError(TutorOpsError):
    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message, status_code=422, detail=detail)


class ValidationError(TutorOpsError):
    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message, status_code=422, detail=detail)
