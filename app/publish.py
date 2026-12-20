"""发布前检查：本地风险词打码与话题推荐。

平台规则会更新且没有完整公开词库，因此这里采用“本地可维护词库 + 检测报告”的方式；
它能降低风险，但不能替代平台最终审核。
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import APP_DIR

SENSITIVE_FILE = APP_DIR / "data" / "sensitive_words.json"
_NON_TOPIC_CHARS = re.compile(r"[^一-鿿A-Za-z0-9]+")


@dataclass
class SensitiveHit:
    word: str
    reason: str
    cue_index: int
    start: float
    masked_text: str


def default_rules() -> dict:
    return {"version": 1, "ignore_case": True, "words": [], "regexes": []}


def load_rules(path: Path = SENSITIVE_FILE) -> dict:
    if not path.exists():
        return default_rules()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data.setdefault("words", [])
        data.setdefault("regexes", [])
        return data
    except Exception:
        return default_rules()


def _find_intervals(text: str, rules: dict) -> list[tuple[int, int, str, str]]:
    flags = re.IGNORECASE if rules.get("ignore_case", True) else 0
    raw: list[tuple[int, int, str, str]] = []

    for item in rules.get("words", []):
        if isinstance(item, str):
            word, reason = item, "本地词库命中"
        else:
            word = str(item.get("word", ""))
            reason = str(item.get("reason") or "本地词库命中")
        if not word:
            continue
        for match in re.finditer(re.escape(word), text, flags=flags):
            raw.append((match.start(), match.end(), word, reason))

    for item in rules.get("regexes", []):
        if isinstance(item, str):
            pattern, reason = item, "正则规则命中"
        else:
            pattern = str(item.get("pattern", ""))
            reason = str(item.get("reason") or "正则规则命中")
        if not pattern:
            continue
        try:
            for match in re.finditer(pattern, text, flags=flags):
                raw.append((match.start(), match.end(), text[match.start():match.end()], reason))
        except re.error:
            continue
    return raw


def mask_text(text: str, rules: dict) -> tuple[str, list[dict]]:
    intervals = _find_intervals(text, rules)
    if not intervals:
        return text, []

    intervals.sort(key=lambda x: (x[0], -x[1]))
    merged: list[list] = []
    for start, end, word, reason in intervals:
        if not merged or start > merged[-1][1]:
            merged.append([start, end, [word], [reason]])
        else:
            current = merged[-1]
            current[1] = max(current[1], end)
            current[2].append(word)
            current[3].append(reason)

    chars = list(text)
    hits: list[dict] = []
    for start, end, words, reasons in merged:
        for pos in range(start, end):
            chars[pos] = "*"
        hits.append({
            "word": text[start:end],
            "reason": "；".join(dict.fromkeys(reasons)),
            "offset": start,
        })
    return "".join(chars), hits


def mask_cues(cues, rules: dict) -> list[SensitiveHit]:
    results: list[SensitiveHit] = []
    for idx, cue in enumerate(cues):
        masked_plain, hits = mask_text(cue.plain, rules)
        if not hits:
            continue
        line_lengths = [len(line) for line in cue.text.split("\n")]
        lines = []
        cursor = 0
        for length in line_lengths:
            lines.append(masked_plain[cursor:cursor + length])
            cursor += length
        cue.text = "\n".join(lines)
        for hit in hits:
            results.append(SensitiveHit(
                word=hit["word"], reason=hit["reason"], cue_index=idx + 1,
                start=round(cue.start + hit["offset"] * max(0.01, (cue.end - cue.start) /
                                                           max(1, len(cue.plain))), 2),
                masked_text=cue.text.replace("\n", ""),
            ))
    return results


def mask_cover_text(title: str, subtitle: str, rules: dict) -> tuple[str, str, list[dict]]:
    masked_title, title_hits = mask_text(title, rules)
    masked_subtitle, subtitle_hits = mask_text(subtitle, rules)
    return masked_title, masked_subtitle, title_hits + subtitle_hits


_TOPIC_MAP = (
    (("AI", "人工智能", "豆包", "工具", "效率", "提效"), ("AI提效", "AI工具", "效率提升")),
    (("一人公司", "副业", "赚钱", "搞钱", "客户", "变现"), ("一人公司", "副业", "搞钱")),
    (("内耗", "焦虑", "成长", "延迟满足", "认知"), ("自我成长", "认知提升", "内耗")),
    (("自媒体", "短视频", "口播", "字幕", "视频"), ("自媒体", "短视频")),
    (("复盘", "知识卡片", "学习", "积累"), ("复盘", "知识卡片", "个人成长")),
)


def _clean_topic(value: str) -> str:
    return _NON_TOPIC_CHARS.sub("", str(value).lstrip("#"))


def recommend_topics_local(text: str, topic: str, keywords: list[str], limit: int = 8) -> list[str]:
    combined = f"{text} {topic} {' '.join(keywords)}"
    out: list[str] = []

    for raw in keywords[:6]:
        item = _clean_topic(raw)
        if 2 <= len(item) <= 8:
            out.append(item)
    for raw in re.split(r"[，,、；;。\s]+", topic):
        item = _clean_topic(raw)
        if 2 <= len(item) <= 8:
            out.append(item)
    for signals, topics in _TOPIC_MAP:
        if any(signal.lower() in combined.lower() for signal in signals):
            out.extend(topics)

    if not out:
        out.extend(["AI提效", "自我成长", "自媒体", "个人成长"])

    deduped: list[str] = []
    for item in out:
        if item not in deduped:
            deduped.append(item)
    return deduped[:limit]


def recommend_topics(text: str, topic: str, keywords: list[str], use_llm: bool = True,
                     limit: int = 8) -> tuple[list[str], str]:
    if use_llm:
        try:
            from .llm import recommend_topics_llm
            topics, source = recommend_topics_llm(text, topic, keywords, limit)
            if topics:
                return topics, source
        except Exception:
            pass
    return recommend_topics_local(text, topic, keywords, limit), "local"


def topic_line(topics: list[str]) -> str:
    return " ".join(f"#{_clean_topic(topic)}" for topic in topics)


def hits_to_dict(hits: list[SensitiveHit]) -> list[dict]:
    return [asdict(hit) for hit in hits]
