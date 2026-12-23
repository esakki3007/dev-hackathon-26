import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.exceptions import AppError
from app.core.logging import request_id_ctx
from app.core.security import RateLimiter

log = logging.getLogger(__name__)
HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}


def _err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, "request_id": request_id_ctx.get()}},
        status_code=status,
    )


class RequestContext(BaseHTTPMiddleware):
    def __init__(self, app, limiter: RateLimiter):
        super().__init__(app)
        self.limiter = limiter

    async def dispatch(self, request: Request, call_next):
        rid = uuid.uuid4().hex
        request_id_ctx.set(rid)
        try:
            if request.url.path not in ("/health",):
                self.limiter.check(request)
            response = await call_next(request)
        except AppError as e:
            response = _err(e.status_code, e.code, e.message)
        except Exception:
            log.exception("Unhandled error")
            response = _err(500, "internal_error", "Unexpected server error")
        response.headers["X-Request-ID"] = rid
        for k, v in HEADERS.items():
            response.headers.setdefault(k, v)
        return response


def install_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, e: AppError):
        return _err(e.status_code, e.code, e.message)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, e: StarletteHTTPException):
        return _err(e.status_code, "http_error", str(e.detail))

    @app.exception_handler(422)
    async def _validation(_: Request, e):
        return _err(422, "validation_error", "Request validation failed")
