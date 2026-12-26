class ApiError(Exception):
    """An error with a stable machine-readable code, rendered as {"error": {...}}."""

    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def body(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, **self.extra}}


class VersionConflict(ApiError):
    def __init__(self, server_row: dict):
        super().__init__(409, "version_conflict",
                         "The record changed on the server since your copy.",
                         server_row=server_row)
