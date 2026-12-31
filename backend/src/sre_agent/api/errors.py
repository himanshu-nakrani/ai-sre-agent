"""One error envelope for everything (SPEC §7.1): a stable code, a plain message, a correlation id."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any
from uuid import uuid4

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from pydantic import BaseModel
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

_ACCEPTED_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")
RETRY_SOON = {"Retry-After": "5"}


class FieldProblem(BaseModel):
    field: str
    problem: str


class ErrorInfo(BaseModel):
    code: str
    message: str
    details: list[FieldProblem] | None = None


class ErrorBody(BaseModel):
    error: ErrorInfo
    correlation_id: str


class ApiError(Exception):
    def __init__(
        self, status: int, code: str, message: str, *, headers: Mapping[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = dict(headers or {})


class CorrelationId:
    """Gives every request an id that its answer, its log lines and its events share."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        given = Headers(scope=scope).get("x-correlation-id", "")
        chosen = given if _ACCEPTED_ID.fullmatch(given) else uuid4().hex
        scope.setdefault("state", {})["correlation_id"] = chosen

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Correlation-ID"] = chosen
            await send(message)

        await self.app(scope, receive, send_with_id)


def correlation_id(request: Request) -> str:
    chosen: str = request.state.correlation_id
    return chosen


def install(app: FastAPI) -> None:
    app.add_middleware(CorrelationId)
    app.add_exception_handler(ApiError, _on_api_error)
    app.add_exception_handler(RequestValidationError, _on_invalid_request)
    app.add_exception_handler(HTTPException, _on_http_error)
    for lost in (psycopg.OperationalError, PoolTimeout):
        app.add_exception_handler(lost, _on_lost_database)
    app.add_exception_handler(Exception, _on_unexpected)


def _answer(
    request: Request,
    status: int,
    code: str,
    message: str,
    *,
    details: list[FieldProblem] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    body = ErrorBody(
        error=ErrorInfo(code=code, message=message, details=details), correlation_id=correlation_id(request)
    )
    return JSONResponse(
        body.model_dump(exclude_none=True),
        status_code=status,
        headers={"X-Correlation-ID": body.correlation_id, **(headers or {})},
    )


async def _on_api_error(request: Request, exc: Any) -> JSONResponse:
    return _answer(request, exc.status, exc.code, exc.message, headers=exc.headers)


async def _on_invalid_request(request: Request, exc: Any) -> JSONResponse:
    problems = exc.errors()
    if any(p["type"] == "json_invalid" for p in problems):
        return _answer(request, 400, "malformed_request", "The body is not valid JSON.")
    # The value that was sent stays out of the answer and the logs.
    details = [
        FieldProblem(field=".".join(str(part) for part in p["loc"][1:]) or str(p["loc"][0]), problem=p["msg"])
        for p in problems[:20]
    ]
    return _answer(request, 422, "invalid_request", "Some fields are missing or wrong.", details=details)


async def _on_http_error(request: Request, exc: Any) -> JSONResponse:
    status = HTTPStatus(exc.status_code)
    return _answer(
        request,
        status.value,
        status.phrase.lower().replace(" ", "_"),
        f"{status.phrase}.",
        headers=exc.headers,
    )


async def _on_lost_database(request: Request, exc: Exception) -> JSONResponse:
    log.error("database unavailable (%s) [%s]", type(exc).__name__, correlation_id(request))
    return _answer(request, 503, "database_unavailable", "The database is not available.", headers=RETRY_SOON)


async def _on_unexpected(request: Request, exc: Exception) -> JSONResponse:
    log.error("request failed [%s]", correlation_id(request), exc_info=exc)
    return _answer(request, 500, "internal_error", "Something went wrong on our side.")
