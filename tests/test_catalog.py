import asyncio
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("MASTER_KEY", "catalog-test")
os.environ.setdefault("IV_KEY", "catalog-test")
from utils import avdict, catalog, missav


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("CATALOG_ENABLED", "1")
    monkeypatch.delenv("DEEPL_AUTH_KEY", raising=False)
    monkeypatch.setattr(catalog, "_cache", catalog.OrderedDict())
    monkeypatch.setattr(avdict, "_down", lambda: True)
    monkeypatch.setattr(catalog, "_sources", lambda code: [lambda c: {}])


def test_forward_metadata(monkeypatch):
    def getav(code):
        return missav.extract_getav_details(
            {
                "id": code,
                "descriptionZh": "一场跨越山海的旅行。",
                "title": "不是简介",
                "genres": ["剧情"],
            },
            "https://getav.net/zh/videos/abc-123",
        )

    def other(code):
        return {"genres": ["旅行"], "code": code}

    monkeypatch.setattr(catalog, "_sources", lambda code: [getav, other])
    msg = SimpleNamespace(video=SimpleNamespace(file_name="abc-123.mp4"))
    out = asyncio.run(catalog.forward_caption("收藏版", [msg], {}))
    assert out.startswith("ABC-123\n\n收藏版\n简介：一场跨越山海的旅行。")
    assert "标签：#剧情 #旅行" in out and out.endswith("类别：")
    assert "不是简介" not in out


def test_preserve(monkeypatch):
    async def lookup(code):
        return {"genres": ["旅行"], "categories": ["剧情"], "synopsis": "替换"}

    monkeypatch.setattr(catalog, "lookup", lookup)
    text = "ABC-123\n简介：原文\n标签：#原标签"
    out = asyncio.run(catalog.forward_caption(text, [], {}))
    assert (
        "原文" in out and "替换" not in out and "#原标签" in out and "#剧情" not in out
    )


@pytest.mark.parametrize("text", ["ABC-123 XYZ-456", "COVID-19", "普通文字"])
def test_no_lookup(text, monkeypatch):
    monkeypatch.setattr(catalog, "lookup", lambda *a: pytest.fail("unexpected lookup"))
    assert asyncio.run(catalog.forward_caption(text, [], {})) == text


def test_fanza_match_and_translate(monkeypatch):
    monkeypatch.setenv("FANZA_API_ID", "test")
    monkeypatch.setenv("FANZA_AFFILIATE_ID", "test")
    monkeypatch.setenv("DEEPL_AUTH_KEY", "test:fx")
    items = [
        {"content_id": "abc01234"},
        {
            "content_id": "abc00123",
            "imageURL": {"large": "https://pics.dmm.co.jp/large.jpg"},
            "description": "旅をする",
            "iteminfo": {"genre": [{"name": "ドラマ"}]},
        },
    ]

    def response(body):
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)

    monkeypatch.setattr(
        catalog.requests, "get", lambda *a, **kw: response({"result": {"items": items}})
    )

    def translate(url, **kw):
        assert kw["json"] == {"text": ["旅をする"], "target_lang": "ZH-HANS"}
        return response({"translations": [{"text": "去旅行"}]})

    monkeypatch.setattr(catalog.requests, "post", translate)
    assert catalog._fanza("ABC-123")["cover"] == "https://pics.dmm.co.jp/large.jpg"
    result = catalog._merge([catalog._fanza("ABC-123")])
    assert result["synopsis"] == "去旅行" and result["genres"] == ["剧情"]
    assert not catalog._fanza("ABC-12")
    items.append(items[-1])
    assert not catalog._fanza("ABC-123")


def test_thousand_requests(monkeypatch):
    calls = []

    def source(code):
        calls.append(code)
        return {"genres": ["剧情"], "synopsis": "一次旅行"}

    monkeypatch.setattr(catalog, "_sources", lambda code: [source])

    async def run():
        results = await asyncio.gather(
            *(catalog.lookup("ABC-123") for _ in range(1000))
        )
        assert all(row["synopsis"] == "一次旅行" for row in results)
        assert await catalog.lookup("ABC-123") == results[0]

    asyncio.run(run())
    assert calls == ["ABC-123"]


def test_failed_source_and_wrong_code(monkeypatch):
    def broken(code):
        raise TimeoutError()

    monkeypatch.setattr(
        catalog,
        "_sources",
        lambda code: [broken, lambda c: {"code": "ABC-1234", "synopsis": "错误资料"}],
    )
    assert asyncio.run(
        catalog.forward_caption("ABC-123", [], {})
    ) == catalog.caption.restructure_caption("ABC-123")


def test_snapshot_hit_no_external_query(monkeypatch):
    monkeypatch.setattr(
        avdict,
        "code_meta_load",
        lambda code: {
            "synopsis": "在山间旅行。",
            "genres": ["旅行"],
            "categories": ["旅行"],
        },
    )
    monkeypatch.setattr(catalog, "_sources", lambda code: pytest.fail("cache miss"))
    out = asyncio.run(catalog.forward_caption("abc123", [], {}))
    assert out.startswith("ABC-123\n\n简介：在山间旅行。") and "abc123" not in out


def test_disabled(monkeypatch):
    monkeypatch.setenv("CATALOG_ENABLED", "0")
    monkeypatch.setattr(catalog, "lookup", lambda *a: pytest.fail("unexpected query"))
    assert asyncio.run(
        catalog.forward_caption("ABC-123", [], {})
    ) == catalog.caption.restructure_caption("ABC-123")


def test_chinese_intro_preferred_to_translation(monkeypatch):
    from utils.javbus import parse_javbus_page

    page = '<h3>ABC-123 标题</h3><p><span class="header">簡介:</span>两人旅行。</p>'
    row = parse_javbus_page(page)
    monkeypatch.setattr(
        catalog,
        "_translate",
        lambda texts: pytest.fail("unnecessary translation") if texts else {},
    )
    merged = catalog._merge([{"ja": True, "synopsis": "旅行する"}, row])
    assert merged["synopsis"] == "两人旅行。"


def test_conflicting_album_filenames(monkeypatch):
    monkeypatch.setattr(catalog, "lookup", lambda *a: pytest.fail("ambiguous"))
    msgs = [
        SimpleNamespace(document=SimpleNamespace(file_name=f"XYZ-{n}.mp4"))
        for n in (123, 456)
    ]
    assert asyncio.run(catalog.forward_caption("原文", msgs, {})) == "原文"


def test_album_checks_later_captions(monkeypatch):
    monkeypatch.setattr(catalog, "lookup", lambda *a: pytest.fail("ambiguous album"))
    messages = [
        SimpleNamespace(caption=SimpleNamespace(markdown=code))
        for code in ("ABC-123", "XYZ-456")
    ]
    assert asyncio.run(catalog.forward_caption("ABC-123", messages, {})) == "ABC-123"


def test_same_code_multiple_versions(monkeypatch):
    monkeypatch.setattr(
        avdict,
        "code_meta_load",
        lambda code: {
            "synopsis": "中文简介",
            "genres": ["双飞", "pegging", "无码"],
            "badges": ["无码破解"],
            "categories": ["剧情"],
        },
    )

    async def run():
        for version in ("有码", "无码", "无码破解", ""):
            msg = SimpleNamespace(
                video=SimpleNamespace(file_name=f"ABC-123_{version}.mp4")
            )
            out = await catalog.forward_caption("ABC-123", [msg], {})
            assert "标签：#双飞 #pegging" in out
            assert out.splitlines()[-1] == "类别：" + ("#" + version if version else "")

    asyncio.run(run())


def test_mixed_tags():
    text = "ABC-123 #双飞 #pegging #无码破解"
    assert catalog.caption.restructure_caption(text).endswith(
        "标签：#双飞 #pegging\n类别：#无码破解"
    )
    assert catalog.caption.restructure_caption("ABC-123 #无码 #有码").endswith("类别：")
