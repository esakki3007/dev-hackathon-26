"""Route status trace: one line when a route starts, one when it ends (status and time).

Wrap a route function with `@traced` (below the `@router...` line). Only the route name, the
case id and the result are printed, never headers, bodies or keys. An error is printed and then
re-raised, so the central error handlers in main.py still build the response."""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import Callable
from typing import Any

from app.core.exceptions import AppError

try:  # HTTPException carries its own status code
    from fastapi import HTTPException
except ImportError:  # pragma: no cover
    HTTPException = AppError  # type: ignore[misc,assignment]


def _say(name: str, kwargs: dict[str, Any], text: str) -> None:
    case = kwargs.get("case_id")
    tag = f" case={case}" if isinstance(case, str) else ""
    print(f"[route] {name}{tag} {text}", flush=True)


def _status(exc: Exception) -> int:
    if isinstance(exc, (AppError, HTTPException)):
        return getattr(exc, "status_code", 500)
    return 500


def traced(fn: Callable[..., Any]) -> Callable[..., Any]:
    name = fn.__name__

    def failed(kwargs: dict[str, Any], start: float, exc: Exception) -> None:
        ms = int((time.perf_counter() - start) * 1000)
        _say(name, kwargs, f"-> {_status(exc)} {type(exc).__name__} {ms}ms")

    def done(kwargs: dict[str, Any], start: float) -> None:
        _say(name, kwargs, f"-> ok {int((time.perf_counter() - start) * 1000)}ms")

    if asyncio.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def awrapper(*args: Any, **kwargs: Any) -> Any:
            start = time.perf_counter()
            _say(name, kwargs, "start")
            try:
                out = await fn(*args, **kwargs)
            except Exception as exc:
                failed(kwargs, start, exc)
                raise
            done(kwargs, start)
            return out

        return awrapper

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        start = time.perf_counter()
        _say(name, kwargs, "start")
        try:
            out = fn(*args, **kwargs)
        except Exception as exc:
            failed(kwargs, start, exc)
            raise
        done(kwargs, start)
        return out

    return wrapper
