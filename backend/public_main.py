"""Isolated public Manual application. No development or research routers."""

import asyncio
import logging
import re
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from time import perf_counter

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from .agent.admission import InferenceAdmission
from .agent.reservations import ReservationStore
from .api.access import PublicSessions, utc_now
from .api.public_limits import PublicFailure
from .api.public_routes import MAX_BODY_BYTES, router
from .api.public_schemas import PublicError
from .engine.world import load_world


PRODUCTION_ORIGIN = "https://akilis18.github.io"
logger = logging.getLogger("agentquest.public")


def client_peer(request: Request) -> str:
    return request.client.host if request.client else ""


def error_response(status: int, code: str, retry_after: int | None = None) -> JSONResponse:
    message = "Access denied." if status == 401 else "Request rejected."
    error = PublicError(code=code, message=message, retry_after=retry_after)
    headers = {"Retry-After": str(retry_after)} if retry_after else {}
    return JSONResponse(error.model_dump(exclude_none=True), status_code=status, headers=headers)


def create_public_app(*, clock: Callable[[], datetime] = utc_now, max_sessions: int = 200,
                      request_source: Callable[[Request], str] = client_peer,
                      development_origins: tuple[str, ...] = (),
                      reservation_store: ReservationStore | None = None) -> FastAPI:
    for origin in development_origins:
        if not re.fullmatch(r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[1-9][0-9]{0,4})?", origin):
            raise ValueError("Development origins must be explicit loopback origins.")
    origins = (PRODUCTION_ORIGIN, *development_origins)
    sessions = PublicSessions(load_world(), clock, max_sessions=max_sessions)
    admission = InferenceAdmission(sessions, reservation_store) if reservation_store is not None else None

    async def cleanup_loop() -> None:
        while True:
            await asyncio.sleep(30)
            sessions.cleanup()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(cleanup_loop())
        app.state.cleanup_task = task
        try:
            yield
        finally:
            if admission is not None:
                admission.set_enabled(False)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            sessions.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False, lifespan=lifespan)
    app.state.sessions = sessions
    app.state.admission = admission
    app.state.request_source = request_source
    app.include_router(router)
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=False,
                       allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["Authorization", "Content-Type", "X-Run-Version", "Idempotency-Key"],
                       expose_headers=["Retry-After"])

    @app.middleware("http")
    async def secure_response(request: Request, call_next) -> Response:
        start = perf_counter()
        supplied_origins = request.headers.getlist("origin")
        lengths = request.headers.getlist("content-length")
        if supplied_origins and (len(supplied_origins) != 1 or supplied_origins[0] not in origins):
            response = error_response(403, "origin_denied")
        elif request.scope["query_string"] or len(lengths) > 1 or (
            lengths and not re.fullmatch(r"[0-9]{1,18}", lengths[0])
        ):
            response = error_response(422, "invalid_request")
        elif lengths and int(lengths[0]) > MAX_BODY_BYTES:
            response = error_response(413, "body_too_large")
        else:
            try:
                response = await call_next(request)
            except Exception:
                response = error_response(500, "internal_error")
            if request.method == "OPTIONS" and response.status_code == 400:
                response = error_response(400, "preflight_denied")
        if supplied_origins:
            response.headers.add_vary_header("Origin")
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        response.headers["X-Frame-Options"] = "DENY"
        logger.info("public_request", extra={"event": "public_request", "status": response.status_code,
                                            "duration_ms": round((perf_counter() - start) * 1000, 2)})
        return response

    @app.exception_handler(PublicFailure)
    async def public_error(request: Request, exc: PublicFailure) -> JSONResponse:
        return error_response(exc.status, exc.code, exc.retry_after)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return error_response(exc.status_code, "route_unavailable")

    return app
