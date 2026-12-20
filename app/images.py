"""配图：决定每张图片在成片时间轴上出现的位置。

匹配策略（由准到模糊）：
1. 文件名与台词精确匹配（"知识卡片.png" → 说到"知识卡片"的那句）
2. 文件名模糊匹配：错别字 / 拼音命名（"zhishikapian.png" 也能对上"知识卡片"）
3. 图片文字识别：截图类素材直接识别图里的文字，再与台词匹配
都失败的图片按均匀分布铺开。
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from pathlib import Path

import jieba
from pypinyin import lazy_pinyin

from .subtitles import Cue

_STOP_TOKENS = {"图片", "素材", "截图", "屏幕", "image", "img", "png", "jpg", "jpeg", "微信", "副本",
                "下载", "文件", "新建", "未命名", "tmp", "temp", "screenshot", "screen", "shot", "捕获"}
_GENERIC = {"一个", "这个", "那个", "我们", "你们", "他们", "自己", "就是", "没有", "可以", "什么",
            "不是", "觉得", "问题", "东西", "时间", "今天", "所以", "但是", "因为", "如果", "已经",
            "然后", "可能", "发现", "其实", "非常", "很多", "时候", "知道", "认为", "希望", "需要",
            "应该", "开始", "继续", "成为", "变得", "以及", "还是", "一样", "真的", "别人", "大家",
            "所有", "这些", "那些", "这样", "那样", "如何", "为什么"}


@dataclass
class Placement:
    image: str
    start: float
    end: float
    reason: str       # 匹配依据说明


def natural_key(s: str):
    # 数字段按数值比较，其余按小写字符串比较；加类型标记避免 int 与 str 相比报错
    return [(0, int(p), "") if p.isdigit() else (1, 0, p.lower()) for p in re.split(r"(\d+)", s)]


def _tokens_from_text(text: str, limit: int = 12) -> list[str]:
    text = re.sub(r"[^\u4e00-\u9fa5A-Za-z]+", " ", text)
    out: list[str] = []
    for t in jieba.lcut(text):
        t = t.strip().lower()
        if len(t) >= 2 and t not in _STOP_TOKENS and t not in _GENERIC and not t.isdigit():
            if re.fullmatch(r"[a-zA-Z]+", t) and len(t) < 3:
                continue
            out.append(t)
    return list(dict.fromkeys(out))[:limit]


def _filename_tokens(path: str) -> list[str]:
    stem = Path(path).stem
    parts = [p for p in re.split(r"[\s_\-.()（）\[\]【】]+", stem) if p and not p.isdigit()]
    tokens: list[str] = []
    for p in parts:
        if len(p) >= 2 and p.lower() not in _STOP_TOKENS and not re.fullmatch(r"[a-zA-Z]{1,2}", p):
            tokens.append(p.lower())          # 整段优先（如"假努力"）
        tokens.extend(_tokens_from_text(p))   # 再补子词（如"努力"）
    return list(dict.fromkeys(tokens))


def _pinyin(s: str) -> str:
    return "".join(lazy_pinyin(s))


_ocr_engine = None


def _ocr_text(path: str) -> str:
    global _ocr_engine
    try:
        if _ocr_engine is None:
            from rapidocr_onnxruntime import RapidOCR
            _ocr_engine = RapidOCR()
        res, _ = _ocr_engine(path)
        return " ".join(r[1] for r in res) if res else ""
    except Exception:
        return ""


def _fuzzy_hit(token: str, text: str) -> float:
    """token 与 text 中等长片段的最佳相似度（0~1）。"""
    n = len(token)
    if len(text) < n:
        return difflib.SequenceMatcher(None, token, text).ratio()
    best = 0.0
    for i in range(len(text) - n + 1):
        r = difflib.SequenceMatcher(None, token, text[i:i + n]).ratio()
        if r > best:
            best = r
    return best


def _score(cue_text: str, cue_pinyin: str, tokens: list[str], pinyins: list[str]) -> tuple[float, str]:
    total, how = 0.0, ""
    for tok, py in zip(tokens, pinyins):
        if tok in cue_text:
            total += 3
            how = how or f"文件名“{tok}”"
        else:
            r = _fuzzy_hit(tok, cue_text)
            if r >= 0.6:
                total += 2 * r
                how = how or f"相似词“{tok}”"
            elif len(py) >= 7 and py in cue_pinyin:   # 只接受整词长拼音，避免"知识"≈"只是"这类误判
                total += 2
                how = how or f"拼音“{tok}”"
    return total, how


def plan_images(images: list[str], cues: list[Cue], duration: float, *,
                image_duration: float, min_gap: float, start_offset: float,
                smart_match: bool = True, llm_hints: dict | None = None,
                repeat_map: dict | None = None, log=None) -> list[Placement]:
    """repeat_map: {图片路径: "first" | "every"}，未指定的默认只在首次出现时展示。"""
    images = sorted(images, key=natural_key)
    repeat_map = repeat_map or {}
    llm_hints = llm_hints or {}
    if not images or duration <= 0:
        return []
    placements: list[Placement] = []

    def ok(start: float, gap: float) -> bool:
        if start < start_offset or start > duration - 1.5:
            return False
        e = min(start + image_duration, duration - 0.3)
        if e - start < 1.5:
            return False
        for p in placements:
            if not (e + gap <= p.start or start >= p.end + gap):
                return False
        return True

    def place(img: str, start: float, reason: str, gap: float | None = None) -> bool:
        start = max(start_offset, start)
        gaps = [min_gap, min_gap * 0.4, 0.1] if gap is None else [gap]
        if not any(ok(start, g) for g in gaps):
            return False
        e = min(start + image_duration, duration - 0.3)
        placements.append(Placement(image=img, start=round(start, 2), end=round(e, 2), reason=reason))
        return True

    cue_pinyins = [_pinyin(c.text) for c in cues]

    def best_cues(tokens: list[str]) -> list[tuple[float, int, str]]:
        pinyins = [_pinyin(t) for t in tokens]
        scored = []
        for i, c in enumerate(cues):
            s, how = _score(c.text, cue_pinyins[i], tokens, pinyins)
            if s > 0:
                scored.append((s, i, how))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return scored

    unmatched: list[str] = []
    for img in images:
        cands: list[tuple[float, int, str]] = []
        source = ""
        hint = llm_hints.get(Path(img).name)
        if hint and (hint.get("cue_index", -1) >= 0 or hint.get("keywords")):
            # 大模型已给出语义关键词 / 目标句子
            source = "大模型分析"
            kw = [k for k in hint.get("keywords", []) if len(k) >= 2]
            kw_cands = best_cues(kw) if kw else []
            if hint.get("cue_index", -1) >= 0:
                cands.append((100.0, hint["cue_index"], "语义匹配"))
            cands += [(s, i, how) for s, i, how in kw_cands if i != hint.get("cue_index", -1)]
        else:
            cands = best_cues(_filename_tokens(img))
            source = "文件名匹配"
            if (not cands or cands[0][0] < 2.5) and smart_match:
                ocr_toks = _tokens_from_text(_ocr_text(img))
                ocr_cands = best_cues(ocr_toks) if ocr_toks else []
                if ocr_cands and (not cands or ocr_cands[0][0] > cands[0][0]):
                    cands, source = ocr_cands, "图片文字识别"
        placed = False
        every = repeat_map.get(img, "first") == "every"
        for rank, (score, i, how) in enumerate(cands[:5] if not every else cands[:8]):
            if score < 1.2:
                break
            if log:
                log(f"    try {Path(img).name}: score={score:.1f} cue#{i} @{cues[i].start:.1f}s")
            # 最佳候选允许缩小间隔；次优候选必须满足完整间隔
            if place(img, cues[i].start - 0.05, f"{source}：{how} → “{cues[i].plain[:14]}”",
                     gap=min_gap if rank > 0 else None):
                placed = True
                if not every:
                    break
        if not placed:
            unmatched.append(img)

    # 其余图片均匀铺开，优先贴近某句字幕的开头
    if unmatched:
        n = len(unmatched)
        lo, hi = start_offset, max(start_offset, duration - image_duration - 0.5)
        for k, img in enumerate(unmatched):
            target = lo + (hi - lo) * ((k + 0.5) / n if n > 1 else 0.5)
            order = sorted(range(len(cues)), key=lambda i: abs(cues[i].start - target))
            placed = False
            for i in order[:8]:
                if place(img, cues[i].start - 0.05, "均匀分布"):
                    placed = True
                    break
            if not placed and place(img, target, "均匀分布"):
                placed = True
    placements.sort(key=lambda p: p.start)
    return placements
