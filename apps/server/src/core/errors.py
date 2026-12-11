"""One shape for every error the API answers: {"code": ..., "detail": ...}.

`code` is stable: clients match on it. `detail` is English and may change.
"""

from collections.abc import Mapping

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.core.telemetry import count_error

# The code of an HTTPException raised without one, by status.
DEFAULT_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    413: "too_large",
    422: "invalid_request",
    429: "rate_limited",
    500: "internal_error",
}


class ApiError(HTTPException):
    """An HTTPException with the stable `code` clients match on."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.code = code


def error_response(
    status_code: int,
    code: str,
    detail: object,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    count_error(code, status_code)
    return JSONResponse(
        status_code=status_code,
        content={"code": code, "detail": jsonable_encoder(detail)},
        headers=headers,
    )


async def http_error_handler(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):  # registered for it only
        raise exc
    code = getattr(exc, "code", None) or DEFAULT_CODES.get(exc.status_code, "error")
    return error_response(exc.status_code, code, exc.detail, exc.headers)


async def validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):  # registered for it only
        raise exc
    return error_response(422, "invalid_request", exc.errors())


def add_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
