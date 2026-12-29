"""Keep release flags tied to the current media, never to its catalog ID."""

import re

_ALIASES = {
    "有码": "有码",
    "有碼": "有码",
    "censored": "有码",
    "无码": "无码",
    "無碼": "无码",
    "uncensored": "无码",
    "无码修正": "无码修正",
    "無碼修正": "无码修正",
    "无码修复": "无码修复",
    "無碼修復": "无码修复",
    "无码破解": "无码破解",
    "無碼破解": "无码破解",
    "破解无码": "无码破解",
    "uncensored-leak": "无码破解",
    "无码流出": "无码流出",
    "無碼流出": "无码流出",
    "uncensored-leaked": "无码流出",
    "流出": "流出",
    "中字": "中文字幕",
    "中文硬字幕": "中文字幕",
    "繁中字幕": "中文字幕",
    "简中字幕": "中文字幕",
    "簡中字幕": "中文字幕",
    "中文软字幕": "中文软字幕",
    "中文字幕": "中文字幕",
}
_MARK = re.compile(
    r"(?<![a-z])(?:"
    + "|".join(sorted(_ALIASES, key=len, reverse=True))
    + r")(?![a-z])",
    re.IGNORECASE,
)


def split_tags(values, evidence=()):
    tags, flags = [], []
    for value in values:
        text = str(value).strip().lstrip("#")
        flag = _ALIASES.get(text.casefold())
        if flag:
            flags.append(flag)
        elif text and text.casefold() not in {t.casefold() for t in tags}:
            tags.append(text)
    for line in evidence:
        for token in re.split(r"[\s.\[\]【】()（）#，,|/：:]+", line):
            if re.search(
                r"\d-(?:uncensored|censored|chinese-subtitle|ch-sub)",
                token,
                re.IGNORECASE,
            ):
                flags.extend(site_flags("forward", token))
        line = re.sub(
            r"(?<=\d)-(?=无码|有码|無碼|有碼|uncensored|censored)",
            " ",
            line,
            flags=re.IGNORECASE,
        )
        for word in re.split(r"[\s\[\]【】()（）._#，,|/：:]+", line):
            if _MARK.fullmatch(word):
                flags.append(_ALIASES[word.casefold()])
    return tags, reconcile(flags)


def reconcile(flags):
    flags = list(dict.fromkeys(flags))
    if "流出" in flags and "无码" in flags and "无码流出" not in flags:
        flags.append("无码流出")
    specific = [f for f in flags if f.startswith("无码") and f != "无码"]
    if specific:
        flags = [f for f in flags if f not in ("无码", "流出")]
    if len(specific) > 1 or (
        "有码" in flags and any(f.startswith("无码") for f in flags)
    ):
        flags = [f for f in flags if "字幕" in f]
    return flags


_SUFFIXES = {
    "uncensored-leaked": "无码流出",
    "uncensored-leak": "无码破解",
    "uncensored": "无码",
    "censored": "有码",
    "leak": "流出",
    "leaked": "流出",
    "chinese-subtitle": "中文字幕",
    "ch-sub": "中文字幕",
    "c": "中文字幕",
}
_TITLE_FLAG = re.compile(
    r"无码(?:破解|修正|修复|流出)?|有码|中文字幕|[繁简]中字幕|中文硬字幕|中文软字幕|中字"
)


def site_flags(site, slug, title=""):
    """An unmarked page, locale or default stream does not establish censorship."""
    slug = (slug or "").casefold().split("?", 1)[0].rstrip("/").split("/")[-1]
    flags = []
    while slug:
        tail = next((key for key in _SUFFIXES if slug.endswith("-" + key)), None)
        if not tail or (tail == "c" and site != "missav"):
            break
        flags.insert(
            0,
            "无码破解" if site == "avsea" and tail == "uncensored" else _SUFFIXES[tail],
        )
        slug = slug[: -(len(tail) + 1)]
    cleaned = (title or "").translate(str.maketrans("無碼復簡軟費線", "无码复简软费线"))
    cleaned = re.sub(
        r"(?:无|不含|没有|非|不带|未配)\s*(?:中文字幕|中字|有码|无码)", "", cleaned
    )
    cleaned = re.sub(
        r"(?:无码|有码)(?:免费|在线|专区|分类|影片推荐)|(?:中文字幕|中字)(?:专区|分类|可选|下载)",
        "",
        cleaned,
    )
    cleaned = cleaned.replace("破解无码", "无码破解")
    cleaned = re.sub(
        r"\b(?:not|no)\s+(?:uncensored|censored|chinese-subtitle)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    for word in re.split(r"[\s\[\]【】()（）._#，,|/：:]+", cleaned.casefold()):
        if word.isascii() and word in _ALIASES:
            flags.append(_ALIASES[word])
    for match in _TITLE_FLAG.finditer(cleaned):
        before = cleaned[: match.start()]
        if before.rstrip().endswith(("外挂", "外掛", "可选", "可用", "可挂", "支持")):
            continue
        if match[0] == "中字" and not re.match(
            r"($|[\s\]】)）])", cleaned[match.end() :]
        ):
            continue
        flags.append(_ALIASES[match[0]])
    return sorted(reconcile(flags), key=lambda flag: "字幕" in flag)


def chinese_rank(lang, name=""):
    lang = str(lang or "").strip().casefold().replace("_", "-")
    if lang in {
        "zh",
        "zh-cn",
        "zhcn",
        "zh-hans",
        "zh-sg",
        "zh-hans-cn",
        "zh-hans-sg",
        "zho",
        "chi",
        "cmn",
    }:
        return 3
    if lang in {
        "zhtw",
        "zh-tw",
        "zh-hant",
        "zh-hk",
        "zh-mo",
        "zh-hant-tw",
        "zh-hant-hk",
    }:
        return 2
    if lang not in {"", "und"}:
        return 0
    return int(
        bool(
            re.search(
                r"中文|简体|簡體|繁体|繁體|\bchinese\b|\bzh\b",
                str(name or ""),
                re.IGNORECASE,
            )
        )
    )


_MODEL = re.compile(
    r"(?<![a-z0-9])(LTX(?:-?VIDEO)?|JASNA)(?![a-z])"
    r"(?:[ _-]*v?(\d{1,2}(?:\.\d{1,3}){0,3})(?![\da-z]|\.\d))?", re.I)


def release_info(text, flags=(), *, filename=False):
    """Only describe the selected release. Model claims are not verified."""
    text = (text or "").translate(str.maketrans("無碼體軟掛內", "无码体软挂内"))
    no_sub = bool(re.search(r"无字幕|无中字|无中文字幕", text))
    text = re.sub(r"(?:非|不含|无|没有|未使用|not\s+|no\s+)\s*(?:LTX|JASNA|中文硬字幕|中文软字幕|中文字幕|中字)", "", text, flags=re.I)
    models = {(m[1].upper(), m[2] or "") for m in _MODEL.finditer(text)}
    model, version = next(iter(models)) if len(models) == 1 else ("", "")
    sub = ""
    if re.search(r"中文硬字幕|内嵌中字|硬中字", text):
        sub = "中文硬字幕"
    elif "中文软字幕" in flags or re.search(r"中文软字幕|内封中字", text):
        sub = "中文软字幕"
    elif re.search(r"外挂中(?:文)?字|中文外挂", text):
        sub = "中文外挂可用"
    elif "中文字幕" in flags:
        sub = "中文字幕"
    elif no_sub:
        sub = "无字幕"
    if re.search(r"AI\s*(?:翻译|翻譯)?\s*(?:中文字幕|中字)", text, re.I):
        sub = "AI翻译中字" if not sub or sub == "中文字幕" else sub + "·AI翻译"
    return {"model": model, "version": version,
            "confidence": ("低" if filename else "中") if model else "未知",
            "subtitle": sub or "未知"}


def release_labels(info):
    labels = []
    if info.get("model"):
        version = " v" + info["version"] if info["version"] else ""
        labels.append(f'{info["model"]}{version}（标注可信度{info["confidence"]}）')
    if info.get("subtitle") not in (None, "未知", "中文字幕", "中文软字幕"):
        labels.append(info["subtitle"])
    return labels


def attach_release(details, text):
    info = release_info(text, details.get("badges", []))
    if info["model"] or info["subtitle"] != "未知":
        details["release"] = info
    return release_labels(info)


def subtitle_overrun(path, duration):
    """Reject clear cut-length mismatches, not silent intros or short captions."""
    if not duration:
        return False
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as stream:
            text = stream.read(4 * 1024 * 1024)
    except OSError:
        return False
    ends = re.findall(r"-->\s*(?:(\d+):)?(\d{2}):(\d{2})[.,]\d+", text)
    return any(int(h or 0)*3600 + int(m)*60 + int(s) > duration + max(10, duration*.02)
               for h, m, s in ends)
