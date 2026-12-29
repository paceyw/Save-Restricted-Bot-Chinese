"""X/Twitter download pipeline tests.

The routing tests prove URLs reach ``process_twitter``; this file exercises
the dedicated yt-dlp wrapper itself with a fake extractor, so the contract
stays deterministic and needs no network:

  - 1080p format selection and cookie-file propagation,
  - single-video posts go through the shared finalize/upload tail,
  - multi-video tweets are uploaded one by one and all temp files are cleaned,
  - image-only tweets stop with a clear message instead of uploading nothing.
"""

import asyncio
import os
import sys
import types
from pathlib import Path

import pytest

from tests.test_missav_route import ytdl  # noqa: F401


class _Notice:
    def __init__(self, text):
        self.text = text
        self.edits = []
        self.deleted = False

    async def edit_text(self, text, *args, **kwargs):
        self.edits.append(text)

    async def delete(self):
        self.deleted = True


class _Message:
    def __init__(self):
        self.chat = types.SimpleNamespace(id=42)
        self.from_user = types.SimpleNamespace(id=42)
        self.replies = []

    async def reply_text(self, text, *args, **kwargs):
        notice = _Notice(text)
        self.replies.append((text, notice))
        return notice


def _fake_extractor(monkeypatch, info, captured):
    class FakeYoutubeDL:
        def __init__(self, opts):
            captured["opts"] = opts

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=True):
            entries = info.get("entries") if isinstance(info, dict) else None
            for entry in entries if entries is not None else [info]:
                entry_id = str(entry.get("id") or "")
                target = (
                    captured["opts"]["outtmpl"]
                    .replace("%(id)s", entry_id)
                    .replace("%(ext)s", "mp4")
                )
                Path(target).parent.mkdir(parents=True, exist_ok=True)
                Path(target).write_bytes(b"video")
            return info

    yt_dlp = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
    monkeypatch.setattr("plugins.ytdl._require_yt_dlp", lambda: yt_dlp)


@pytest.fixture
def twitter_env(ytdl, monkeypatch, tmp_path):  # noqa: F811
    shared_client = sys.modules["shared_client"]
    monkeypatch.setattr(shared_client, "_WORKDIR", str(tmp_path))
    monkeypatch.setattr(ytdl, "X_COOKIES", "")
    monkeypatch.setattr(ytdl, "X_MAX_HEIGHT", 1080)
    uploads = []

    async def fake_finalize(message, path, title, thumbnail, progress,
                            extra_meta=None, task_id=None):
        uploads.append({
            "path": path,
            "title": title,
            "thumbnail": thumbnail,
            "progress": progress,
            "meta": extra_meta,
            "task_id": task_id,
        })

    monkeypatch.setattr(ytdl, "_finalize_and_upload", fake_finalize)
    return types.SimpleNamespace(ytdl=ytdl, uploads=uploads, tmp=tmp_path)


def test_single_video_uses_1080p_and_shared_upload(twitter_env, monkeypatch):
    env = twitter_env
    captured = {}
    info = {
        "id": "video-1",
        "title": "NASA launch",
        "ext": "mp4",
        "uploader": "NASA",
        "duration": 66.6,
        "width": 1920,
        "height": 1080,
        "thumbnail": "https://pbs.twimg.com/thumb.jpg",
        "formats": [{"vcodec": "avc1", "height": 1080}],
    }
    _fake_extractor(monkeypatch, info, captured)
    env.ytdl.X_COOKIES = "# Netscape HTTP Cookie File\n.auth_token\tx\n.ct0\ty\n"

    message = _Message()
    asyncio.run(env.ytdl.process_twitter(
        message, "https://x.com/NASA/status/2039473910987534599", task_id="x1"))

    assert captured["opts"]["format"] == "best[height<=1080]/best"
    assert captured["opts"]["merge_output_format"] == "mp4"
    assert captured["opts"]["cookiefile"]
    assert not os.path.exists(captured["opts"]["cookiefile"])
    assert len(env.uploads) == 1
    assert env.uploads[0]["title"] == "NASA launch"
    assert env.uploads[0]["thumbnail"] == "https://pbs.twimg.com/thumb.jpg"
    assert env.uploads[0]["meta"]["uploader"] == "NASA"
    assert not list((env.tmp / "downloads").glob("task_x1/x_*"))


def test_multi_video_uploads_each_entry_and_cleans(twitter_env, monkeypatch):
    env = twitter_env
    captured = {}
    parent = {
        "id": "tweet-1",
        "_type": "playlist",
        "title": "Four clips",
        "uploader": "Tester",
        "entries": [
            {"id": "v1", "title": "Four clips #1", "ext": "mp4",
             "duration": 4, "width": 1280, "height": 720,
             "thumbnails": [{"url": "https://pbs.twimg.com/1.jpg",
                             "width": 1280, "height": 720}]},
            {"id": "v2", "title": "Four clips #2", "ext": "mp4",
             "duration": 3, "width": 1280, "height": 720,
             "thumbnails": [{"url": "https://pbs.twimg.com/2.jpg",
                             "width": 1280, "height": 720}]},
        ],
    }
    _fake_extractor(monkeypatch, parent, captured)

    message = _Message()
    asyncio.run(env.ytdl.process_twitter(
        message, "https://x.com/UltimaShadowX/status/1577719286659006464"))

    assert len(env.uploads) == 2
    assert env.uploads[0]["title"] == "Four clips #1"
    assert env.uploads[0]["thumbnail"] == "https://pbs.twimg.com/1.jpg"
    assert env.uploads[0]["meta"]["uploader"] == "Tester"
    assert env.uploads[0]["progress"] is not None
    assert env.uploads[1]["progress"] is None
    assert not list((env.tmp / "downloads").glob("task_*/x_*"))


def test_image_only_tweet_reports_no_video(twitter_env, monkeypatch):
    env = twitter_env
    captured = {}
    info = {
        "id": "image-1",
        "title": "only a picture",
        "ext": "jpg",
        "entries": [{"id": "image-1", "ext": "jpg", "url": "https://pbs.twimg.com/a.jpg"}],
    }
    _fake_extractor(monkeypatch, info, captured)

    message = _Message()
    asyncio.run(env.ytdl.process_twitter(
        message, "https://x.com/example/status/123"))

    assert not env.uploads
    assert any("没有可下载的视频" in text for text, _notice in message.replies)


def test_auth_failure_without_cookie_adds_hint(twitter_env, monkeypatch):
    env = twitter_env

    def fail_extract(_url, _opts):
        raise RuntimeError("NSFW tweet requires authentication")

    monkeypatch.setattr(env.ytdl, "_download_x_info", fail_extract)
    message = _Message()
    asyncio.run(env.ytdl.process_twitter(
        message, "https://x.com/example/status/123"))

    assert not env.uploads
    joined = "\n".join(text for text, _notice in message.replies)
    assert "X_COOKIES" in joined
