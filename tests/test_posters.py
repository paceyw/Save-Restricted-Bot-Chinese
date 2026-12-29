from io import BytesIO

from PIL import Image

from utils import posters
from utils.missav import page_poster


class Response:
    def __init__(self, data):
        self.data = data
        self.is_redirect = isinstance(data, str)
        self.headers = {"Location": data}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        yield self.data


def picture(size):
    out = BytesIO()
    Image.new("RGB", size).save(out, "PNG")
    return out.getvalue()


def test_best_cover(monkeypatch, tmp_path):
    urls = {"https://pics.dmm.co.jp/a": picture((1600, 900)),
            "https://missav.ai/b": picture((640, 480))}
    monkeypatch.setattr(posters.requests, "get", lambda url, **kw: Response(urls[url]))
    path = str(tmp_path / "cover.jpg")
    assert posters.save_poster("https://missav.ai/item", "/b", {"_covers": ["//pics.dmm.co.jp/a"]}, path) == path
    with Image.open(path) as image:
        assert image.size == (1600, 900) and image.format == "JPEG"
    with Image.open(path + ".thumb.jpg") as image:
        assert image.size == (320, 180) and image.format == "JPEG"


def test_no_fake_cover(monkeypatch, tmp_path):
    seen = []

    def get(url, **kw):
        seen.append(url)
        return Response("https://evil.example/a" if url.endswith("a") else b"<html>")

    monkeypatch.setattr(posters.requests, "get", get)
    assert posters.save_poster("https://missav.ai/", "/b", {"_covers": ["/a"]}, str(tmp_path / "c.jpg")) is None
    assert seen == ["https://missav.ai/a", "https://missav.ai/b"]
    assert not list(tmp_path.iterdir())


def test_poster_markup():
    assert page_poster("""<meta content="/a?x=1&amp;y=2" data-x="1" property='og:image'>""") == "/a?x=1&y=2"


def test_official_jpeg_cache_and_original(tmp_path, monkeypatch):
    monkeypatch.setenv("POSTER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("POSTER_SHARPEN", raising=False)
    out = BytesIO()
    Image.new("RGB", (800, 537)).save(out, "JPEG", quality=81)
    urls = []
    def fetch(url):
        urls.append(url)
        return out.getvalue()
    monkeypatch.setattr(posters, "_fetch", fetch)
    path = tmp_path / "file.jpg"
    for _ in range(2):
        posters.save_poster("", "", {"code": "MIRD-217"}, str(path))
        assert path.read_bytes() == out.getvalue()
    assert urls == ["https://pics.dmm.co.jp/digital/video/mird00217/mird00217pl.jpg"]
    assert not posters.official_covers("FC2-PPV-123456")
    assert not posters.official_covers("../a")
    monkeypatch.setenv("POSTER_SHARPEN", "1")
    posters.save_poster("", "", {"code": "MIRD-217"}, str(path))
    assert Image.open(path).size == (800, 537)
