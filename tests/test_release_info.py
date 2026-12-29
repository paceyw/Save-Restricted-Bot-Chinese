from utils.versions import release_info, release_labels, subtitle_overrun
from utils.missav import extract_getav_details, list_getav_sources, build_caption


def test_selected_source_only():
    sources = [{"type": "uc_1080p", "label": "LTX-2.3 中文硬字幕", "url": "https://a.example/1"},
               {"type": "raw_720p", "label": "JASNA v1.2", "url": "https://a.example/2"}]
    data = {"title": "JASNA v1.2", "videoSources": sources}
    details = extract_getav_details(data, "https://getav.net/abc-123", "uc", sources[0])
    details["code"] = "ABC-123"
    assert details["release"] == dict(model="LTX", version="2.3", confidence="中", subtitle="中文硬字幕")
    assert "LTX v2.3" in build_caption(details)
    labels = {url: label for url, _, label in list_getav_sources(sources)}
    assert "JASNA" not in labels[sources[0]["url"]]
    assert "JASNA v1.2" in labels[sources[1]["url"]]


def test_do_not_guess():
    assert not release_labels(release_info("高清 最新模型 无码破解"))
    assert not release_info("LTXJAV 非JASNA")["model"]
    assert not release_info("LTX JASNA")["model"]
    assert release_info("ABC-123_LTX-v2.3.mp4", filename=True)["confidence"] == "低"
    assert release_info("无中字")["subtitle"] == "无字幕"
    assert release_info("外挂中文字幕")["subtitle"] == "中文外挂可用"


def test_timeline(tmp_path):
    path = tmp_path / "track.vtt"
    path.write_text("WEBVTT\n\n00:10.000 --> 01:20.000\nx\n", encoding="utf8")
    assert subtitle_overrun(path, 45)
    assert not subtitle_overrun(path, 85)
    path.write_text("00:00:01,000 --> 01:21:00,000\n", encoding="utf8")
    assert subtitle_overrun(path, 180)
