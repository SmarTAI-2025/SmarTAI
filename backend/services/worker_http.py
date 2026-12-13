"""Stream synchronous heavy requests to the consumer over a private Unix socket.

The worker runs the same FastAPI handlers and dependencies. There is no second
public listener, retry, redirect following, forwarded identity or API fallback.
"""
import asyncio
import hashlib
import os
import re
import socket
import stat
from contextlib import asynccontextmanager, nullcontext

import httpcore
from starlette.requests import Request
from starlette.responses import JSONResponse

from backend.config import settings
from backend.llm.host_capacity import HostCapacity

_POST = re.compile(
    r"/tasks/[^/]+/(?:parse_submissions|extract_problems|kb|upload_reference|upload_test_cases"
    r"|(?:question-preparation/sources|problem-sources|material-imports)/preflight"
    r"|(?:submission-recognition|question-preparation)/[^/]+/retry|question-preparation/jobs"
    r"|material-imports(?:/[^/]+/apply)?|ai-completions/confirm|artifacts/generate"
    r"|problems/[^/]+/(?:stem-save|material-save))"
    r"|/tasks/query/interpret|/course-materials/|/knowledge/(?:documents|search)"
    r"|/experts/[^/]+/(?:verify|verify-image)"
    r"|/analytics/(?:ask|[^/]+/(?:ask|query|filter-intent))"
)
_GET = re.compile(
    r"/tasks/[^/]+/(?:source-files/[^/]+/content|material-imports/[^/]+/source|artifacts/[^/]+/[^/]+)"
    r"|/knowledge/documents/[^/]+/(?:citations/[^/]+/)?download"
)
_PUT = re.compile(r"/tasks/[^/]+/problems/[^/]+")
_METHODS = {"POST": _POST, "GET": _GET, "PUT": _PUT}
_REQUEST_HEADERS = {b"authorization", b"content-type", b"content-length", b"accept", b"accept-language",
                    b"idempotency-key", b"if-match", b"range"}


def heavy(scope):
    if scope["type"] != "http":
        return False
    pattern = _METHODS.get(scope["method"])
    return bool(pattern and pattern.fullmatch(scope["path"]))


def socket_path():
    # Never route to a different database served by the same local account.
    host = HostCapacity()
    try:
        identity = hashlib.sha256(settings.database_url.encode()).hexdigest()[:20]
        return host.directory / f"worker-{identity}.sock"
    finally:
        host.close()


class HeavyRequestRelay:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if not heavy(scope):
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        headers = [(k, v) for k, v in scope["headers"] if k in _REQUEST_HEADERS]
        headers.append((b"host", b"worker.local"))
        raw_path = scope["raw_path"]
        target = raw_path + (b"?" + scope["query_string"] if scope["query_string"] else b"")
        url = httpcore.URL(scheme=b"http", host=b"worker.local", target=target)
        started = False
        try:
            async with httpcore.AsyncConnectionPool(uds=str(socket_path()), retries=0) as pool:
                async with pool.stream(scope["method"], url, headers=headers, content=request.stream(),
                                       extensions={"timeout": {"connect": 2, "write": 30}}) as response:
                    filtered = [(k.lower(), v) for k, v in response.headers if k.lower() not in {
                        b"transfer-encoding", b"connection", b"keep-alive", b"server", b"date"}]
                    await send({"type": "http.response.start", "status": response.status, "headers": filtered})
                    started = True
                    async for chunk in response.aiter_stream():
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                    await send({"type": "http.response.body", "body": b""})
        except (httpcore.NetworkError, httpcore.TimeoutException, httpcore.ProtocolError) as exc:
            if started:
                raise  # Never turn a truncated download into a successful one.
            unsent = isinstance(exc, (httpcore.ConnectError, httpcore.ConnectTimeout))
            code = "worker_unavailable" if unsent else "worker_response_interrupted"
            error = JSONResponse({"detail": {"code": code}}, status_code=503 if unsent else 502)
            await error(scope, receive, send)


def worker_app(workflow):
    from fastapi import FastAPI
    from fastapi.exceptions import RequestValidationError
    from backend.api import analytics, experts, knowledge, materials, task_preparation, tasks
    from backend.api.errors import request_validation_error_response
    from backend.services.demo_logging import DemoLoggingMiddleware
    from backend.services.host_budget import UploadAdmission

    app = FastAPI(openapi_url=None, redirect_slashes=False)
    app.state.workflow_worker = workflow
    app.add_exception_handler(RequestValidationError, request_validation_error_response)
    app.add_middleware(UploadAdmission)
    app.add_middleware(DemoLoggingMiddleware)
    for module in (analytics, experts, knowledge, materials, task_preparation, tasks):
        app.include_router(module.router)

    async def restricted(scope, receive, send):
        if not heavy(scope):
            return await JSONResponse({}, status_code=404)(scope, receive, send)
        await app(scope, receive, send)

    return restricted


@asynccontextmanager
async def local_listener(workflow):
    """The caller holds the singleton lease through shutdown and removal."""
    import uvicorn

    class LocalServer(uvicorn.Server):
        def capture_signals(self):
            return nullcontext()  # The service owns SIGTERM, including the pollers.

    path = socket_path()
    if path.exists():
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError("Invalid consumer socket")
        path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(path))
        try:
            path.chmod(0o600)
            config = uvicorn.Config(worker_app(workflow), lifespan="off", access_log=False, log_config=None,
                                    proxy_headers=False, timeout_graceful_shutdown=15, ws="none")
            server = LocalServer(config)
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Consumer listener did not start")
                    await asyncio.sleep(.02)
                yield task
            finally:
                server.should_exit = True
                await task
        finally:
            path.unlink(missing_ok=True)
