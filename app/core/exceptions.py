class AppError(Exception):
    status_code: int = 500
    detail: str = "Internal server error."

    def __init__(self, detail: str | None = None, *, status_code: int | None = None) -> None:
        if detail is not None:
            self.detail = detail
        if status_code is not None:
            self.status_code = status_code
        super().__init__(self.detail)


class AuthenticationError(AppError):
    status_code = 401
    detail = "Authentication required."


class AuthorizationError(AppError):
    status_code = 403
    detail = "You do not have permission to perform this action."


class NotFoundError(AppError):
    status_code = 404
    detail = "Resource not found."


class ConflictError(AppError):
    status_code = 409
    detail = "Resource conflict."


class DomainValidationError(AppError):
    status_code = 400
    detail = "Invalid request."
