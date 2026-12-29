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
