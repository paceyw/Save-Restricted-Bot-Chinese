"""missav 番号搜索卡片 tests (issue #16, 规格 §2 方案A + D2 定稿).

Covers:
  - 番号四层归一化（FC2 / HEYZO / 纯数字 / 字母-数字）与 URL 拒识,
  - _parse_missav_search_html 对手造 fixture 的解析（标题/href/缩略图、
    非视频页锚点过滤、slug 去重、≤10 条上限、badge 推断）,
  - 搜索被 CF 拦 / 无结果的明确中文提示,
  - 搜索卡片交互：唯一命中也出卡片（D2）、封面 photo 卡、分页（下一页）、
    选中回调 → discover_missav_variants → 版本卡片或直接入队,
  - batch.py 纯文本路径 route_code_search 的路由判定.

Harness convention mirrors tests/test_missav_route.py: stubbed heavy deps,
real plugins.ytdl module, no network anywhere (页面与搜索均为 monkeypatch).
"""

import asyncio
import re as _re

import pytest

from tests.test_missav_route import (  # noqa: F401
    _FakeMessage, _FakeQuery, _queue_state,
    ytdl,
)


@pytest.fixture(autouse=True)
def _mute_other_sources(ytdl, monkeypatch):
    """默认静默 getav/avsea 搜索源；需要真实解析的测试取 reals 恢复。"""
    reals = {"getav": ytdl._getav_search, "avsea": ytdl._avsea_search}
    monkeypatch.setattr(ytdl, "_getav_search", lambda code, hosts=(): ([], None))
    monkeypatch.setattr(ytdl, "_avsea_search", lambda code: ([], None))
    async def no_track(url):
        return False
    monkeypatch.setattr(ytdl, "probe_missav_subtitle", no_track)
    yield reals


# ─── 番号归一化（四层正则） ────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("SSIS-405", "SSIS-405"),
    ("ssis405", "SSIS-405"),
    ("ssis 405", "SSIS-405"),
    ("ssis_405", "SSIS-405"),
    ("fc2-ppv-1234567", "FC2-PPV-1234567"),
    ("FC2PPV 1234567", "FC2-PPV-1234567"),
    ("fc2-1234567", "FC2-PPV-1234567"),
    ("HEYZO-1234", "HEYZO-1234"),
    ("heyzo1234", "HEYZO-1234"),
    ("092014_887", "092014-887"),
    ("092014-887", "092014-887"),
    ("1234", "1234"),
])
def test_normalize_video_code_layers(ytdl, raw, expected):
    assert ytdl._normalize_video_code(raw) == expected


@pytest.mark.parametrize("raw", [
    "https://missav.ai/sone-543",
    "missav.ai/sone-543",
    "https://example.com/video 123",
    "",
    None,
    "看这个",
    "https://t.me/fancha103/7823",
])
def test_normalize_video_code_rejects_urls_and_junk(ytdl, raw):
    assert ytdl._normalize_video_code(raw) is None


# ─── 搜索结果页解析（手造 fixture） ────────────────────────────────────────────

def _result_card(href, thumb, code, title):
    return (
        f'<a href="{href}" class="group">'
        f'<img src="{thumb}" loading="lazy" alt="cover">'
        f'<p class="text-secondary">{code}</p>'
        f'<h2 class="text-xs truncate">{title}</h2>'
        f'</a>'
    )


SEARCH_HTML = """
<html><head><title>「ssis-405」的搜索结果 - MissAV</title></head>
<body>
<div class="grid grid-cols-2 gap-4">
  """ + _result_card(
      "https://missav.ai/dm5/ssis-405-uncensored-leak-chinese-subtitle",
      "https://cdn.example/ssis405-uc-cn.jpg",
      "SSIS-405", "SSIS-405 無碼破解中文字幕 播放") + """
  """ + _result_card(
      "https://missav.ai/cn/ssis-405-chinese-subtitle",
      "https://cdn.example/ssis405-cn.jpg",
      "SSIS-405", "SSIS-405 中文字幕 播放") + """
  """ + _result_card(
      "https://missav.ai/ssis-405",
      "https://cdn.example/ssis405.jpg",
      "SSIS-405", "SSIS-405 原版 播放") + """
  <a href="https://missav.ai/dm278/chinese-subtitle" class="listing">中文分类</a>
  <a href="/actresses/sora" class="actress">actor</a>
  <a href="#top">Top</a>
</div>
</body></html>
"""


def test_parse_missav_search_html_filters_and_dedupes(ytdl):
    results = ytdl._parse_missav_search_html(SEARCH_HTML)
    # 分类/演员/锚点链接被过滤；同一部片的三个版本都保留（slug 不同）
    assert [r["href"] for r in results] == [
        "https://missav.ai/dm5/ssis-405-uncensored-leak-chinese-subtitle",
        "https://missav.ai/cn/ssis-405-chinese-subtitle",
        "https://missav.ai/ssis-405",
    ]
    assert all(r["thumb"].startswith("https://cdn.example/") for r in results)
    assert "SSIS-405" in results[0]["title"]
    # badge：组合页 = 无码破解·中文字幕；cn 页 = 中文字幕；原版无 badge
    assert results[0]["badges"] == "无码破解·中文字幕"
    assert results[1]["badges"] == "中文字幕"
    assert results[2]["badges"] == ""


def test_parse_missav_search_html_resolves_relative_links(ytdl):
    html = _result_card("/cn/ssis-405-chinese-subtitle", "/img/x.jpg",
                        "SSIS-405", "相对链接版本")
    results = ytdl._parse_missav_search_html(
        html, base="https://missav.ws/search/SSIS-405")
    assert len(results) == 1
    assert results[0]["href"] == "https://missav.ws/cn/ssis-405-chinese-subtitle"
    assert results[0]["thumb"] == "https://missav.ws/img/x.jpg"


def test_parse_missav_search_html_caps_at_ten(ytdl):
    html = "".join(
        _result_card(f"https://missav.ai/ssis-{n}", f"https://cdn/{n}.jpg",
                     f"SSIS-{n}", f"result {n}")
        for n in range(1, 16)
    )
    results = ytdl._parse_missav_search_html(html)
    assert len(results) == 10


def test_parse_missav_search_html_empty_and_garbage(ytdl):
    assert ytdl._parse_missav_search_html("") == []
    assert ytdl._parse_missav_search_html("<p>no anchors here</p>") == []


# ─── 搜索失败路径 ──────────────────────────────────────────────────────────────

class _Card(_FakeMessage):
    """Fake user message with editable notices, photo card and text cards."""

    def __init__(self, text=""):
        super().__init__(text)
        self.notices = []
        self.photos = []
        self.cards = []

    async def reply_text(self, text, *a, **kw):
        self.replies.append(text)
        notice = _Notice(text, reply_markup=kw.get("reply_markup"))
        self.notices.append(notice)
        return notice

    async def reply_photo(self, url, caption=None, reply_markup=None):
        self.photos.append((url, caption, reply_markup))
        card = _Notice(caption, reply_markup=reply_markup)
        self.cards.append(card)
        return card


class _Notice:
    def __init__(self, text="", reply_markup=None):
        self.text = text
        self.reply_markup = reply_markup
        self.edits = []
        self.markups = []
        self.deleted = False

    async def edit_text(self, text, *a, **kw):
        self.edits.append(text)
        self.text = text
        if "reply_markup" in kw:
            self.reply_markup = kw["reply_markup"]

    async def edit_reply_markup(self, reply_markup=None):
        self.markups.append(reply_markup)
        self.reply_markup = reply_markup

    async def edit_caption(self, text, *a, **kw):
        self.edits.append(text)
        self.text = text
        if "reply_markup" in kw:
            self.reply_markup = kw["reply_markup"]
        self.text = text

    async def delete(self):
        self.deleted = True


def test_search_blocked_message(ytdl, monkeypatch):
    def fake_search(code, m_hosts, g_hosts):
        return None, "**__搜索页被 Cloudflare 拦截，请稍后再试__**"

    monkeypatch.setattr(ytdl, "_search_both", fake_search)
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    assert any("Cloudflare" in n.text for n in msg.notices)


def test_search_no_results_message(ytdl, monkeypatch):
    monkeypatch.setattr(ytdl, "_search_both", lambda code, m, g: ([], None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    assert any("未找到" in n.text for n in msg.notices)
    assert msg.notices[-1].reply_markup.buttons[0][0].url.endswith("/movie/SSIS-405")
    assert not msg.photos


def test_search_unrecognized_code_message(ytdl):
    msg = _Card("hello")
    asyncio.run(ytdl.start_missav_search(msg, "看这个"))
    assert any("无法识别番号" in r for r in msg.replies)
    assert not msg.photos and not msg.cards


# ─── 卡片交互 ──────────────────────────────────────────────────────────────────

def _search_results(ytdl, code="SSIS-405", n=3):
    return [
        {"title": f"SSIS-405 版本{i}", "href": f"https://missav.ai/ssis-405{'-x' * i}",
         "thumb": f"https://cdn.example/{i}.jpg", "badges": "中文字幕" if i else ""}
        for i in range(n)
    ]


def test_search_card_shows_cover_and_rows_even_for_single_hit(ytdl, monkeypatch):
    monkeypatch.setattr(
        ytdl, "_missav_search", lambda code, hosts: (_search_results(ytdl, n=1), None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    # D2：唯一命中也出卡片确认；封面 photo 卡先行
    assert len(msg.photos) == 1
    markup = msg.photos[0][2]
    assert len(markup.buttons) == 2
    assert markup.buttons[0][0].url == "https://ltxlib.dpdns.org/movie/SSIS-405"
    assert markup.buttons[1][0].callback_data.endswith(":0")
    assert "中文字幕" not in markup.buttons[1][0].text   # badge "" → 不加
    assert "SSIS-405" in markup.buttons[0][0].text
    prompt = ytdl._SEARCH_PROMPTS[42]
    assert prompt["is_photo"] is True and prompt["card"] is msg.cards[0]


def test_search_card_badge_shown_and_text_fallback_without_thumb(ytdl, monkeypatch):
    results = _search_results(ytdl, n=2)
    for r in results:
        r["thumb"] = ""                    # no covers at all → text-only card
    monkeypatch.setattr(ytdl, "_missav_search", lambda code, hosts: (results, None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    assert not msg.photos                 # no cover → never a photo card
    assert len(msg.notices) >= 1
    markup = msg.notices[-1].reply_markup
    assert markup is not None
    assert "｜中文字幕" in markup.buttons[2][0].text


def test_search_pagination_next_page_footer(ytdl, monkeypatch):
    monkeypatch.setattr(
        ytdl, "_missav_search", lambda code, hosts: (_search_results(ytdl, n=8), None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    markup = msg.photos[0][2]
    # page 0: 6 rows + footer nav
    assert len(markup.buttons) == 8
    assert "下一页" in markup.buttons[-1][0].text
    # turn the page via the footer callback
    token = ytdl._SEARCH_PROMPTS[42]["token"]
    query = _FakeQuery(42, f"srchpage:{token}:1",
                       _re.compile(r"^srchpage:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_page_callback(None, query))
    card = msg.cards[0]
    assert len(card.markups) == 1
    page2 = card.markups[0]
    assert len(page2.buttons) == 4
    assert page2.buttons[0][0].url == markup.buttons[0][0].url
    assert "上一页" in page2.buttons[-1][0].text
    assert "下一页" not in page2.buttons[-1][0].text


def test_search_pick_single_variant_enqueues_directly(ytdl, monkeypatch):
    state = _queue_state(monkeypatch)

    async def fake_discover(url, hosts=None):
        return [("raw", url, "原版")]

    monkeypatch.setattr(
        ytdl, "_missav_search", lambda code, hosts: (_search_results(ytdl, n=1), None))
    monkeypatch.setattr(ytdl, "discover_missav_variants", fake_discover)
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    token = prompt["token"]

    query = _FakeQuery(42, f"srch:{token}:0",
                       _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, query))
    # 选中后先进操作卡片（预览/下载/返回），prompt 保留
    assert 42 in ytdl._SEARCH_PROMPTS
    assert prompt["picked"]["href"] == "https://missav.ai/ssis-405"
    assert "已选择" in msg.cards[0].edits[0]
    act_query = _FakeQuery(42, f"srchact:{token}:dl",
                           _re.compile(r"^srchact:([0-9a-f]+):(dl|back)$"))
    asyncio.run(ytdl.search_action_callback(None, act_query))
    # 下载确认后 prompt 消费，任务以选中 href 入队
    assert 42 not in ytdl._SEARCH_PROMPTS
    task = state["enqueued"][0]
    assert task["url"] == "https://missav.ai/ssis-405"
    assert task["want_subtitle"] is False
    assert any("加入队列" in r for r in msg.replies)


def test_search_pick_multi_variant_goes_to_mav_card(ytdl, monkeypatch):
    state = _queue_state(monkeypatch)

    async def fake_discover(url, hosts=None):
        return [
            ("raw", url, "原版"),
            ("cn", url + "-chinese-subtitle", "中文字幕"),
        ]

    monkeypatch.setattr(
        ytdl, "_missav_search", lambda code, hosts: (_search_results(ytdl, n=1), None))
    monkeypatch.setattr(ytdl, "discover_missav_variants", fake_discover)
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    query = _FakeQuery(42, f"srch:{prompt['token']}:0",
                       _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, query))
    act_query = _FakeQuery(42, f"srchact:{prompt['token']}:dl",
                           _re.compile(r"^srchact:([0-9a-f]+):(dl|back)$"))
    asyncio.run(ytdl.search_action_callback(None, act_query))
    # >1 版本 → 进 mav 版本卡片流程，不直接入队
    assert 42 in ytdl._MISSAV_PROMPTS
    assert state["enqueued"] == []
    assert ytdl._MISSAV_PROMPTS[42]["variants"][0][0] == "cn"


def test_search_pick_expired_prompt_rejected(ytdl, monkeypatch):
    import time as _time
    _queue_state(monkeypatch)
    monkeypatch.setattr(
        ytdl, "_missav_search", lambda code, hosts: (_search_results(ytdl, n=1), None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    prompt["created_at"] = _time.time() - ytdl._GETAV_PROMPT_TTL - 1
    query = _FakeQuery(42, f"srch:{prompt['token']}:0",
                       _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, query))
    assert query.answers and "过期" in query.answers[0][0]


def test_discard_search_prompts(ytdl, monkeypatch):
    monkeypatch.setattr(
        ytdl, "_missav_search", lambda code, hosts: (_search_results(ytdl, n=1), None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    assert ytdl.discard_search_prompts(42) == 1
    assert ytdl.discard_search_prompts(42) == 0
    assert ytdl.discard_search_prompts() == 0


# ─── batch.py 纯文本路径 ───────────────────────────────────────────────────────

def test_route_code_search_routes_bare_code(ytdl, monkeypatch):
    seen = {}

    async def fake_start(message, raw_code):
        seen["message"] = message
        seen["code"] = raw_code

    monkeypatch.setattr(ytdl, "start_missav_search", fake_start)
    msg = _FakeMessage("ssis405")
    asyncio.run(ytdl.route_code_search(msg))
    assert seen["code"] == "SSIS-405"
    assert seen["message"] is msg


def test_route_code_search_ignores_urls_and_plain_text(ytdl, monkeypatch):
    called = []

    async def fake_start(message, raw_code):
        called.append(raw_code)

    monkeypatch.setattr(ytdl, "start_missav_search", fake_start)
    asyncio.run(ytdl.route_code_search(_FakeMessage("https://missav.ai/sone-543")))
    asyncio.run(ytdl.route_code_search(_FakeMessage("随便聊聊天")))
    asyncio.run(ytdl.route_code_search(_FakeMessage("")))
    assert called == []




# ─── 双源搜索（D2 追加）：missav + getav /zh/search?q= ─────────────────────────

def test_search_both_interleaves_and_keeps_cross_source(ytdl, monkeypatch, _mute_other_sources):
    """三源轮插：同番号跨源保留（不同站 = 不同的流选择），卡片来源可见。"""
    monkeypatch.setattr(
        ytdl, "_missav_search",
        lambda code, hosts: ([
            {"title": "M 版本0", "href": "https://missav.ai/ssis-405", "thumb": "", "badges": ""},
            {"title": "M 中字", "href": "https://missav.ai/ssis-405-chinese-subtitle", "thumb": "", "badges": "中文字幕"},
        ], None))
    monkeypatch.setattr(
        ytdl, "_getav_search",
        lambda code, hosts: ([
            {"title": "G 版本0", "href": "https://getav.net/zh/videos/ssis-405",
             "thumb": "", "badges": "", "source": "getav"},
        ], None))
    monkeypatch.setattr(
        ytdl, "_avsea_search",
        lambda code: ([
            {"title": "A 无码", "href": "https://avsea.site/movies/ssis-405-uncensored",
             "thumb": "", "badges": "无码破解", "source": "avsea"},
        ], None))
    merged, err = ytdl._search_both("SSIS-405", ("missav.ai",), ("getav.net",))
    assert err is None
    assert [r["source"] for r in merged] == ["missav", "getav", "avsea", "missav"]



def test_search_both_both_fail_yields_error(ytdl, monkeypatch):
    monkeypatch.setattr(ytdl, "_missav_search",
                        lambda c, h: (None, "**__搜索页被 Cloudflare 拦截，请稍后再试__**"))
    monkeypatch.setattr(ytdl, "_getav_search", lambda c, h: (None, None))
    merged, err = ytdl._search_both("SSIS-405", ("missav.ai",), ("getav.net",))
    assert merged is None and "Cloudflare" in err


def test_getav_search_parses_video_anchors(ytdl, monkeypatch, _mute_other_sources):
    html = (
        '<div class="videos">'
        '<a href="/zh/videos/ssis-405"><img src="//getav.net/th/1.jpg" alt="标题一">标题一</a>'
        '<a href="/zh/videos/fc2-ppv-2761664"><img src="//getav.net/th/2.jpg" alt="FC2">FC2 作品</a>'
        "</div>")
    fake_page = __import__("types").SimpleNamespace(status_code=200, text=html)
    monkeypatch.setattr(
        ytdl, "_http_get", lambda url, headers=None: (fake_page, None))
    monkeypatch.setattr(ytdl, "_getav_search", _mute_other_sources["getav"])
    results, err = ytdl._getav_search("SSIS-405", ("getav.net",))
    assert err is None
    assert [r["href"] for r in results] == [
        "https://getav.net/zh/videos/ssis-405",
        "https://getav.net/zh/videos/fc2-ppv-2761664"]
    assert results[0]["source"] == "getav"


def test_search_pick_back_restores_results(ytdl, monkeypatch):
    """↩️ 返回：恢复结果卡片（markup 回结果按钮），prompt 保留可重选。"""
    _queue_state(monkeypatch)
    monkeypatch.setattr(
        ytdl, "_missav_search", lambda code, hosts: (_search_results(ytdl, n=3), None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    import re as _re
    pick = _FakeQuery(42, f"srch:{prompt['token']}:1",
                      _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick))
    assert prompt["picked"]["href"].endswith("ssis-405-x")
    back = _FakeQuery(42, f"srchact:{prompt['token']}:back",
                      _re.compile(r"^srchact:([0-9a-f]+):(dl|back)$"))
    asyncio.run(ytdl.search_action_callback(None, back))
    assert "picked" not in prompt
    assert prompt["card"].reply_markup is not None
    # 返回后可再次选择
    pick2 = _FakeQuery(42, f"srch:{prompt['token']}:0",
                       _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick2))
    assert prompt["picked"]["href"].endswith("ssis-405")


def test_search_pick_action_card_has_preview_url(ytdl, monkeypatch):
    """操作卡片带 🌐 预览网页 的 URL 按钮（浏览器直开）。"""
    _queue_state(monkeypatch)
    monkeypatch.setattr(
        ytdl, "_missav_search", lambda code, hosts: (_search_results(ytdl, n=1), None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    import re as _re
    pick = _FakeQuery(42, f"srch:{prompt['token']}:0",
                      _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick))
    markup = prompt["card"].reply_markup
    url_buttons = [b for row in markup.buttons for b in row if b.url]
    assert any("https://missav.ai/ssis-405" == b.url for b in url_buttons)


def test_avsea_search_parses_results(ytdl, monkeypatch, _mute_other_sources):
    """avsea（missav 同引擎克隆）搜索解析：host 限定 avsea.site。"""
    html = (
        '<a href="/movies/ssis-405"><img src="//avsea.site/th/1.jpg" alt="标题">SSIS-405 标题</a>'
        '<a href="/tags/HD">HD</a>')
    fake_page = __import__("types").SimpleNamespace(status_code=200, text=html)
    monkeypatch.setattr(
        ytdl, "_http_get", lambda url, headers=None: (fake_page, None))
    monkeypatch.setattr(ytdl, "_avsea_search", _mute_other_sources["avsea"])
    results, err = ytdl._avsea_search("SSIS-405")
    assert err is None
    assert len(results) == 1
    assert results[0]["href"] == "https://avsea.site/movies/ssis-405"
    assert results[0]["source"] == "avsea"    # _avsea_search 统一打来源标


def test_search_both_includes_avsea(ytdl, monkeypatch):
    monkeypatch.setattr(ytdl, "_missav_search", lambda c, h: ([], None))
    monkeypatch.setattr(ytdl, "_getav_search", lambda c, h: ([], None))
    monkeypatch.setattr(ytdl, "_avsea_search",
                        lambda c: ([{"title": "A", "href": "https://avsea.site/ssis-405",
                                     "thumb": "", "badges": "无码破解·中文字幕",
                                     "source": "missav"}], None))
    merged, err = ytdl._search_both("SSIS-405", ("missav.ai",), ("getav.net",))
    assert err is None and len(merged) == 1


def test_missav_search_mirror_rotation_and_block(ytdl, monkeypatch):
    """直测 _missav_search：镜像轮换取结果、全拦时给中文错误。"""
    seen = []
    ok_html = ('<a href="/ssis-405"><img src="//c/1.jpg" alt="">标题</a>')

    def fake_get(url, headers=None):
        seen.append(url)
        if "missav.ai" in url:
            return __import__("types").SimpleNamespace(
                status_code=403, text="Just a moment..."), None
        return __import__("types").SimpleNamespace(status_code=200, text=ok_html), None

    monkeypatch.setattr(ytdl, "_http_get", fake_get)
    results, err = ytdl._missav_search("SSIS-405", ("missav.ai", "missav.ws"))
    assert err is None and results and results[0]["href"].endswith("ssis-405")
    assert any("missav.ai" in u for u in seen) and any("missav.ws" in u for u in seen)


def test_missav_search_all_blocked_returns_error(ytdl, monkeypatch):
    monkeypatch.setattr(
        ytdl, "_http_get",
        lambda url, headers=None: (__import__("types").SimpleNamespace(
            status_code=403, text="Just a moment..."), None))
    results, err = ytdl._missav_search("SSIS-405", ("missav.ai",))
    assert results is None and "Cloudflare" in err


def test_search_pick_avsea_dl_routes_to_mav_card(ytdl, monkeypatch):
    """avsea 结果点下载：探测 原版/-uncensored 双版本 → 版本卡片（推荐序）。"""
    _queue_state(monkeypatch)
    monkeypatch.setattr(ytdl, "_missav_search", lambda code, hosts: ([], None))
    monkeypatch.setattr(ytdl, "_getav_search", lambda code, hosts: ([], None))
    monkeypatch.setattr(
        ytdl, "_avsea_search",
        lambda code: ([{"title": "A 无码",
                        "href": "https://avsea.site/movies/royd-159-uncensored",
                        "thumb": "", "badges": "无码破解",
                        "source": "avsea"}], None))

    def fake_discover(url):
        # 同步桩：search_action_callback 经 asyncio.to_thread 调用
        return [("raw", url.rsplit("-uncensored", 1)[0], "原版"),
                ("uc", url, "无码破解")]

    monkeypatch.setattr(ytdl, "discover_avsea_variants", fake_discover)
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "ROYD-159"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    pick = _FakeQuery(42, f"srch:{prompt['token']}:0",
                      _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick))
    act = _FakeQuery(42, f"srchact:{prompt['token']}:dl",
                     _re.compile(r"^srchact:([0-9a-f]+):(dl|back)$"))
    asyncio.run(ytdl.search_action_callback(None, act))
    assert 42 in ytdl._MISSAV_PROMPTS
    # 卡片按推荐序重排：uc(无码破解) 在 raw 前
    assert [v[0] for v in ytdl._MISSAV_PROMPTS[42]["variants"]] == ["uc", "raw"]


# ─── 搜索流外挂字幕开关（用户裁决：操作卡片可切换 -sub 语义）──────────────────

def test_search_action_card_has_subtitle_toggle_off_by_default(ytdl, monkeypatch):
    _queue_state(monkeypatch)
    monkeypatch.setattr(ytdl, "_missav_search",
                        lambda code, hosts: (_search_results(ytdl, n=1), None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "ROYD-159"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    pick = _FakeQuery(42, f"srch:{prompt['token']}:0",
                      _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick))
    markup = prompt["card"].reply_markup
    labels = [b.text for row in markup.buttons for b in row]
    assert "🔥 外挂字幕：关" in labels
    assert not prompt["want_subtitle"]


def test_search_subtitle_toggle_flips_state(ytdl, monkeypatch):
    _queue_state(monkeypatch)
    monkeypatch.setattr(ytdl, "_missav_search",
                        lambda code, hosts: (_search_results(ytdl, n=1), None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "ROYD-159"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    pick = _FakeQuery(42, f"srch:{prompt['token']}:0",
                      _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick))
    toggle = _FakeQuery(42, f"srchact:{prompt['token']}:sub",
                        _re.compile(r"^srchact:([0-9a-f]+):(dl|back|sub)$"))
    asyncio.run(ytdl.search_action_callback(None, toggle))
    assert prompt["want_subtitle"] is True
    assert "外挂字幕：开" in prompt["card"].text
    labels = [b.text for row in prompt["card"].reply_markup.buttons
              for b in row]
    assert "🔥 外挂字幕：开" in labels
    # 返回搜索结果再选中：开关状态保留
    back = _FakeQuery(42, f"srchact:{prompt['token']}:back",
                      _re.compile(r"^srchact:([0-9a-f]+):(dl|back|sub)$"))
    asyncio.run(ytdl.search_action_callback(None, back))
    pick2 = _FakeQuery(42, f"srch:{prompt['token']}:0",
                       _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick2))
    assert prompt["want_subtitle"] is True


def test_search_dl_carries_subtitle_flag_to_enqueue(ytdl, monkeypatch):
    async def single(url, hosts):
        return [("raw", url, "原版")]
    monkeypatch.setattr(ytdl, "discover_missav_variants", single)
    _queue_state(monkeypatch)
    monkeypatch.setattr(ytdl, "_missav_search",
                        lambda code, hosts: (_search_results(ytdl, n=1), None))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "ROYD-159"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    pick = _FakeQuery(42, f"srch:{prompt['token']}:0",
                      _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick))
    toggle = _FakeQuery(42, f"srchact:{prompt['token']}:sub",
                        _re.compile(r"^srchact:([0-9a-f]+):(dl|back|sub)$"))
    asyncio.run(ytdl.search_action_callback(None, toggle))
    state = _queue_state(monkeypatch)
    act = _FakeQuery(42, f"srchact:{prompt['token']}:dl",
                     _re.compile(r"^srchact:([0-9a-f]+):(dl|back|sub)$"))
    asyncio.run(ytdl.search_action_callback(None, act))
    assert state_tasks_want_subtitle(state) == [True]


def state_tasks_want_subtitle(state):
    return [t.get("want_subtitle") for t in state["created"]]


# ─── 外挂字幕检测询问（用户裁决：检测到即询问是否烧录）────────────────────────

_BURN_RE = _re.compile(r"^srchburn:([0-9a-f]+):(yes|no|back)$")


def _gav_result():
    return {"title": "G-1", "href": "https://getav.net/zh/videos/abc-1",
            "thumb": "", "badges": "中文字幕", "source": "getav"}


def _search_getav_dl_setup(ytdl, monkeypatch, gav_data):
    # 注意：_queue_state 由各测试先行建立（setup 不得重置收集器）
    monkeypatch.setattr(ytdl, "_missav_search", lambda code, hosts: ([], None))
    monkeypatch.setattr(ytdl, "_getav_search",
                        lambda code, hosts: ([_gav_result()], None))
    monkeypatch.setattr(ytdl, "fetch_getav_movie",
                        lambda url, hosts: (gav_data, "getav.net"))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "ABC-159"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    pick = _FakeQuery(42, f"srch:{prompt['token']}:0",
                      _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick))
    act = _FakeQuery(42, f"srchact:{prompt['token']}:dl",
                     _re.compile(r"^srchact:([0-9a-f]+):(dl|back|sub)$"))
    asyncio.run(ytdl.search_action_callback(None, act))
    return prompt


def test_search_getav_dl_asks_burn_when_zh_sub_detected(ytdl, monkeypatch):
    state = _queue_state(monkeypatch)
    gav_data = {"videoSources": [{"type": "raw_1080p", "url": "https://cdn/raw"}],
                "subtitles": [{"language": "zh", "format": "vtt", "filePath": "https://cdn/sub.vtt"}]}
    prompt = _search_getav_dl_setup(ytdl, monkeypatch, gav_data)
    assert "检测到外挂字幕" in prompt["card"].text
    assert "getav 官方中文字幕" in prompt["card"].text
    labels = [b.text for row in prompt["card"].reply_markup.buttons for b in row]
    assert "🔥 烧录字幕并下载" in labels
    assert "⬇️ 不烧录，直接下载" in labels
    assert state["created"] == []            # 询问期不入队
    assert 42 in ytdl._SEARCH_PROMPTS        # 现场保留
    # yes → 烧录入队
    burn = _FakeQuery(42, f"srchburn:{prompt['token']}:yes", _BURN_RE)
    asyncio.run(ytdl.search_burn_callback(None, burn))
    assert [t["want_subtitle"] for t in state["created"]] == [True]
    assert 42 not in ytdl._SEARCH_PROMPTS


def test_search_getav_dl_no_burn_enqueues_plain(ytdl, monkeypatch):
    state = _queue_state(monkeypatch)
    gav_data = {"videoSources": [{"type": "raw_1080p", "url": "https://cdn/raw"}],
                "subtitles": [{"language": "zh", "format": "vtt", "filePath": "https://cdn/sub.vtt"}]}
    prompt = _search_getav_dl_setup(ytdl, monkeypatch, gav_data)
    burn = _FakeQuery(42, f"srchburn:{prompt['token']}:no", _BURN_RE)
    asyncio.run(ytdl.search_burn_callback(None, burn))
    assert [t["want_subtitle"] for t in state["created"]] == [False]


def test_search_getav_toggle_on_skips_ask(ytdl, monkeypatch):
    """开关已表态（开）→ 不询问，直接烧录入队。"""
    state = _queue_state(monkeypatch)
    gav_data = {"videoSources": [{"type": "raw_1080p", "url": "https://cdn/raw"}],
                "subtitles": [{"language": "zh", "format": "vtt", "filePath": "https://cdn/sub.vtt"}]}
    monkeypatch.setattr(ytdl, "_missav_search", lambda code, hosts: ([], None))
    monkeypatch.setattr(ytdl, "_getav_search",
                        lambda code, hosts: ([_gav_result()], None))
    monkeypatch.setattr(ytdl, "fetch_getav_movie",
                        lambda url, hosts: (gav_data, "getav.net"))
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "ABC-159"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    pick = _FakeQuery(42, f"srch:{prompt['token']}:0",
                      _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick))
    toggle = _FakeQuery(42, f"srchact:{prompt['token']}:sub",
                        _re.compile(r"^srchact:([0-9a-f]+):(dl|back|sub)$"))
    asyncio.run(ytdl.search_action_callback(None, toggle))
    act = _FakeQuery(42, f"srchact:{prompt['token']}:dl",
                     _re.compile(r"^srchact:([0-9a-f]+):(dl|back|sub)$"))
    asyncio.run(ytdl.search_action_callback(None, act))
    assert "检测到外挂字幕" not in prompt["card"].text
    assert [t["want_subtitle"] for t in state["created"]] == [True]


def test_search_getav_multi_version_burn_yes_passes_flag(ytdl, monkeypatch):
    """询问 yes 后多播放源 → 版本卡片携带 want_subtitle=True。"""
    state = _queue_state(monkeypatch)
    gav_data = {"videoSources": [{"type": "raw_1080p", "url": "https://cdn/raw"},
                                 {"type": "cn_1080p", "url": "https://cdn/cn"}],
                "subtitles": [{"language": "zh", "format": "vtt", "filePath": "https://cdn/sub.vtt"}]}
    prompt = _search_getav_dl_setup(ytdl, monkeypatch, gav_data)
    burn = _FakeQuery(42, f"srchburn:{prompt['token']}:yes", _BURN_RE)
    asyncio.run(ytdl.search_burn_callback(None, burn))
    assert 42 in ytdl._GETAV_PROMPTS
    assert ytdl._GETAV_PROMPTS[42]["want_subtitle"] is True
    assert state["created"] == []


def test_search_missav_probe_hit_asks_burn(ytdl, monkeypatch):
    """missav 探测到 HLS 字幕轨 → 询问；probe 失败/无轨 → 直接路由。"""
    _queue_state(monkeypatch)
    monkeypatch.setattr(ytdl, "_missav_search",
                        lambda code, hosts: (_search_results(ytdl, n=1), None))

    async def fake_probe(url, hosts=None):
        return True

    monkeypatch.setattr(ytdl, "probe_missav_subtitle", fake_probe)

    async def fake_discover(url, hosts=None):
        return [("raw", url, "原版")]

    monkeypatch.setattr(ytdl, "discover_missav_variants", fake_discover)
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    pick = _FakeQuery(42, f"srch:{prompt['token']}:0",
                      _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick))
    act = _FakeQuery(42, f"srchact:{prompt['token']}:dl",
                     _re.compile(r"^srchact:([0-9a-f]+):(dl|back|sub)$"))
    asyncio.run(ytdl.search_action_callback(None, act))
    assert "检测到外挂字幕" in prompt["card"].text
    assert "HLS 外挂字幕轨" in prompt["card"].text
    # back → 回结果卡片，现场清理
    burn = _FakeQuery(42, f"srchburn:{prompt['token']}:back", _BURN_RE)
    asyncio.run(ytdl.search_burn_callback(None, burn))
    assert "_awaiting_burn" not in prompt
    assert "picked" not in prompt


def test_search_missav_probe_miss_routes_directly(ytdl, monkeypatch):
    """无字幕轨：不询问直接入队（回归）。"""
    state = _queue_state(monkeypatch)
    monkeypatch.setattr(ytdl, "_missav_search",
                        lambda code, hosts: (_search_results(ytdl, n=1), None))

    async def fake_probe(url, hosts=None):
        return False

    monkeypatch.setattr(ytdl, "probe_missav_subtitle", fake_probe)

    async def fake_discover(url, hosts=None):
        return [("raw", url, "原版")]

    monkeypatch.setattr(ytdl, "discover_missav_variants", fake_discover)
    msg = _Card()
    asyncio.run(ytdl.start_missav_search(msg, "SSIS-405"))
    prompt = ytdl._SEARCH_PROMPTS[42]
    pick = _FakeQuery(42, f"srch:{prompt['token']}:0",
                      _re.compile(r"^srch:([0-9a-f]+):(\d+)$"))
    asyncio.run(ytdl.search_pick_callback(None, pick))
    act = _FakeQuery(42, f"srchact:{prompt['token']}:dl",
                     _re.compile(r"^srchact:([0-9a-f]+):(dl|back|sub)$"))
    asyncio.run(ytdl.search_action_callback(None, act))
    assert [t["want_subtitle"] for t in state["created"]] == [False]


def test_search_isolates_failure_and_prefers_exact(ytdl, monkeypatch):
    def failed(*args):
        raise TimeoutError

    monkeypatch.setattr(ytdl, "_missav_search", failed)
    monkeypatch.setattr(ytdl, "_getav_search", lambda *args: ([
        {"href": "https://getav.net/zh/videos/abc-1234"},
        {"href": "https://getav.net/zh/videos/abc-123"},
    ], None))
    rows, error = ytdl._search_both("ABC-123", (), ())
    assert not error
    assert rows == [{"href": "https://getav.net/zh/videos/abc-123"}]
