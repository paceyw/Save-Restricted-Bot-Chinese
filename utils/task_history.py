"""Single-process Mongo task journal. Never persist messages, media URLs or errors."""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)
_collection = None


def snapshot(task):
    doc = {k: task[k] for k in ("uid", "type", "status", "created_at")}
    for key in (
        "started_at",
        "finished_at",
        "upload_waits",
        "receipts",
        "download_bytes",
        "upload_bytes",
        "download_seconds",
        "upload_seconds",
    ):
        if task.get(key) is not None:
            doc[key] = task[key]
    doc["expires"] = datetime.now(timezone.utc) + timedelta(days=1)
    if task["type"] == "dl":
        try:
            page = urlsplit(task.get("url") or "")
            if (page.hostname or "").lower() in {
                "missav.ai",
                "missav.live",
                "getav.net",
                "avsea.site",
            }:
                match = re.fullmatch(
                    r"([a-z]{2,7}-\d{2,5}|fc2-ppv-\d{3,8}|heyzo-\d{3,5}|\d{6}-\d{3,4})"
                    r"(?:-(?:uncensored|leak|leaked|chinese-subtitle|ch-sub|c))*",
                    page.path.rstrip("/").split("/")[-1],
                    re.IGNORECASE,
                )
                if match:
                    doc["code"] = match[1].upper()
        except ValueError:
            pass
    return doc


async def initialize(db):
    global _collection
    table = db["task_history"]
    try:
        await table.create_index("expires", expireAfterSeconds=0)
        await table.create_index([("uid", 1), ("created_at", -1)])
        await table.update_many(
            {"status": {"$in": ["running", "queued"]}},
            {"$set": {"status": "interrupted"}},
        )
    except Exception as exc:
        logger.warning("Task history unavailable (%s)", type(exc).__name__)
        return
    _collection = table


async def record(task):
    if _collection is None:
        return
    try:
        await asyncio.wait_for(
            _collection.update_one(
                {"_id": task["id"]}, {"$set": snapshot(task)}, upsert=True
            ),
            timeout=1,
        )
    except Exception as exc:
        logger.warning("Task history write skipped (%s)", type(exc).__name__)


async def recent(uid):
    if _collection is None:
        return None
    try:
        query = {"uid": uid, "expires": {"$gt": datetime.now(timezone.utc)}}
        return await asyncio.wait_for(
            _collection.find(query).sort("created_at", -1).to_list(length=10), timeout=3
        )
    except Exception as exc:
        logger.warning("Task history read failed (%s)", type(exc).__name__)
        return None
