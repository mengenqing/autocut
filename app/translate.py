"""双语字幕翻译：把中文口播字幕翻成简短英文，供「网感」风格的第二行小字幕使用。"""
from __future__ import annotations

import json
import re

from . import llm

_STRIP = re.compile(r"[^A-Za-z0-9'’\-\s,.!?]+")


def _clean(line: str) -> str:
    line = str(line or "").strip().strip('"').strip("“”").strip()
    line = line.replace("\n", " ")
    line = _STRIP.sub("", line)
    line = re.sub(r"\s+", " ", line).strip(" ,.!?")
    return line[:60]


def translate_lines(lines: list[str], topic: str = "", batch: int = 20) -> tuple[list[str], dict]:
    """逐条翻译，返回与输入等长的英文数组；条数对不上直接报错，避免字幕错位。"""
    if not lines:
        return [], {}
    system = (
        "你是短视频双语字幕译者。输入是中文口播字幕，每行一条，请逐条翻译成自然、口语化的英文小字幕。"
        "要求：保持说话人的第一人称口吻；每条不超过 8 个英文单词，宁可压缩也不要意译加料；"
        "专有名词、产品名、缩写保留原文；不要加句号，不要加解释，不要合并或拆分条目。"
        "只输出 JSON 数组，元素是字符串，数量必须与输入条数完全一致。"
    )
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
    out: list[str] = []
    for i in range(0, len(lines), batch):
        part = lines[i:i + batch]
        numbered = "\n".join(f"{j + 1}. {t}" for j, t in enumerate(part))
        hint = f"视频主题：{topic.strip()}\n" if topic.strip() else ""
        text, usage = llm.chat(system, f"{hint}字幕：\n{numbered}\n\n请输出 {len(part)} 个元素的 JSON 数组。",
                               max_tokens=1200, temperature=0.3)
        for k in usage_total:
            usage_total[k] += usage.get(k, 0)
        try:
            data = llm._extract_json(text)  # noqa: SLF001  与小节保持一致
        except Exception as e:  # noqa: BLE001
            raise llm.LLMError(f"英文字幕结果解析失败：{e}") from e
        if not isinstance(data, list) or len(data) != len(part):
            raise llm.LLMError("英文字幕条数与中文字幕不一致，已放弃双语字幕以保安全")
        out.extend(_clean(x) for x in data)
    return out, usage_total


def attach(cues, topic: str = "") -> tuple[int, dict]:
    """给每条字幕挂上 cue.en；失败抛 LLMError，由调用方决定是否降级。"""
    lines = [c.plain for c in cues]
    english, usage = translate_lines(lines, topic)
    for cue, en in zip(cues, english):
        cue.en = en
    return sum(1 for c in cues if c.en), usage


def as_json(lines: list[str]) -> str:
    return json.dumps(lines, ensure_ascii=False)
