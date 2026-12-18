from collections.abc import Mapping

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse


def error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {"code": code, "message": message},
            "trace_id": request.state.trace_id,
            "policy_version": None,
        },
        headers=headers,
    )


async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    return error_response(request, 422, "INVALID_ARGUMENT", "请求参数有误")


async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
    if exc.status_code >= 500:
        return await unexpected_error(request, exc, status_code=exc.status_code, headers=exc.headers)
    if exc.status_code in {401, 403}:
        return error_response(request, exc.status_code, "FORBIDDEN", "无权限", exc.headers)
    message = exc.detail if isinstance(exc.detail, str) and exc.status_code == 422 else "请求无效"
    return error_response(request, exc.status_code, "INVALID_ARGUMENT", message, exc.headers)


async def unexpected_error(
    request: Request,
    exc: Exception,
    *,
    status_code: int = 500,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return error_response(request, status_code, "SYSTEM_BUSY", "系统繁忙", headers)


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(Exception, unexpected_error)
