"""组装 FastAPI 应用。"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..config import Settings
from ..pool import AccountPool, ClientFactory
from ..store import Store
from ..upstream.errors import UpstreamError
from ..responses import ResponseManager
from . import admin_api, native_api, openai_api, responses_api
from .common import ApiError, Context, error_response, upstream_response

CONSOLE = Path(__file__).resolve().parent.parent / "console"
log = logging.getLogger("cra")


def create_app(settings: Settings | None = None, *, store: Store | None = None, client_factory: ClientFactory | None = None,
               background: bool = True) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.ensure_admin_key()
    store = store or Store(settings.data_dir / "cra.db")
    pool = AccountPool(store, settings, client_factory)
    ctx = Context(settings=settings, store=store, pool=pool)
    ctx.responses = ResponseManager(store, pool)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(pool.maintain()) if background else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            await pool.close()

    app = FastAPI(title="chatgpt-reverse-api", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.ctx = ctx

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status, exc.code, exc.message)

    @app.exception_handler(UpstreamError)
    async def _upstream_error(request: Request, exc: UpstreamError) -> JSONResponse:
        return upstream_response(exc)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(400, "bad_request", "请求参数不对")

    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Any):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.url.path.startswith("/admin"):
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Referrer-Policy", "same-origin")
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        return response

    app.include_router(openai_api.router)
    app.include_router(responses_api.router)
    app.include_router(native_api.router)
    app.include_router(admin_api.router)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "version": __version__, "usable_accounts": len(pool.usable())}

    @app.get("/")
    async def root():
        return RedirectResponse("/admin/")

    @app.get("/admin")
    async def admin_redirect():
        return RedirectResponse("/admin/")

    # 页面里脚本和样式的地址带上内容的摘要：升级以后浏览器不会还用缓存里的旧文件
    digest = hashlib.sha256(b"".join((CONSOLE / name).read_bytes() for name in ("app.js", "style.css"))).hexdigest()[:12]
    page = (CONSOLE / "index.html").read_text(encoding="utf-8").replace("__V__", digest)

    @app.get("/admin/")
    async def admin_page():
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    app.mount("/admin/static", StaticFiles(directory=CONSOLE), name="console")
    return app
