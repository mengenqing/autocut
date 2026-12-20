"""把云端识别文本对齐到本地音频时间轴。

云端大模型的文本质量较好，但部分音频会在中后段出现时间戳漂移。
这里用一个轻量本地模型只负责提供真实音频时间，再用字符级对齐把云端文本
映射回去；文本仍以云端结果为准，本地模型识别错字不会直接进入成片。
"""
from __future__ import annotations

import math
import re
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable

from .asr import Word

_PUNCT_RE = re.compile(r"[\s，。！？、；：,.!?;:…—·“”\"'‘’（）()【】\[\]《》<>-]+")


def _clean(text: str) -> str:
    return _PUNCT_RE.sub("", text or "")


def _flatten(words: list[Word]) -> tuple[list[str], list[float], list[float], list[tuple[int, int, int]]]:
    """展开为字符时间轴，并记录每个源词对应的字符区间。"""
    chars: list[str] = []
    starts: list[float] = []
    ends: list[float] = []
    ranges: list[tuple[int, int, int]] = []

    for word_idx, word in enumerate(words):
        clean = _clean(word.text)
        start_pos = len(chars)
        n = len(clean)
        if n == 0:
            ranges.append((word_idx, start_pos, start_pos))
            continue
        duration = max(0.02, word.end - word.start)
        for j, ch in enumerate(clean):
            if n == 1:
                cs, ce = word.start, word.end
            else:
                cs = word.start + duration * j / n
                ce = word.start + duration * (j + 1) / n
            chars.append(ch)
            starts.append(max(0.0, cs))
            ends.append(max(starts[-1] + 0.01, ce))
        ranges.append((word_idx, start_pos, len(chars)))
    return chars, starts, ends, ranges


def _anchor_positions(n: int, anchors: dict[int, int]) -> tuple[list[int], list[int]]:
    previous = [-1] * n
    next_anchor = [-1] * n
    last = -1
    for i in range(n):
        if i in anchors:
            last = i
        previous[i] = last
    nxt = -1
    for i in range(n - 1, -1, -1):
        if i in anchors:
            nxt = i
        next_anchor[i] = nxt
    return previous, next_anchor


def _time_at(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    if q <= 0:
        return values[0]
    if q >= len(values) - 1:
        return values[-1]
    k = int(math.floor(q))
    fraction = q - k
    if k >= len(values) - 1:
        return values[-1]
    return values[k] * (1 - fraction) + values[k + 1] * fraction


def align_words(target_words: list[Word], guide_words: list[Word]) -> list[Word] | None:
    """把 target_words 的文本对齐到 guide_words 的时间戳。失败返回 None。"""
    target_chars, _, _, target_ranges = _flatten(target_words)
    guide_chars, guide_starts, guide_ends, _ = _flatten(guide_words)
    if not target_chars or not guide_chars:
        return None

    target_text = "".join(target_chars)
    guide_text = "".join(guide_chars)
    matcher = SequenceMatcher(None, target_text, guide_text, autojunk=False)
    anchors: dict[int, int] = {}
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                anchors[i1 + offset] = j1 + offset

    coverage = len(anchors) / len(target_chars)
    if coverage < 0.55 or len(anchors) < min(8, max(2, len(target_chars) // 3)):
        return None

    previous, next_anchor = _anchor_positions(len(target_chars), anchors)
    positions: list[float] = [0.0] * len(target_chars)
    for i in range(len(target_chars)):
        if i in anchors:
            q = float(anchors[i])
        else:
            p, n = previous[i], next_anchor[i]
            if p >= 0 and n >= 0 and n > p:
                gp, gn = anchors[p], anchors[n]
                q = gp + (gn - gp) * (i - p) / (n - p)
            elif p >= 0:
                q = anchors[p] + (i - p)
            elif n >= 0:
                q = anchors[n] - (n - i)
            else:
                return None
        positions[i] = max(0.0, min(float(len(guide_chars) - 1), q))

    aligned: list[Word] = []
    for word_idx, a, b in target_ranges:
        if b <= a:
            continue
        q_start = positions[a]
        q_end = positions[b - 1]
        start = _time_at(guide_starts, q_start)
        end = _time_at(guide_ends, q_end)
        if end <= start:
            end = start + 0.04
        if aligned and start < aligned[-1].end - 0.01:
            start = aligned[-1].end
            end = max(end, start + 0.04)
        aligned.append(Word(start=start, end=end, text=target_words[word_idx].text))
    return aligned if len(aligned) == len([r for r in target_ranges if r[2] > r[1]]) else None


def align_with_local_audio(
    wav: Path,
    duration: float,
    cancel,
    target_words: list[Word],
    guide_size: str = "base",
    on_log: Callable[[str], None] | None = None,
    progress: Callable[[float], None] | None = None,
) -> list[Word]:
    """运行本地轻量模型并校准云端时间戳；失败时返回原词。"""
    from .asr import transcribe

    started = time.time()
    guide = transcribe(wav, guide_size, duration, cancel, progress)
    aligned = align_words(target_words, guide.words)
    elapsed = time.time() - started
    if aligned is None:
        if on_log:
            on_log(f"本地时间校准匹配不足，保留云端时间戳（{guide_size}，{elapsed:.0f}s）")
        return target_words
    if on_log:
        on_log(f"已用本地 {guide_size} 校准云端时间轴，用时 {elapsed:.0f}s，文本仍采用云端结果")
    return aligned
