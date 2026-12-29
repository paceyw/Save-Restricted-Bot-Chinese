import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from utils import task_history
from utils.versions import chinese_rank, site_flags, split_tags


@pytest.mark.parametrize(
    "site,slug,title,expected",
    [
        ("missav", "abc-123", "【有碼】【中文字幕】", ["有码", "中文字幕"]),
        ("missav", "abc-123", "【無碼修正】", ["无码修正"]),
        ("missav", "abc-123-uncensored", "【無碼修正】", ["无码修正"]),
        ("missav", "abc-123-uncensored-leaked-c", "", ["无码流出", "中文字幕"]),
        ("missav", "abc-123-uncensored-leak", "", ["无码破解"]),
        ("missav", "abc-123-leak", "", ["流出"]),
        ("missav", "abc-123-leakage", "无中文字幕", []),
        ("avsea", "abc-123", "ABC-123 无码免费在线看", []),
        ("avsea", "abc-123-uncensored", "【中字】", ["无码破解", "中文字幕"]),
        ("getav", "abc-123", "[无码/中文字幕]", ["无码", "中文字幕"]),
        ("getav", "abc-123", "有碼 無碼 支持中文字幕", []),
        ("getav", "abc-123", "原版", []),
        ("avsea", "abc-123", "無碼免費在線看", []),
        ("missav", "abc-123", "非 無碼 无 中文字幕", []),
        ("missav", "abc-123", "not uncensored", []),
        ("missav", "abc-123", "【繁中字幕】【無碼修正】", ["无码修正", "中文字幕"]),
    ],
)
def test_site_flags(site, slug, title, expected):
    assert site_flags(site, slug, title) == expected


def test_content_independent_of_release():
    assert split_tags(["#双飞", "#pegging", "#無碼修正", "#中文字幕"]) == (
        ["双飞", "pegging"],
        ["无码修正", "中文字幕"],
    )


def test_language_rank():
    assert chinese_rank("zh_CN") > chinese_rank("zh-Hant") > chinese_rank("", "繁體")
    assert not chinese_rank("en", "Chinese")
    assert not chinese_rank("zh-fake")


def test_journal_privacy_and_restart(monkeypatch):
    table = MagicMock()
    table.create_index = AsyncMock()
    table.update_many = AsyncMock()
    table.update_one = AsyncMock()
    monkeypatch.setattr(task_history, "_collection", None)
    task = dict(
        uid=1,
        id="t",
        type="dl",
        status="running",
        created_at=1,
        url="https://missav.ai/cn/abc-123-ch-sub?private=value",
        source_url="signed",
        message="private",
        result="secret",
    )

    async def run():
        await task_history.initialize({"task_history": table})
        await task_history.record(task)

    asyncio.run(run())
    table.update_many.assert_awaited_once_with(
        {"status": {"$in": ["running", "queued"]}}, {"$set": {"status": "interrupted"}}
    )
    doc = table.update_one.await_args.args[1]["$set"]
    assert doc["code"] == "ABC-123"
    assert set(doc) == {"uid", "type", "status", "created_at", "expires", "code"}
    task["url"] = "https://unknown.example/abc-123"
    assert "code" not in task_history.snapshot(task)


def test_avsea_indexed_nuxt_and_metadata(monkeypatch):
    monkeypatch.setenv("MASTER_KEY", "test-only")
    monkeypatch.setenv("IV_KEY", "test-only")
    from utils import avsea

    page = """<meta property="og:title" content="ABC-123 无码免费在线看, 演员, 简介">
    <script id="__NUXT_DATA__">[{"type":1,"label":2,"value":3},
    "UrlHls","中文字幕","https://example.org/stream.m3u8"]</script>"""
    assert avsea.extract_lines(page) == [
        {"label": "中文字幕", "value": "https://example.org/stream.m3u8"}
    ]
    details = avsea.extract_details(page, "https://avsea.site/movies/abc-123")
    assert details["code"] == "ABC-123" and details["badges"] == []
    assert details["actresses"] == ["演员"]
