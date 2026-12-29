"""Chinese metadata for forwarded captions. Never send user text to a provider."""

import asyncio
import logging
import os
import re
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from html import unescape

import requests

from utils import caption
from utils.avdict_seed import SEED_TAG_ALIASES
from utils.versions import split_tags

log = logging.getLogger(__name__)
_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="catalog")
_cache = OrderedDict()
_pending = {}
_FIELDS = ("synopsis", "genres")
_TAG_ALIASES = {
    "ドラマ": "剧情",
    "劇情": "剧情",
    "ドキュメンタリー": "纪录片",
    "紀錄片": "纪录片",
    "インタビュー": "访谈",
    "独占配信": "独家发行",
    "ペギング": "pegging",
    "雙飛": "双飞",
}


def codes(text):
    text = re.sub(r"https?://\S+", " ", text, flags=re.IGNORECASE)
    found = {f"FC2-PPV-{m[1]}" for m in caption._FC2_RE.finditer(text)}
    for m in caption._CODE_RE.finditer(caption._FC2_RE.sub(" ", text)):
        if m[1].upper() not in caption._CODE_BLACKLIST:
            found.add(m[0].upper())
    return found


def _zh(s):
    return bool(
        re.search(r"[\u3400-\u9fff]", s) and not re.search(r"[\u3040-\u30ff]", s)
    )


def _clean(s):
    s = unescape(re.sub(r"<[^>]*>", " ", str(s or "")))
    return " ".join(re.sub(r"https?://\S+|[*_\x60<>\[\]]", " ", s).split())


def _translate(texts):
    key = os.getenv("DEEPL_AUTH_KEY", "").strip()
    if not key or not texts:
        return {}
    host = "api-free" if key.endswith(":fx") else "api"
    try:
        r = requests.post(
            f"https://{host}.deepl.com/v2/translate",
            headers={"Authorization": f"DeepL-Auth-Key {key}"},
            json={"text": texts, "target_lang": "ZH-HANS"},
            timeout=(2, 3),
            allow_redirects=False,
        )
        r.raise_for_status()
        return {
            src: _clean(row["text"])
            for src, row in zip(texts, r.json()["translations"])
            if _zh(row["text"])
        }
    except (requests.RequestException, ValueError, KeyError, TypeError):
        log.warning("Catalog translation unavailable")
        return {}


def _fanza(code):
    api, affiliate = os.getenv("FANZA_API_ID"), os.getenv("FANZA_AFFILIATE_ID")
    if not api or not affiliate or code.startswith("FC2-"):
        return {}
    r = requests.get(
        "https://api.dmm.com/affiliate/v3/ItemList",
        params={
            "api_id": api,
            "affiliate_id": affiliate,
            "site": "FANZA",
            "service": "digital",
            "floor": "videoa",
            "keyword": code,
            "hits": 10,
            "output": "json",
        },
        timeout=(2, 3),
        allow_redirects=False,
    )
    r.raise_for_status()
    prefix, number = code.split("-")
    ident = re.compile(re.escape(prefix) + r"[-_]?0*" + str(int(number)), re.IGNORECASE)
    matches = [
        row
        for row in r.json()["result"]["items"]
        if any(
            ident.fullmatch(str(row.get(k, ""))) for k in ("content_id", "product_id")
        )
    ]
    if len(matches) != 1:
        return {}
    item = matches[0]
    return {
        "cover": (item.get("imageURL") or {}).get("large"),
        "genres": [g["name"] for g in item.get("iteminfo", {}).get("genre", [])],
        "synopsis": item.get("description") or item.get("comment"),
        "ja": True,
    }


def enrich_official(details):
    code = str(details.get("code") or "").upper()
    if not os.getenv("FANZA_API_ID") or not re.fullmatch(r"[A-Z]{2,7}-\d{3,5}", code):
        return
    row = _fetch(_fanza, code)
    if not row:
        return
    details["_official_cover"] = row.get("cover")
    if not details.get("genres") or not details.get("synopsis"):
        for key, value in _merge([row]).items():
            if value and not details.get(key):
                details[key] = value


def _sources(code):
    from utils import javbus

    yield javbus._getav_source_meta
    if not code.startswith("FC2-"):
        yield javbus.fetch_javbus_meta
        if os.getenv("FANZA_API_ID") and os.getenv("FANZA_AFFILIATE_ID"):
            yield _fanza
    yield javbus.fetch_javlibrary_meta


def _fetch(source, code):
    try:
        row = source(code) or {}
        if row.get("code") and row["code"].upper() != code:
            return {}
        if source.__name__ == "fetch_javbus_meta" and codes(row.get("title") or "") != {
            code
        }:
            return {}
        return row
    except Exception:  # noqa: BLE001 - isolate third-party providers
        log.info("Catalog source unavailable: %s", source.__name__)
        return {}


def _merge(rows):
    from utils import avdict

    synopsis, tags, names, need = [], [], [], []
    native = ""
    for row in rows:
        intro = _clean(row.get("synopsis"))[:600]
        if intro:
            synopsis.append(intro)
            if row.get("ja") or not _zh(intro):
                need.append(intro)
            elif not native:
                native = intro
        for raw in (row.get("genres") or [])[:20]:
            raw = _clean(raw)[:32]
            tag = SEED_TAG_ALIASES.get(raw, _TAG_ALIASES.get(raw, raw))
            if tag and tag not in tags:
                tags.append(tag)
                if not re.fullmatch(r"[a-zA-Z0-9_+-]+", tag) and (
                    not _zh(tag)
                    or (row.get("ja") and tag == raw and raw not in _TAG_ALIASES)
                ):
                    need.append(tag)
        names.extend(_clean(x) for x in row.get("actresses_cn") or [] if _zh(x))
    if native:
        need = [t for t in need if t not in synopsis]
    translated = _translate(list(dict.fromkeys(need))[:45])

    def localized(text):
        return translated.get(text, "") if text in need else text

    intro = native or next((localized(s) for s in synopsis if localized(s)), "")
    tags = avdict.select_tags([localized(t) for t in tags if localized(t)], limit=12)
    tags, _ = split_tags(tags)
    return {
        "synopsis": intro,
        "genres": tags,
        "actresses_cn": list(dict.fromkeys(names))[:6],
    }


async def _lookup(code):
    from utils import avdict

    run = asyncio.get_running_loop().run_in_executor
    old = await run(_pool, avdict.code_meta_load, code) or {}
    if all(old.get(k) for k in _FIELDS) and _zh(old["synopsis"]):
        return await run(_pool, _merge, [old])
    sources = list(_sources(code))
    jobs = [run(_pool, _fetch, src, code) for src in sources]
    done, pending = await asyncio.wait(jobs, timeout=3)
    for job in pending:
        job.cancel()
    for src, job in zip(sources, jobs):
        log.info("catalog provider=%s status=%s", getattr(src, "__name__", "provider"),
                 "timeout" if job in pending else "hit" if job.result() else "miss")
    rows = [job.result() for job in jobs if job in done and job.result()]
    result = await run(_pool, _merge, [old, *rows])
    if rows and any(result.values()):
        await run(_pool, avdict.code_meta_save, code, result)
    return result


async def _fill(code):
    try:
        result = await asyncio.wait_for(_lookup(code), timeout=9)
        ttl = 3600 if all(result.get(k) for k in _FIELDS) else 90
        _cache[code] = (time.monotonic() + ttl, result)
        if len(_cache) > 512:
            _cache.popitem(last=False)
        return result
    except Exception as exc:  # noqa: BLE001 - enrichment is optional
        log.info("Catalog skipped: %s", type(exc).__name__)
        return {}
    finally:
        _pending.pop(code, None)


async def lookup(code):
    expires, value = _cache.get(code, (0, None))
    if expires > time.monotonic():
        _cache.move_to_end(code)
        return value
    if code not in _pending:
        if len(_pending) >= 6:
            return {}
        _pending[code] = asyncio.create_task(_fill(code))
    return await asyncio.shield(_pending[code])


async def forward_caption(text, messages, settings):
    fallback = caption.restructure_caption(text) or text
    if os.getenv("CATALOG_ENABLED", "1").lower() in ("0", "false", "off"):
        return fallback
    try:
        found = codes(text)
        evidence = [text]
        filenames = []
        compact = re.fullmatch(r"\s*([a-zA-Z]{2,7})[_ ]?(\d{3,5})\s*", text)
        if compact:
            found.update(codes(f"{compact[1]}-{compact[2]}"))
        for msg in messages:
            other = getattr(getattr(msg, "caption", None), "markdown", None)
            if other and other != text:
                evidence.append(other)
                found.update(codes(other))
            for kind in ("video", "document", "audio"):
                name = getattr(getattr(msg, kind, None), "file_name", None)
                if name:
                    evidence.append(name)
                    filenames.append(name)
                    found.update(codes(name))
                    stem = os.path.splitext(os.path.basename(name))[0]
                    match = re.fullmatch(r"([a-zA-Z]{2,7})[_ ]?(\d{3,5})", stem)
                    if match:
                        found.update(codes(f"{match[1]}-{match[2]}"))
        if len(found) != 1:
            return text if len(found) > 1 else fallback
        code = found.pop()
        meta = await lookup(code)
        _, versions = split_tags([], evidence)
        from utils.versions import release_info, release_labels
        release = release_info(text, versions)
        if not release["model"]:
            file_info = release_info(" ".join(filenames), versions, filename=True)
            if file_info["model"]:
                file_info["subtitle"] = release["subtitle"]
                release = file_info
        if not any(meta.values()) and not versions and not release_labels(release):
            return fallback
        data = caption.parse_details(text) or {"title": "" if compact else text}
        data["code"] = code
        original = data["title"]
        intro = _clean(meta.get("synopsis"))
        if (
            intro
            and intro not in original
            and not re.search(r"(简介|簡介|剧情介绍)\s*[：:]\s*\S", original)
        ):
            data["title"] = (original + "\n简介：" + intro[:360]).strip()
        for key, source in (
            ("genres", "genres"),
            ("actresses_cn", "actresses_cn"),
        ):
            if not data.get(key):
                data[key] = meta.get(source) or []
        _, data["badges"] = split_tags(data.get("badges", []), evidence)
        data["badges"].extend(release_labels(release))
        suffix = settings.get("caption") or ""
        budget = 1024 - len(suffix.encode("utf-16-le")) // 2 - (2 if suffix else 0)
        if budget < 64:
            return fallback
        result = caption._render_skeleton(data, budget)
        if len(result.encode("utf-16-le")) // 2 > budget or (
            original and original not in result
        ):
            return fallback
        return result
    except Exception as exc:  # noqa: BLE001 - keep delivery available
        log.info("Catalog skipped: %s", type(exc).__name__)
        return fallback
