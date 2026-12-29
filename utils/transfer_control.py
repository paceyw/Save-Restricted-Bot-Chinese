"""Bound large Telegram part uploads per client, retaining library retry behavior."""

import asyncio
import logging
import time
from contextvars import ContextVar
from pathlib import Path

current_job = ContextVar("current_job", default=None)


def memory_ratio(root=Path("/sys/fs/cgroup")):
    """A reclaimable file cache alone should not stall the queue."""
    try:
        limit = int((root / "memory.max").read_text())
        current = int((root / "memory.current").read_text())
        stats = dict(
            line.split() for line in (root / "memory.stat").read_text().splitlines()
        )
        return max(0, current - int(stats.get("inactive_file", 0))) / limit
    except (OSError, ValueError, ZeroDivisionError):
        return 0.0


class UploadGate:
    def __init__(self):
        self.slots = asyncio.Semaphore(2)
        self.serial = asyncio.Lock()
        self.resume = self.slow_until = self.next_part = 0
        self.interval = 0.0

    def throttle(self, seconds):
        now = time.monotonic()
        self.resume = max(self.resume, now + seconds)
        self.slow_until = self.resume + 30
        self.interval = min(0.4, max(0.05, self.interval * 1.5))
        job = current_job.get()
        if job is not None:
            job["upload_waits"] = job.get("upload_waits", 0) + 1

    async def send(self, call):
        async with self.slots:
            if time.monotonic() >= self.slow_until:
                self.interval = 0
                return await call()
            async with self.serial:
                while (
                    delay := max(self.resume, self.next_part) - time.monotonic()
                ) > 0:
                    await asyncio.sleep(delay)
                self.next_part = time.monotonic() + self.interval
                return await call()


def install():
    # Pyrofork 2.3.69 launches four workers per file. Gate only the part RPC,
    # inside invoke's retry loop so every retry observes the shared cooldown.
    from pyrogram import raw
    from pyrogram.errors import FloodPremiumWait, FloodWait
    from pyrogram.session import Session

    original = Session.send
    if getattr(original, "_paced", False):
        return

    inside = ContextVar("inside_part", default=False)

    async def paced(self, data, *args, **kwargs):
        query = data
        if inside.get() or not isinstance(query, raw.functions.upload.SaveBigFilePart):
            return await original(self, query, *args, **kwargs)
        gate = getattr(self.client, "_upload_gate", None)
        if gate is None:
            gate = self.client._upload_gate = UploadGate()

        async def part():
            try:
                return await original(self, query, *args, **kwargs)
            except (FloodWait, FloodPremiumWait) as exc:
                gate.throttle(exc.value)
                raise

        token = inside.set(True)
        try:
            return await gate.send(part)
        finally:
            inside.reset(token)

    paced._paced = True
    Session.send = paced
    logging.getLogger(__name__).info("Telegram upload pacing enabled")
