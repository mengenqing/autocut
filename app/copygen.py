"""按平台生成发布文案：剪辑前勾选平台，剪辑完成后自动生成各平台标题/简介/话题。

只做内容准备（生成、违禁词打码、本地保存），不对接任何发布工具。
文案结果保存在成片文件夹的「发布文案.json」，可在发布页签手改后保存回该文件。
封面文案与各平台文案的写法由 data/copy_skill.md（文案技能文件）驱动，用户可直接修改。
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

from . import llm
from .publish import load_rules, mask_text

# 平台元信息：标题上限按各平台公开规则收紧，超长本地先截断，避免发布时才报错
# covers：该平台发布页要的横/竖封面规格（勾选后各出一张，与视频画布比例无关）
# 依据：抖音电脑端发布页要竖封面+横封面（竖9:16、横16:9，主页按3:4裁切故文字居中）；
# 视频号官方规范竖1080×1920、横1280×720（信息流按6:7裁切故文字居中）；
# 小红书封面可选竖3:4 / 横4:3 / 方1:1；B站官方客服：列表页4:3、播放页16:9需分别上传，
# 竖屏模式另有竖封面，故横封面按投稿要求出4:3，播放页16:9直接用通用横屏封面。
PLATFORMS = [
    {"code": "dy",   "name": "抖音",   "title_max": 30, "short_title": False,
     "note": "标题≤30字；简介与话题拼进正文",
     "covers": {"vertical":   {"w": 1080, "h": 1920, "vertical": True,  "label": "竖屏 9:16"},
                "horizontal": {"w": 1920, "h": 1080, "vertical": False, "label": "横屏 16:9"}}},
    {"code": "sph",  "name": "视频号", "title_max": 30, "short_title": True,
     "note": "短标题建议6~16字；简介与话题拼进正文",
     "covers": {"vertical":   {"w": 1080, "h": 1920, "vertical": True,  "label": "竖屏 9:16"},
                "horizontal": {"w": 1920, "h": 1080, "vertical": False, "label": "横屏 16:9"}}},
    {"code": "xhs",  "name": "小红书", "title_max": 20, "short_title": False,
     "note": "标题≤20字；简介写入正文，话题走话题控件",
     "covers": {"vertical":   {"w": 1080, "h": 1440, "vertical": True,  "label": "竖屏 3:4"},
                "horizontal": {"w": 1440, "h": 1080, "vertical": False, "label": "横屏 4:3"}}},
    {"code": "blbl", "name": "B站",    "title_max": 80, "short_title": False,
     "note": "标题≤80字；横封面4:3供列表页，播放页16:9用通用横屏封面",
     "covers": {"vertical":   {"w": 1080, "h": 1920, "vertical": True,  "label": "竖屏 9:16"},
                "horizontal": {"w": 1280, "h": 960,  "vertical": False, "label": "横屏 4:3"}}},
]
PLATFORM_CODES = [p["code"] for p in PLATFORMS]
COPY_FILE = "发布文案.json"

# ---------- 文案技能文件（用户可编辑，改完保存即生效） ----------
SKILL_FILE = Path(__file__).resolve().parent.parent / "data" / "copy_skill.md"
DEFAULT_SKILL = (
    "封面主标题8~18字，用反差、具体数字或明确利益点，含一个值得高亮的实词；副标题6~20字补充信息。"
    "抖音口语化、开头有钩子；视频号简洁稳重、短标题6~16字；小红书像朋友分享、真诚具体；B站信息完整、标题可长。"
    "第一人称学习者视角，只写视频里真实出现的内容，不夸大、不用绝对化用语、不写鸡汤口号。"
    "话题3~6个贴合主题，优先用已推荐话题。"
)


def load_skill() -> str:
    try:
        if SKILL_FILE.exists():
            text = SKILL_FILE.read_text(encoding="utf-8").strip()
            if text:
                return text
    except Exception:
        pass
    return DEFAULT_SKILL


# ---------- 成片资产与剪辑报告 ----------
def find_assets(out_dir: str) -> dict:
    d = Path(out_dir)
    if not d.is_dir():
        raise ValueError(f"文件夹不存在：{out_dir}")
    videos = sorted(d.glob("*成片*.mp4")) or sorted(d.glob("*.mp4"))
    if not videos:
        raise ValueError("文件夹里没有成片 mp4")

    def pick(*names):
        for n in names:
            p = d / n
            if p.exists():
                return str(p)
        return ""

    covers = {}
    for m in PLATFORMS:
        pair = {}
        for orient, suffix in (("vertical", "竖屏"), ("horizontal", "横屏")):
            p = d / f"封面_{m['name']}_{suffix}.jpg"
            if p.exists():
                pair[orient] = str(p)
        if pair:
            covers[m["code"]] = pair
    return {
        "dir": str(d),
        "video": str(videos[0]),
        "cover_vertical": pick("封面_竖屏.jpg", "封面.jpg"),
        "cover_horizontal": pick("封面_横屏.jpg", "封面.jpg"),
        "covers": covers,
    }


def read_report(out_dir: str) -> dict:
    p = Path(out_dir) / "剪辑报告.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _report_text(report: dict) -> str:
    cues = report.get("cues") or []
    return "，".join(str(c.get("text", "")).replace("\n", "") for c in cues)


# ---------- 封面文案（按文案技能生成，封面标题留空时用） ----------
def generate_cover_copy(text: str, topic: str = "", keywords: list[str] | None = None) -> dict:
    """返回 {"title": 主标题, "subtitle": 副标题}；未配置大模型或失败时返回 {}。"""
    if not (llm.is_configured() and text.strip()):
        return {}
    skill = load_skill()
    system = (
        "你是短视频封面文案编辑。按【文案技能】里“封面文案”一节写封面主标题和副标题。"
        "主标题≤18字、副标题≤20字；不得夸大、不得编造视频里没有的内容。只输出 JSON，不要解释。")
    user = (
        f"【文案技能】\n{skill}\n\n"
        f"视频主题：{topic or '（未填）'}\n关键词：{'、'.join((keywords or [])[:10])}\n\n"
        f"口播全文：\n{text[:3000]}\n\n"
        '返回 JSON：{"title":"主标题","subtitle":"副标题"}')
    content, _usage = llm.chat(system, user, max_tokens=300, temperature=0.5)
    data = llm._extract_json(content)
    if isinstance(data, dict) and str(data.get("title", "")).strip():
        return {"title": str(data["title"]).strip()[:18],
                "subtitle": str(data.get("subtitle", "")).strip()[:20]}
    return {}


# ---------- 按勾选平台渲染封面（每平台横屏+竖屏各一张） ----------
def render_platform_covers(frame, out_dir, title: str, subtitle: str, keywords: list[str],
                           codes: list[str], base_v=None, base_h=None) -> dict:
    """勾选了哪个平台，就出该平台发布页要的横、竖两张封面（封面_平台名_横屏/竖屏.jpg）。

    封面比例只由平台规格决定，与视频画布比例（canvas_mode）无关。
    同比例只渲染一次：9:16 复用竖屏底图、16:9 复用横屏底图，其余比例单独渲染。
    返回 {平台code: {"vertical": 路径, "horizontal": 路径}}。
    """
    from . import cover as cover_mod

    out = Path(out_dir)
    rendered: dict[tuple[int, int], Path] = {}
    if base_v:
        rendered[(1080, 1920)] = Path(base_v)
    if base_h:
        rendered[(1920, 1080)] = Path(base_h)
    covers: dict[str, dict] = {}
    for meta in PLATFORMS:
        if meta["code"] not in codes:
            continue
        pair: dict[str, str] = {}
        for orient, suffix in (("vertical", "竖屏"), ("horizontal", "横屏")):
            spec = meta["covers"][orient]
            key = (spec["w"], spec["h"])
            dst = out / f"封面_{meta['name']}_{suffix}.jpg"
            if key in rendered:
                if rendered[key] != dst:
                    shutil.copy2(rendered[key], dst)
            else:
                cover_mod.make_cover(Path(frame), dst, title, subtitle, keywords,
                                     vertical=spec["vertical"], out_w=spec["w"], out_h=spec["h"])
                rendered[key] = dst
            pair[orient] = str(dst)
        covers[meta["code"]] = pair
    return covers


# ---------- 按平台文案生成 ----------
def _fallback_copy(report: dict, meta: dict, cover_title: str = "", cover_subtitle: str = "") -> dict:
    title = cover_title or (report.get("settings", {}).get("cover_title") or "").strip()
    text = _report_text(report)
    if not title:
        title = text[:meta["title_max"]] or "口播分享"
    desc = cover_subtitle or (report.get("settings", {}).get("cover_subtitle") or "").strip()
    if not desc:
        desc = text[:80]
    tags = (report.get("topics") or [])[:5]
    item = {"title": title[:meta["title_max"]], "description": desc[:200], "tags": tags}
    if meta["short_title"]:
        item["shortTitle"] = title[:16]
    return item


def generate_copy(out_dir: str, codes: list[str] | None = None,
                  title: str = "", subtitle: str = "") -> dict:
    """返回 {dir, items: {平台: 文案}, source, sensitive_hits, assets, platforms, cover_title, cover_subtitle}。

    title/subtitle：发布页签输入框里的当前封面文案；留空则用剪辑时的封面文案。
    各平台标题统一用封面主标题（按平台字数上限截断），保证封面与文案一致。
    标题有变化或新勾选平台缺封面时，用成片文件夹里的封面底图重渲染横竖封面，不用重跑剪辑。
    """
    assets = find_assets(out_dir)
    selected = [c for c in (codes or PLATFORM_CODES) if c in PLATFORM_CODES]
    if not selected:
        raise ValueError("没有勾选任何平台")
    metas = [m for m in PLATFORMS if m["code"] in selected]

    report = read_report(out_dir)
    text = _report_text(report)
    topic = report.get("settings", {}).get("video_topic", "")
    keywords = report.get("keywords") or []
    topics = report.get("topics") or []
    rules = load_rules()

    rep_title = str(report.get("cover_title") or report.get("settings", {}).get("cover_title") or "").strip()
    rep_sub = str(report.get("cover_subtitle") or report.get("settings", {}).get("cover_subtitle") or "").strip()
    eff_title = (title or "").strip() or rep_title
    eff_subtitle = (subtitle or "").strip() or rep_sub

    # 封面重渲染：标题/副标题变了，或勾选的平台还没有横竖封面
    out_d = Path(out_dir)
    frame = out_d / "封面底图.jpg"
    if eff_title and not frame.exists():
        # 兼容旧成片目录（没有底图）：从原始素材按剪辑报告的封面时间补取一帧
        try:
            from . import cover as cover_mod
            srcs = report.get("videos") or []
            t = float(report.get("cover_time") or 1.0) * float(report.get("settings", {}).get("playback_speed") or 1.0)
            if srcs and Path(srcs[0]).exists():
                cover_mod.extract_frame(Path(srcs[0]), t, frame)
        except Exception:
            pass
    if eff_title and frame.exists():
        same_text = eff_title == rep_title and eff_subtitle == rep_sub
        have = assets.get("covers") or {}
        missing = any(len(have.get(c) or {}) < 2 for c in selected)
        if not same_text or missing:
            from . import cover as cover_mod
            kw = list(dict.fromkeys((report.get("extra_keywords") or []) + keywords))
            m_title, _t_hits = mask_text(eff_title, rules)
            m_sub, _s_hits = mask_text(eff_subtitle, rules)
            base_v, base_h = out_d / "封面_竖屏.jpg", out_d / "封面_横屏.jpg"
            if not same_text or not base_v.exists() or not base_h.exists():
                cover_mod.make_cover(frame, base_v, m_title, m_sub, kw, vertical=True)
                cover_mod.make_cover(frame, base_h, m_title, m_sub, kw, vertical=False)
                shutil.copy2(base_v, out_d / "封面.jpg")
            render_platform_covers(frame, out_dir, m_title, m_sub, kw, selected,
                                   base_v if base_v.exists() else None,
                                   base_h if base_h.exists() else None)
            if report:
                report["cover_title"], report["cover_subtitle"] = eff_title, eff_subtitle
                try:
                    (out_d / "剪辑报告.json").write_text(
                        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
            assets = find_assets(out_dir)

    items: dict[str, dict] = {}
    source = "local"
    if llm.is_configured() and text:
        skill = load_skill()
        plat_lines = "\n".join(
            f"- {m['code']}（{m['name']}）：标题≤{m['title_max']}字" +
            ("，另需 shortTitle 短标题6~16字" if m["short_title"] else "")
            for m in metas)
        system = (
            "你是短视频多平台发布编辑。同一支口播视频分发到多个平台，按【文案技能】的风格与写法要求改写。\n\n"
            f"【文案技能（用户自定义，优先遵循）】\n{skill}\n\n"
            "【硬性要求】各平台 title 一律使用给定的封面主标题原文，不要另写标题；"
            "标题和简介不得夸大、不得用绝对化用语、不得编造视频里没有的内容；"
            "简介不要带#话题（话题单独放 tags）；严格遵守各平台字数上限。只输出 JSON，不要解释。")
        example = ",".join(
            f'"{m["code"]}":{{"title":"...","description":"...","tags":["话题1"]}}' for m in metas)
        user = (
            f"平台与字数限制：\n{plat_lines}\n\n"
            f"封面主标题（各平台 title 统一用这句）：{eff_title or '（未定，请按内容自拟）'}\n"
            f"封面副标题：{eff_subtitle or '（无）'}\n"
            f"视频主题：{topic or '（未填）'}\n关键词：{'、'.join(keywords[:10])}\n"
            f"已推荐话题：{'、'.join(topics[:8])}\n\n口播全文：\n{text[:3000]}\n\n"
            f"返回 JSON：{{{example}}}；tags 每个2~12字、不带#、每平台3~6个，优先用已推荐话题。")
        data = None
        for _attempt in range(2):   # 模型偶发输出坏 JSON，解析失败重试一次
            try:
                content, _usage = llm.chat(system, user, max_tokens=1500, temperature=0.4)
                data = llm._extract_json(content)
                break
            except Exception:
                data = None
        if isinstance(data, dict):
            for meta in metas:
                raw = data.get(meta["code"]) or {}
                if raw.get("title") or raw.get("description"):
                    items[meta["code"]] = raw
            if items:
                source = "llm"

    hits: list[dict] = []
    for meta in metas:
        item = items.get(meta["code"]) or _fallback_copy(report, meta, eff_title, eff_subtitle)
        # 标题与封面保持一致：统一用封面主标题，按平台字数上限截断
        title = eff_title[:meta["title_max"]] if eff_title else str(item.get("title", "")).strip()[:meta["title_max"]]
        desc = str(item.get("description", "")).strip()[:500]
        tags = [str(t).lstrip("#").strip() for t in (item.get("tags") or topics)[:6] if str(t).strip()]
        short = str(item.get("shortTitle", "")).strip()[:16] if meta["short_title"] else ""
        if meta["short_title"] and not short:
            short = title[:16]
        masked = {}
        for field, value in (("title", title), ("description", desc), ("shortTitle", short)):
            if not value:
                continue
            new, found = mask_text(value, rules)
            masked[field] = new
            for h in found:
                hits.append({"platform": meta["code"], "field": field, "word": h["word"], "reason": h["reason"]})
        clean_tags = []
        for t in tags:
            new, found = mask_text(t, rules)
            for h in found:
                hits.append({"platform": meta["code"], "field": "tags", "word": h["word"], "reason": h["reason"]})
            clean_tags.append(new)
        out = {"title": masked.get("title", title), "description": masked.get("description", desc),
               "tags": clean_tags}
        if meta["short_title"]:
            out["shortTitle"] = masked.get("shortTitle", short)
        items[meta["code"]] = out

    return {"dir": str(Path(out_dir)), "items": items, "source": source, "sensitive_hits": hits,
            "assets": assets, "platforms": metas,
            "cover_title": eff_title, "cover_subtitle": eff_subtitle}


# ---------- 本地保存 / 读取 ----------
def save_copy(out_dir: str, payload: dict) -> dict:
    d = Path(out_dir)
    if not d.is_dir():
        raise ValueError(f"文件夹不存在：{out_dir}")
    record = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": payload.get("source", "manual"),
        "items": payload.get("items") or {},
        "sensitive_hits": payload.get("sensitive_hits") or [],
        "cover_title": payload.get("cover_title", ""),
        "cover_subtitle": payload.get("cover_subtitle", ""),
    }
    (d / COPY_FILE).write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def load_copy(out_dir: str) -> dict | None:
    p = Path(out_dir) / COPY_FILE
    if not p.exists():
        return None
    try:
        record = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(record, dict) or not record.get("items"):
        return None
    codes = [c for c in record["items"] if c in PLATFORM_CODES]
    try:
        assets = find_assets(out_dir)
    except Exception:
        assets = {}
    return {"dir": str(Path(out_dir)), "items": record["items"], "source": record.get("source", "local"),
            "sensitive_hits": record.get("sensitive_hits") or [],
            "platforms": [m for m in PLATFORMS if m["code"] in codes],
            "assets": assets, "time": record.get("time", ""),
            "cover_title": record.get("cover_title", ""), "cover_subtitle": record.get("cover_subtitle", "")}


def auto_after_cut(out_dir: str, settings: dict, log) -> dict | None:
    """剪辑完成后按勾选平台自动生成文案并落盘；未勾选平台则跳过。"""
    codes = [c for c in (settings.get("publish_platforms") or []) if c in PLATFORM_CODES]
    if not codes:
        return None
    payload = generate_copy(out_dir, codes)
    save_copy(out_dir, payload)
    names = "、".join(m["name"] for m in payload["platforms"])
    src = "大模型按平台调性生成" if payload["source"] == "llm" else "本地规则生成（未配置大模型）"
    log(f"📝 已生成发布文案：{names}（{src}），见发布页签，已存 发布文案.json")
    return payload