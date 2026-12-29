# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2025 Save Restricted Bot Chinese contributors.

import asyncio
import inspect
import os
import signal
import sys

from utils.logging_setup import setup_logging

setup_logging()

import logging

logger = logging.getLogger(__name__)

from shared_client import app, start_client, userbot
from utils.func import init_db_indexes
from utils.health import HealthServer
import importlib


async def load_and_run_plugins():
    await start_client()
    plugin_dir = "plugins"
    plugins = [f[:-3] for f in os.listdir(plugin_dir) if f.endswith(".py") and f != "__init__.py"]

    for plugin in plugins:
        module = importlib.import_module(f"plugins.{plugin}")
        if hasattr(module, f"run_{plugin}_plugin"):
            print(f"Running {plugin} plugin...")
            await getattr(module, f"run_{plugin}_plugin")()  


async def _stop_if_connected(instance, method_name):
    if instance is None:
        return

    try:
        connected = getattr(instance, "is_connected", False)
        if callable(connected):
            connected = connected()
        if inspect.isawaitable(connected):
            connected = await connected
        if not connected:
            return
        result = getattr(instance, method_name)()
        if inspect.isawaitable(result):
            await result
    except Exception as e:
        logger.warning("error stopping client: %s", e)


async def stop_clients():
    await _stop_if_connected(app, "stop")
    await _stop_if_connected(userbot, "stop")


async def main():
    """Single-process lifecycle: DB indexes -> health server -> plugins.

    The health server (welcome page + /healthz) runs inside this event loop,
    replacing the old standalone Flask process. SIGTERM/SIGINT set the stop
    event; the finally block then stops the health server and both Telegram
    clients before the process exits.
    """
    logger.info("bot main starting")
    from utils.transfer_control import install
    install()
    await init_db_indexes()
    from utils.func import db
    from utils.task_history import initialize
    try:
        await asyncio.wait_for(initialize(db), timeout=10)
    except asyncio.TimeoutError:
        logger.warning("Task history startup timed out")

    initialized = False

    async def check_ready():
        if not initialized or not app.is_connected:
            return False
        return (await db.command("ping")).get("ok") == 1

    health = HealthServer(port=int(os.environ.get("PORT", "5000")), check_ready=check_ready)
    await health.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass  # non-main thread or unsupported platform: default kill applies

    try:
        await load_and_run_plugins()
        # keep the Telegram command menu in sync with the running version
        # (previously it only refreshed when an admin ran /set)
        from plugins.start import apply_bot_menu
        await apply_bot_menu(app)
        initialized = True
        await stop.wait()
        logger.info("shutdown signal received")
    finally:
        initialized = False
        from plugins.tasks import drain_tasks
        try:
            await drain_tasks()
        finally:
            await health.stop()
            await stop_clients()


if __name__ == "__main__":
    # pyrofork's Dispatcher captures asyncio.get_event_loop() at import time
    # (shared_client module level) and binds its worker tasks + handler
    # registrations to that loop. asyncio.run() always creates a DIFFERENT
    # loop, which froze the dispatcher silently (bot connected but deaf).
    # Run main() on the same import-time loop instead.
    try:
        loop = asyncio.get_event_loop()
        loop.run_until_complete(main())
    except KeyboardInterrupt:
        logger.info("interrupted from keyboard")
    except Exception as e:
        logger.exception("fatal error in main loop: %s", e)
        sys.exit(1)
    finally:
        logger.info("process exiting")
