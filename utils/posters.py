"""Validated album photos and separate Telegram video thumbnails."""
import logging
import os
import re
import time
from hashlib import sha256
from tempfile import NamedTemporaryFile
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image, ImageOps, ImageFilter, ImageStat

from utils.missav import cover_url_allowed

log = logging.getLogger(__name__)
MAX_BYTES = 10 * 1024 * 1024
HOSTS = {"www.javbus.com", "javbus.com", "www.javlibrary.com", "pics.dmm.co.jp",
         "pics.dmm.com", "avsea.site", "www.avsea.site", "img.avseacdn.com"}


def _fetch(url):
    for _ in range(3):
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.username is not None
                or parsed.port not in (None, 443) or "\\" in parsed.netloc
                or not (parsed.hostname in HOSTS or cover_url_allowed(url))):
            return
        with requests.get(url, stream=True, timeout=(3, 5), allow_redirects=False) as r:
            if r.is_redirect:
                if parsed.hostname == "pics.dmm.co.jp":
                    return None  # missing products may redirect to generic art
                url = urljoin(url, r.headers["Location"])
                continue
            r.raise_for_status()
            data = BytesIO()
            for chunk in r.iter_content(65536):
                if data.tell() + len(chunk) > MAX_BYTES:
                    return
                data.write(chunk)
            return data.getvalue()


def _decode(raw):
    with Image.open(BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as im:
        w, h = im.size
        if min(w, h) < 180 or max(w, h) > 3 * min(w, h) or w*h > 16000000:
            raise ValueError("invalid poster dimensions")
        original = (im.format == "JPEG" and im.mode == "RGB" and
                    max(w, h) <= 3840 and im.getexif().get(274, 1) == 1)
        im.thumbnail((3840, 3840))
        image = ImageOps.exif_transpose(im).convert("RGB")
        return image, raw if original else None


def _candidate(url):
    root = os.getenv("POSTER_CACHE_DIR")
    if root:
        folder = Path(root)
        path = folder / (sha256(url.encode()).hexdigest() + ".poster")
        try:
            if time.time() - path.stat().st_mtime < 86400 and path.stat().st_size <= MAX_BYTES:
                return _decode(path.read_bytes())
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            pass
    raw = _fetch(url)
    if not raw:
        return None
    result = _decode(raw)
    if root:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=folder, delete=False) as tmp:
                tmp.write(raw)
            os.replace(tmp.name, path)
            entries = sorted(folder.glob("*.poster"), key=lambda p: p.stat().st_mtime)
            for old in entries[:-128]:
                old.unlink(missing_ok=True)
        except OSError:
            log.info("poster cache unavailable")
    return result


def _score(image):
    # Compare detail only at equal resolution. Edge contrast is a heuristic.
    sample = image.convert("L")
    sample.thumbnail((512, 512))
    edges = sample.filter(ImageFilter.FIND_EDGES)
    contrast = ImageStat.Stat(edges.crop((1, 1, edges.width-1, edges.height-1))).stddev[0]
    return image.width * image.height, contrast


def official_covers(code):
    match = re.fullmatch(r"([A-Z]{2,7})-(\d{3,5})", code)
    if not match:
        return []
    prefix, number = match.groups()
    cid = prefix.lower() + number.zfill(5)
    return [f"https://pics.dmm.co.jp/digital/video/{cid}/{cid}pl.jpg"]


def save_poster(page, thumbnail, details, path):
    code = str(details.get("code") or "").upper()
    covers = [details.get("_official_cover"), *official_covers(code), *details.get("_covers", [])]
    best = None
    best_score = (0, 0.0)
    seen = set()
    for raw in [*covers, thumbnail]:
        if not raw:
            continue
        try:
            url = urljoin(page, raw.strip())
            if url in seen:
                continue
            seen.add(url)
            candidate = _candidate(url)
            if not candidate:
                continue
            image, raw = candidate
            score = _score(image)
            if score > best_score:
                best, original, best_score = image, raw, score
                host = urlsplit(url).hostname
        except Exception as exc:
            log.info("poster candidate skipped (%s)", type(exc).__name__)
    if best is None:
        log.info("no valid poster, sending video without album photo")
        return None
    try:
        if max(best.size) < 1280 and os.getenv("POSTER_SHARPEN") == "1":
            best = best.filter(ImageFilter.UnsharpMask(radius=1, percent=65, threshold=4))
            original = None
        if original:
            Path(path).write_bytes(original)
        else:
            best.save(path, "JPEG", quality=93)
        if Path(path).stat().st_size > MAX_BYTES:
            best.thumbnail((2048, 2048))
            best.save(path, "JPEG", quality=88)
        log.info("poster selected from %s %dx%d original=%s", host, *best.size, bool(original))
        best.thumbnail((320, 320))
        best.save(path + ".thumb.jpg", "JPEG", quality=85)
        return path
    except OSError:
        Path(path).unlink(missing_ok=True)
        Path(path + ".thumb.jpg").unlink(missing_ok=True)
        return None
