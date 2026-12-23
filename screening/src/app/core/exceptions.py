class AppError(Exception):
    status_code = 500
    code = "internal_error"

    def __init__(self, message: str = "Unexpected server error"):
        super().__init__(message)
        self.message = message


class InvalidRequest(AppError):
    status_code, code = 400, "invalid_request"


class Unauthorized(AppError):
    status_code, code = 401, "unauthorized"


class NotFound(AppError):
    status_code, code = 404, "not_found"


class Conflict(AppError):
    status_code, code = 409, "conflict"


class PayloadTooLarge(AppError):
    status_code, code = 413, "payload_too_large"


class RateLimited(AppError):
    status_code, code = 429, "rate_limited"


class UpstreamError(AppError):
    status_code, code = 502, "upstream_error"


class UpstreamUnavailable(AppError):
    status_code, code = 503, "upstream_unavailable"


class UpstreamTimeout(AppError):
    status_code, code = 504, "upstream_timeout"


class Unprocessable(AppError):
    status_code, code = 422, "unprocessable"
