"""Validated album photos and separate Telegram video thumbnails."""
import logging
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image, ImageOps

from utils.missav import cover_url_allowed

log = logging.getLogger(__name__)
MAX_BYTES = 10 * 1024 * 1024
HOSTS = {"www.javbus.com", "javbus.com", "www.javlibrary.com", "pics.dmm.co.jp",
         "pics.dmm.com", "avsea.site", "www.avsea.site"}


def _fetch(url):
    for _ in range(3):
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.username is not None
                or parsed.port not in (None, 443) or "\\" in parsed.netloc
                or not (parsed.hostname in HOSTS or cover_url_allowed(url))):
            return
        with requests.get(url, stream=True, timeout=(3, 5), allow_redirects=False) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers["Location"])
                continue
            r.raise_for_status()
            data = BytesIO()
            for chunk in r.iter_content(65536):
                if data.tell() + len(chunk) > MAX_BYTES:
                    return
                data.write(chunk)
            with Image.open(data, formats=("JPEG", "PNG", "WEBP")) as im:
                w, h = im.size
                if min(w, h) < 180 or max(w, h) > 3 * min(w, h) or w*h > 16000000:
                    return
                im.thumbnail((3840, 3840))
                return ImageOps.exif_transpose(im).convert("RGB")


def save_poster(page, thumbnail, details, path):
    covers = list(details.get("_covers") or [])
    code = details.get("code")
    if code:
        from utils import catalog
        if catalog.codes(code) == {code}:
            covers.insert(0, catalog._fetch(catalog._fanza, code).get("cover"))
    best = None
    seen = set()
    for raw in [*covers, thumbnail]:
        if not raw:
            continue
        try:
            url = urljoin(page, raw.strip())
            if url in seen:
                continue
            seen.add(url)
            image = _fetch(url)
            if image and (best is None or image.width*image.height > best.width*best.height):
                best = image
                host = urlsplit(url).hostname
        except Exception as exc:
            log.info("poster candidate skipped (%s)", type(exc).__name__)
    if best is None:
        log.info("no valid poster, sending video without album photo")
        return None
    try:
        best.save(path, "JPEG", quality=93)
        if Path(path).stat().st_size > MAX_BYTES:
            best.thumbnail((2048, 2048))
            best.save(path, "JPEG", quality=88)
        best.thumbnail((320, 320))
        best.save(path + ".thumb.jpg", "JPEG", quality=85)
        log.info("poster selected from %s", host)
        return path
    except OSError:
        Path(path).unlink(missing_ok=True)
        Path(path + ".thumb.jpg").unlink(missing_ok=True)
        return None
