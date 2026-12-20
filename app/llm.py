"""大模型增强（可选）：字幕上下文纠错、图片文件名语义提取与定位。

使用火山方舟（豆包）OpenAI 兼容接口；API Key 优先保存在本机 `.env`，不会发到浏览器端。
"""
from __future__ import annotations

import difflib
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import APP_DIR

try:
    from dotenv import load_dotenv
    load_dotenv(APP_DIR / ".env")
except ImportError:
    pass

LOCAL_CONFIG = APP_DIR / "config.local.json"
ARK_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
DEFAULT_MODEL = "doubao-seed-1-6-lite-251015"
# 与 subtitles.py 保持一致：只保留汉字、字母、数字
_NON_SUBTITLE_CHARS = re.compile(r"[^一-鿿A-Za-z0-9]+")


# ---------- 本地配置 ----------
def load_local() -> dict:
    if LOCAL_CONFIG.exists():
        try:
            return json.loads(LOCAL_CONFIG.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_local(data: dict) -> None:
    LOCAL_CONFIG.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def usable_secret(value: str | None) -> str:
    """忽略空值和 .env 模板里的占位提示，避免把示例文字当成真实 Key。"""
    s = (value or "").strip().strip('"').strip("'")
    if not s:
        return ""
    low = s.lower()
    placeholders = (
        "在此粘贴", "粘贴你的", "请填入", "your-api-key", "your_api_key",
        "your key", "replace_me", "sk-your", "xxx", "<", ">",
    )
    if any(token in s or token in low for token in placeholders):
        return ""
    return s


def get_key() -> str:
    # 环境变量（含 .env 加载）优先，其次才是 config.local.json
    return (usable_secret(os.environ.get("ARK_API_KEY"))
            or usable_secret(load_local().get("llm_api_key")))


def get_model() -> str:
    return (load_local().get("llm_model") or DEFAULT_MODEL).strip()


def is_configured() -> bool:
    return bool(get_key())


def mask_secret(secret: str, head: int = 3, tail: int = 4) -> str:
    """把敏感串打码：保留前 head 位和后 tail 位，中间全部替换为 *；短串全部打码。"""
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= head + tail:
        return "*" * len(s)
    return s[:head] + "*" * (len(s) - head - tail) + s[-tail:]


def sanitize(text: str, secrets) -> str:
    """把文本里可能出现的真实密钥全部替换成打码形式，防止日志/报错泄露。"""
    out = text
    for s in secrets:
        s = (s or "").strip()
        if s and s in out:
            out = out.replace(s, mask_secret(s))
    return out


# ---------- 调用 ----------
class LLMError(RuntimeError):
    pass


def chat(system: str, user: str, max_tokens: int = 2000, temperature: float = 0.1) -> tuple[str, dict]:
    key = get_key()
    if not key:
        raise LLMError("未配置大模型 API Key")
    body = {
        "model": get_model(),
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "thinking": {"type": "disabled"},
    }
    req = urllib.request.Request(
        ARK_URL, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise LLMError(f"大模型接口返回 {e.code}：{sanitize(detail, [key])}") from e
    except Exception as e:  # noqa
        raise LLMError(f"大模型接口请求失败：{sanitize(str(e), [key])}") from e
    try:
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
    except (KeyError, IndexError):
        raise LLMError("大模型返回格式异常")
    return text, usage


def _extract_json(text: str):
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    s, e = text.find("["), text.rfind("]")
    o, c = text.find("{"), text.rfind("}")
    if o != -1 and (s == -1 or o < s):
        text = text[o:c + 1]
    elif s != -1:
        text = text[s:e + 1]
    return json.loads(text)


def test_connection() -> dict:
    t = time.time()
    text, usage = chat("你是测试助手。", "请只回复“连接成功”四个字。", max_tokens=20)
    return {"ok": True, "reply": text.strip()[:40], "usage": usage,
            "elapsed": round(time.time() - t, 1), "model": get_model()}


# ---------- 关键词筛选 ----------
def extract_keywords(text: str, topic: str = "", candidates: list[str] | None = None,
                     top_k: int = 12) -> tuple[list[str], dict]:
    """让大模型从原文选择主题词；只接受原字幕中真实出现的 2~6 字词组。"""
    source = _NON_SUBTITLE_CHARS.sub("", text)
    if not source:
        return [], {}
    system = (
        "你是短视频字幕高亮编辑。请从口播全文中挑选最值得黄色高亮的主题词或词组。"
        "优先选择核心概念、方法、工具名、专有名词和能承载本段观点的组合词；"
        "不要选择这边、一下、总共、效果、视频、事情等泛化词，不要选择普通虚词、数字或语气词。"
        "每个词必须是原文连续出现的 2~6 个字，不得拼接不相邻的字，不得编造。"
        "只输出 JSON 字符串数组，不要解释。"
    )
    hints = f"\n视频主题：{topic.strip()}" if topic.strip() else ""
    if candidates:
        hints += "\n本地初筛候选（可参考也可否决）：" + "、".join(candidates[:30])
    prompt = f"{hints}\n\n口播全文：\n{text[:12000]}\n\n请选出最多 {top_k} 个高亮词，按重要程度排序。"
    content, usage = chat(system, prompt, max_tokens=800)
    try:
        data = _extract_json(content)
    except Exception as e:
        raise LLMError(f"大模型关键词结果解析失败：{e}") from e
    if not isinstance(data, list):
        raise LLMError("大模型关键词结果不是数组")
    bad = {"这边", "一下", "总共", "最最", "比如说", "还有", "不用", "满意", "视频", "效果", "事情"}
    out: list[str] = []
    for item in data:
        k = _NON_SUBTITLE_CHARS.sub("", str(item))
        if 2 <= len(k) <= 6 and k in source and k not in bad and k not in out:
            out.append(k)
    return out[:top_k], usage


# ---------- 字幕纠错 ----------
def correct_lines(lines: list[str], topic: str, keywords: list[str]) -> tuple[list[str], dict]:
    """按上下文纠正同音字/错别字/标点，保持行数与每行字数基本不变，不改写、不翻译。"""
    if not lines:
        return lines, {}
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
    system = (
        "你是一名中文字幕校对员。输入是语音识别得到的口播字幕，每行一条。"
        "请只做最小改动的纠错：修正同音字、错别字、漏字多字、专有名词、标点，使语句通顺且符合上下文语义；删除“嗯、啊、呃”之类无意义的语气词。"
        "严禁改写句式、增删内容、调整语序或翻译；每行输出对应一行，行数必须相同，每行字数与原行相差不超过3个字。"
        "输出行不要带任何标点符号，只保留汉字、字母和数字。"
        "只输出 JSON 数组，元素为纠正后的字符串，不要解释。"
    )
    hints = ""
    if topic.strip():
        hints += f"\n视频主题：{topic.strip()}"
    if keywords:
        hints += "\n可能出现的专有名词/关键词：" + "、".join(keywords[:40])
    out: list[str] = []
    chunk = 40
    for i in range(0, len(lines), chunk):
        part = lines[i:i + chunk]
        numbered = "\n".join(f"{j + 1}. {t}" for j, t in enumerate(part))
        text, usage = chat(system, f"{hints}\n\n字幕：\n{numbered}\n\n请输出 {len(part)} 行的 JSON 数组。")
        for k in usage_total:
            usage_total[k] += usage.get(k, 0)
        try:
            fixed = _extract_json(text)
        except Exception as e:
            raise LLMError(f"大模型纠错结果解析失败：{e}") from e
        if not isinstance(fixed, list) or len(fixed) != len(part):
            raise LLMError("大模型纠错返回的行数与输入不一致，已放弃纠错以保安全")
        for orig, new in zip(part, fixed):
            new = str(new).strip()
            # 防止模型跑题：相似度太低就保留原文
            out.append(new if difflib.SequenceMatcher(None, orig, new).ratio() >= 0.5 else orig)
    return out, usage_total


def apply_correction(cues, fixed_lines: list[str]) -> None:
    """把纠正后的文本按字符对齐回原字幕，重新计算每条字幕的起止时间。"""
    for cue, new in zip(cues, fixed_lines):
        old = cue.plain
        if not cue.words or new == old:
            continue
        # 原文每个字符的时间（词内按比例插值）
        char_times: list[float] = []
        for w in cue.words:
            n = max(1, len(w.text))
            for k in range(n):
                if n == 1:
                    char_times.append(w.start)
                else:
                    char_times.append(w.start + (w.end - w.start) * k / (n - 1))
        sm = difflib.SequenceMatcher(None, old, new, autojunk=False)
        new_times = [None] * len(new)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                for k in range(j2 - j1):
                    new_times[j1 + k] = char_times[i1 + k]
            else:
                lo = char_times[i1 - 1] if i1 > 0 else cue.start
                hi = char_times[i2] if i2 < len(char_times) else cue.end
                n = max(1, j2 - j1)
                for k in range(j2 - j1):
                    new_times[j1 + k] = lo + (hi - lo) * (k + 1) / (n + 1)
        valid = [t for t in new_times if t is not None]
        if valid:
            cue.start, cue.end = min(valid), max(max(valid), min(valid) + 0.3)
        cue.text = _NON_SUBTITLE_CHARS.sub("", new)   # 兜底：模型若带回标点一律去掉
        cue.hl = []
        cue.breaks = set()


# ---------- 图片语义定位 ----------
def plan_images_llm(image_names: list[str], cue_texts: list[str], topic: str) -> dict:
    """返回 {图片名: {"keywords": [...], "cue_index": int|-1, "reason": str}}。"""
    system = (
        "你是短视频剪辑助手。给你一段口播字幕（带编号）和若干图片的文件名。"
        "文件名可能是短语或一句话，请理解其含义，提取 1~3 个最可能出现在口播里的关键词（用口播里会说的说法，而不是文件名原词），"
        "并选出最适合展示这张图的字幕编号；若口播完全没有相关内容，cue_index 填 -1。"
        '只输出 JSON 对象：{"images":[{"name":文件名,"keywords":["..."],"cue_index":编号,"reason":"一句话"}]}'
    )
    hints = f"\n视频主题：{topic.strip()}" if topic.strip() else ""
    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(cue_texts))
    names = "\n".join(f"- {n}" for n in image_names)
    text, usage = chat(system, f"{hints}\n\n字幕：\n{numbered}\n\n图片文件名：\n{names}")
    try:
        data = _extract_json(text)
    except Exception as e:
        raise LLMError(f"大模型配图结果解析失败：{e}") from e
    result = {}
    for item in data.get("images", []):
        name = str(item.get("name", "")).strip()
        idx = item.get("cue_index", -1)
        try:
            idx = int(idx) - 1
        except (TypeError, ValueError):
            idx = -1
        if name:
            result[name] = {"keywords": [str(k) for k in item.get("keywords", [])][:4],
                            "cue_index": idx if 0 <= idx < len(cue_texts) else -1,
                            "reason": str(item.get("reason", ""))[:40]}
    return result, usage


# ---------- 发布话题推荐 ----------
def recommend_topics_llm(text: str, topic: str, keywords: list[str], limit: int = 8) -> tuple[list[str], str]:
    """根据视频内容推荐适合发布的话题；没有热榜接口时不承诺实时热门。"""
    if not is_configured():
        return [], "local"
    system = "你是短视频发布助手。只输出 JSON，不要解释。"
    user = (
        "根据口播全文和主题，推荐适合抖音发布时携带的话题标签。\n"
        f"主题：{topic}\n关键词：{', '.join(keywords)}\n\n口播全文：\n{text[:4000]}\n\n"
        f"返回 JSON：{{\"topics\":[\"话题1\"]}}，最多 {limit} 个；"
        "每个话题 2-12 个汉字、字母或数字，不带 #；优先具体主题，再给通用主题；"
        "不要编造实时热榜。"
    )
    try:
        content, _usage = chat(system, user, max_tokens=500, temperature=0.4)
        data = _extract_json(content)
        if isinstance(data, list):
            raw_topics = data
        elif isinstance(data, dict):
            raw_topics = data.get("topics", [])
        else:
            raw_topics = []
        topics: list[str] = []
        for item in raw_topics:
            cleaned = _NON_SUBTITLE_CHARS.sub("", str(item).lstrip("#"))
            if 2 <= len(cleaned) <= 12 and cleaned not in topics:
                topics.append(cleaned)
        return topics[:limit], "llm"
    except Exception:
        return [], "local"
