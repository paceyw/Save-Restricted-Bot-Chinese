"""Keep release flags tied to the current media, never to its catalog ID."""

import re

_ALIASES = {
    "有码": "有码",
    "有碼": "有码",
    "censored": "有码",
    "无码": "无码",
    "無碼": "无码",
    "uncensored": "无码",
    "无码破解": "无码破解",
    "無碼破解": "无码破解",
    "破解无码": "无码破解",
    "uncensored-leak": "无码破解",
    "无码流出": "无码流出",
    "無碼流出": "无码流出",
    "uncensored-leaked": "无码流出",
    "流出": "流出",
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
        line = re.sub(
            r"(?<=\d)-(?=无码|有码|無碼|有碼|uncensored|censored)",
            " ",
            line,
            flags=re.IGNORECASE,
        )
        for word in re.split(r"[\s\[\]【】()（）._#，,|/：:]+", line):
            if _MARK.fullmatch(word):
                flags.append(_ALIASES[word.casefold()])
    flags = list(dict.fromkeys(flags))
    if "无码破解" in flags or "无码流出" in flags:
        flags = [f for f in flags if f not in ("无码", "流出")]
    if "有码" in flags and any(f.startswith("无码") for f in flags):
        flags = [f for f in flags if f == "中文字幕"]
    return tags, flags
