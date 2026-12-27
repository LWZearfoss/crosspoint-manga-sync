"""FastAPI composition root: wires CrossPoint device API, web dashboard UI, and background sync loop."""

from __future__ import annotations

import asyncio
import logging
import os
import urllib.parse
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.device_api import build_device_router
from crosspoint_manga_sync.komapress_native import get_active_accelerator
from crosspoint_manga_sync.state import SyncState, load_or_create_secret
from crosspoint_manga_sync.suwayomi import run_sync_once
from crosspoint_manga_sync.transfers import BundleTracker
from crosspoint_manga_sync.transfers import is_safe_rel_path as _is_safe_rel_path  # noqa: F401
from crosspoint_manga_sync.web_ui import LoginRedirect, build_web_router

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("crosspoint-manga-sync")


def create_app(
    settings: Settings | None = None,
    *,
    enable_background_sync: bool = True,
) -> FastAPI:
    """Create a configured FastAPI instance for CrossPoint Manga Sync."""
    cfg = settings if settings is not None else Settings.from_env()
    api_secret = load_or_create_secret(cfg.secret_path)
    state = SyncState(cfg.state_path)
    sync_lock = asyncio.Lock()
    bundle_tracker = BundleTracker()

    async def background_sync_loop() -> None:
        while True:
            await run_sync_once(cfg, state, sync_lock)
            await asyncio.sleep(cfg.sync_interval_sec)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cfg.output_dir.mkdir(parents=True, exist_ok=True)
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        cfg.manual_dir.mkdir(parents=True, exist_ok=True)
        task = asyncio.create_task(background_sync_loop()) if enable_background_sync else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()

    app = FastAPI(title=f"CrossPoint Manga Sync ({cfg.device_name})", lifespan=lifespan)
    app.state.settings = cfg
    app.state.sync_state = state
    app.state.api_secret = api_secret
    app.state.sync_lock = sync_lock
    app.state.bundle_tracker = bundle_tracker

    @app.exception_handler(LoginRedirect)
    async def _handle_login_redirect(_request: Request, exc: LoginRedirect):
        q = urllib.parse.quote(exc.next_path, safe="/")
        return RedirectResponse(f"/login?next={q}" if exc.next_path != "/" else "/login", status_code=303)

    @app.get("/health")
    async def health():
        return {
            "ok": True,
            "series_count": len(state.list_series()),
            "syncing": state.syncing,
            "accelerator": get_active_accelerator(),
        }

    app.include_router(build_device_router(cfg, state, api_secret, bundle_tracker))
    app.include_router(build_web_router(cfg, state, api_secret, sync_lock))
    return app


def run_cli() -> None:
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8090"))
    uvicorn.run("crosspoint_manga_sync.app:create_app", factory=True, host=host, port=port)
