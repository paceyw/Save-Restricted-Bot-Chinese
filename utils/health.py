# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2025 Save Restricted Bot Chinese contributors.

"""Welcome/health HTTP server running inside the bot's own asyncio loop.

Replaces the former standalone Flask process (app.py + `flask run` in
bot-entrypoint.sh): one less resident Python interpreter, one lifecycle.
Routes:
  /        — static welcome page (templates/welcome.html has no Jinja
             variables, so it is served verbatim; Content-Type pinned).
  /healthz — fixed-success JSON endpoint for the Compose healthcheck. It is
             served by the same event loop as the bot, so a blocked loop
             fails the probe naturally — no extra liveness logic needed.
"""

import asyncio
import io
import os
from pathlib import Path

from aiohttp import web

_WELCOME_PAGE = Path(__file__).resolve().parent.parent / "templates" / "welcome.html"


async def welcome_handler(_request: web.Request) -> web.Response:
    return web.FileResponse(_WELCOME_PAGE, headers={"Content-Type": "text/html"})


async def healthz_handler(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def debug_tasks_handler(_request: web.Request) -> web.Response:
    """Dump every asyncio task with its stack. Diagnostic aid only."""
    buf = io.StringIO()
    for t in sorted(asyncio.all_tasks(), key=lambda x: x.get_name()):
        buf.write(f"=== {t.get_name()} done={t.done()}\n")
        t.print_stack(file=buf)
    return web.Response(text=buf.getvalue() or "no tasks", content_type="text/plain")


def build_app(check_ready=None) -> web.Application:
    async def ready(_request):
        try:
            ok = bool(check_ready and await asyncio.wait_for(check_ready(), 2))
        except Exception:
            ok = False
        return web.json_response({"ready": ok}, status=200 if ok else 503)

    http_app = web.Application()
    http_app.router.add_get("/", welcome_handler)
    http_app.router.add_get("/healthz", healthz_handler)
    http_app.router.add_get("/readyz", ready)
    http_app.router.add_get("/debug/tasks", debug_tasks_handler)
    return http_app


class HealthServer:
    """ aiohttp site bound to the bot process; start/stop from main.py lifecycle. """

    def __init__(self, host: str = "127.0.0.1", port: int | None = None, check_ready=None):
        self._check_ready = check_ready
        self._host = host
        self._port = port if port is not None else int(os.environ.get("PORT", "5000"))
        self._runner: web.AppRunner | None = None
        # bound_port: self._port, or the OS-assigned port when 0 (tests)
        self.bound_port: int | None = None

    async def start(self) -> "HealthServer":
        self._runner = web.AppRunner(build_app(self._check_ready), access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._host, self._port)
        await site.start()
        # runner.addresses is the public API for bound sockaddrs; port 0 lets
        # the OS pick (used by tests to avoid collisions).
        self.bound_port = self._runner.addresses[0][1] if self._runner.addresses else self._port
        print(f"Health server listening on {self._host}:{self.bound_port} (/ and /healthz)")
        return self

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self.bound_port = None
