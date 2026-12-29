import asyncio
import importlib.util
import sys
import types
from pathlib import Path


SRC = Path(__file__).resolve().parents[1]


class _Filter:
    def __and__(self, other):
        return self

    def __invert__(self):
        return self


class _Filters:
    private = _Filter()
    regex_patterns = []          # captured so tests can assert scoping

    @staticmethod
    def command(*args, **kwargs):
        return _Filter()

    @staticmethod
    def regex(pattern):
        _Filters.regex_patterns.append(pattern)
        return _Filter()

    @staticmethod
    def create(callback):
        return _Filter()

class _FakeApp:
    def on_message(self, *args, **kwargs):
        def decorator(function):
            return function

        return decorator
    def on_callback_query(self, *args, **kwargs):
        return self.on_message(*args, **kwargs)


def _load_settings_module(monkeypatch):
    pyrogram = types.ModuleType("pyrogram")
    pyrogram.filters = _Filters()
    monkeypatch.setitem(sys.modules, "pyrogram", pyrogram)

    pyrogram_types = types.ModuleType("pyrogram.types")
    pyrogram_types.InlineKeyboardButton = object
    pyrogram_types.InlineKeyboardMarkup = object
    monkeypatch.setitem(sys.modules, "pyrogram.types", pyrogram_types)

    shared_client = types.ModuleType("shared_client")
    shared_client.app = _FakeApp()
    shared_client._WORKDIR = "/tmp"
    monkeypatch.setitem(sys.modules, "shared_client", shared_client)

    utils = types.ModuleType("utils")
    utils.__path__ = []
    monkeypatch.setitem(sys.modules, "utils", utils)
    func = types.ModuleType("utils.func")
    func.get_user_data_key = None
    func.save_user_data = None
    func.bump_cred_epoch = lambda _uid: None
    func.parse_delivery_chat = lambda value: (
        int(value.strip().split('/', 1)[0]),
        int(value.strip().split('/', 1)[1])
        if '/' in value and value.strip().split('/', 1)[1] else None,
    )
    monkeypatch.setitem(sys.modules, "utils.func", func)

    plugins = types.ModuleType("plugins")
    plugins.__path__ = [str(SRC / "plugins")]
    monkeypatch.setitem(sys.modules, "plugins", plugins)
    sys.modules.pop("plugins.settings", None)
    import importlib
    module = importlib.import_module("plugins.settings")
    return module


def test_active_conversation_filter_only_claims_active_user(monkeypatch):
    module = _load_settings_module(monkeypatch)

    inactive_message = types.SimpleNamespace(
        from_user=types.SimpleNamespace(id=42)
    )
    assert module.active_conversation_filter(None, None, inactive_message) is False

    module.active_conversations[42] = {"type": "setchat"}
    assert module.active_conversation_filter(None, None, inactive_message) is True

    other_user_message = types.SimpleNamespace(
        from_user=types.SimpleNamespace(id=43)
    )
    assert module.active_conversation_filter(None, None, other_user_message) is False
    assert module.active_conversation_filter(
        None, None, types.SimpleNamespace(from_user=None)
    ) is False

def test_rename_file_uses_snapshot_settings(monkeypatch, tmp_path):
    module = _load_settings_module(monkeypatch)
    source = tmp_path / "oldfoo.mp4"
    source.write_bytes(b"data")
    renamed = []
    monkeypatch.setattr(module.os, "rename", lambda old, new: renamed.append((old, new)))

    settings = {
        "delete_words": ["old"],
        "rename_tag": "TAG",
        "replacement_words": {"foo": "bar"},
    }
    result = asyncio.run(module.rename_file(str(source), 42, None, settings))

    assert Path(result) == tmp_path / "bar TAG.mp4"
    assert renamed == [(str(source), result)]


def test_setchat_accepts_topic_and_normalizes_input(monkeypatch):
    module = _load_settings_module(monkeypatch)
    saved = {}

    async def save_user_data(user_id, key, value):
        saved[(user_id, key)] = value

    class Message:
        text = " -1001234567890 / 77 "

        async def reply_text(self, text):
            self.reply = text

    monkeypatch.setattr(module, "save_user_data", save_user_data)
    message = Message()
    asyncio.run(module.handle_setchat(message, 42))

    assert saved[(42, "chat_id")] == "-1001234567890/77"
    assert "设置成功" in message.reply

def test_settings_callback_filter_scoped_to_own_buttons(monkeypatch):
    """The settings callback handler must NOT swallow foreign callbacks.

    Regression (live 2026-08-16): settings registered ``on_callback_query()``
    with no filter — pyrogram dispatches to the first matching handler per
    group, so the catch-all silently ate the getav version card's ``gav:``
    callbacks (button spin stopped, nothing happened). The filter must be
    anchored to the settings button set and reject other plugins' data.
    """
    import re as _re
    _Filters.regex_patterns.clear()
    _load_settings_module(monkeypatch)
    patterns = [p for p in _Filters.regex_patterns if "setchat" in p]
    assert patterns, "settings callback handler must register a scoped regex"
    pat = _re.compile(patterns[0])
    own = ("setchat", "setrename", "setcaption", "setreplacement",
           "addsession", "delete", "setthumb", "logout", "reset", "remthumb")
    assert all(pat.fullmatch(d) for d in own)
    for foreign in ("gav:1:0", "gav:2f:12", "help_next_1", "help_prev_2"):
        assert pat.fullmatch(foreign) is None, foreign
