"""背景音乐：本地音乐库、联网找可商用配乐、按内容推荐搜索词。

联网来源使用 Openverse 公共音频检索（免 Key，匿名有频率限制），只筛选允许商用的授权
（CC0 / CC BY / CC BY-SA），并把作者与授权信息写进成片目录，方便发布时署名。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .config import MUSIC_DIR

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma"}
DOWNLOAD_DIR = MUSIC_DIR / "在线下载"
OPENVERSE_URL = "https://api.openverse.org/v1/audio/"
JAMENDO_URL = "https://api.jamendo.com/v3.0/tracks/"
COMMERCIAL_LICENSES = "cc0,by,by-sa"

# 联网曲库不可达时的短冷却，避免每次点击都卡满超时
_NET_DOWN_MSG = ("联网曲库连不上（api.openverse.org 超时）。可以先用本地音乐库那几首，"
                 "或把 mp3 放进 music 文件夹；也可以在 config.local.json 里加 "
                 "\"jamendo_client_id\" 走 Jamendo 检索（免费注册）")
_NET_DOWN_UNTIL = 0.0

# 允许商用的授权说明，用于界面和成片署名文件
LICENSE_NOTE = {
    "cc0": "CC0 公共领域",
    "by": "CC BY 需署名",
    "by-sa": "CC BY-SA 需署名并以相同方式共享",
    "by-nd": "CC BY-ND 需署名且不可改编",
    "by-nc": "CC BY-NC 仅限非商用",
}


@dataclass
class Track:
    title: str
    creator: str
    license: str
    duration: float
    url: str
    landing_url: str = ""
    provider: str = ""

    def as_dict(self) -> dict:
        return {
            "title": self.title, "creator": self.creator, "license": self.license,
            "license_note": LICENSE_NOTE.get(self.license, self.license),
            "duration": round(self.duration, 1), "duration_text": _mmss(self.duration),
            "url": self.url, "landing_url": self.landing_url, "provider": self.provider,
        }


def _mmss(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def _safe_name(text: str, limit: int = 40) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", text).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned[:limit] or "配乐").strip()


def list_library() -> list[dict]:
    """列出 music 目录里的音乐文件（含在线下载子目录）。"""
    items: list[dict] = []
    for path in sorted(MUSIC_DIR.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in AUDIO_EXTS:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append({
            "path": str(path),
            "name": path.stem,
            "folder": "" if path.parent == MUSIC_DIR else path.parent.name,
            "size_mb": round(stat.st_size / 1048576, 1),
            "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime)),
        })
    return items


def _request(url: str, timeout: int = 20) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": "AutoCut/1.0 (local desktop tool)",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def jamendo_client_id() -> str:
    """可选的 Jamendo 客户端 ID（免费注册）。配了就走 Jamendo 检索，网络更稳。"""
    cid = (os.environ.get("JAMENDO_CLIENT_ID") or "").strip()
    if cid:
        return cid
    try:
        local = json.loads((MUSIC_DIR.parent / "config.local.json").read_text(encoding="utf-8"))
        return str(local.get("jamendo_client_id") or "").strip()
    except Exception:
        return ""


def search_jamendo(query: str, need_seconds: float, limit: int, client_id: str) -> list[dict]:
    params = {
        "client_id": client_id, "format": "json", "limit": str(max(10, limit * 2)),
        "search": query, "audioformat": "mp32", "include": "licenses", "order": "popularity_total",
        "durationbetween": f"{int(max(30, need_seconds))}_3600",
    }
    data = _request(JAMENDO_URL + "?" + urllib.parse.urlencode(params), timeout=15)
    out: list[dict] = []
    for item in data.get("results", []):
        url = str(item.get("audio") or "")
        if not url:
            continue
        try:
            duration = float(item.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        out.append(Track(
            title=str(item.get("name") or "未命名"),
            creator=str(item.get("artist_name") or "未知作者"),
            license="by",
            duration=duration,
            url=url,
            landing_url=str(item.get("shareurl") or ""),
            provider="jamendo",
        ).as_dict())
        if len(out) >= limit:
            break
    return out


def search_online(query: str, need_seconds: float = 60, limit: int = 8) -> list[dict]:
    """按关键词检索可商用配乐。优先 Jamendo（配了 ID 时），其次 Openverse。"""
    global _NET_DOWN_UNTIL
    query = (query or "").strip()
    if not query:
        return []
    if time.time() < _NET_DOWN_UNTIL:
        raise RuntimeError(_NET_DOWN_MSG)
    client_id = jamendo_client_id()
    if client_id:
        try:
            found = search_jamendo(query, need_seconds, limit, client_id)
            if found:
                return found
        except Exception:
            pass

    params = {
        "q": query,
        "page_size": str(max(10, limit * 2)),
        "license_type": "commercial",
        "license": COMMERCIAL_LICENSES,
    }
    tracks: list[Track] = []
    # jamendo 结果在 Openverse 里是整曲，freesound 多为 30 秒预览
    for source in ("jamendo", ""):
        p = dict(params)
        if source:
            p["source"] = source
        try:
            data = _request(OPENVERSE_URL + "?" + urllib.parse.urlencode(p), timeout=8)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise RuntimeError("音乐检索接口暂时限流（免费接口每分钟有次数限制），请等 1 分钟后重试") from e
            if source:
                continue
            raise RuntimeError(f"音乐检索失败：HTTP {e.code}") from e
        except Exception as e:  # noqa
            if isinstance(e, (urllib.error.URLError, TimeoutError, OSError)):
                _NET_DOWN_UNTIL = time.time() + 90
                raise RuntimeError(_NET_DOWN_MSG) from e
            if source:
                continue
            raise RuntimeError(f"音乐检索失败：{e}") from e
        for item in data.get("results", []):
            url = str(item.get("url") or "")
            if not url:
                continue
            license_code = str(item.get("license") or "").lower()
            # 只接受允许商用的授权：CC0 / CC BY / CC BY-SA
            if license_code not in ("cc0", "by", "by-sa"):
                continue
            try:
                duration = float(item.get("duration") or 0) / 1000.0
            except (TypeError, ValueError):
                duration = 0.0
            tracks.append(Track(
                title=str(item.get("title") or "未命名"),
                creator=str(item.get("creator") or "未知作者"),
                license=license_code,
                duration=duration,
                url=url,
                landing_url=str(item.get("foreign_landing_url") or ""),
                provider=str(item.get("provider") or ""),
            ))
        if len(tracks) >= limit:
            break

    # 时长够用的优先，其次按时长从长到短
    enough = [t for t in tracks if t.duration >= need_seconds]
    pick = enough or sorted(tracks, key=lambda t: -t.duration)[:limit]
    seen: set[str] = set()
    out: list[dict] = []
    for track in pick:
        if track.url in seen:
            continue
        seen.add(track.url)
        out.append(track.as_dict())
        if len(out) >= limit:
            break
    return out


def download(url: str, title: str = "", creator: str = "") -> str:
    """把在线曲目下载到 music/在线下载/，返回本地路径。"""
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
    if suffix not in AUDIO_EXTS:
        suffix = ".mp3"
    stem = _safe_name(title or f"配乐_{time.strftime('%Y%m%d_%H%M%S')}")
    target = DOWNLOAD_DIR / f"{stem}{suffix}"
    if target.exists():
        target = DOWNLOAD_DIR / f"{stem}_{time.strftime('%H%M%S')}{suffix}"
    req = urllib.request.Request(url, headers={"User-Agent": "AutoCut/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, target.open("wb") as fp:
        while chunk := resp.read(1 << 18):
            fp.write(chunk)
    if target.stat().st_size < 20 * 1024:
        raise RuntimeError("下载的音频文件过小，可能下载失败")
    # 记一份来源与授权，方便发布时署名
    try:
        note = DOWNLOAD_DIR / "配乐来源.txt"
        existing = note.read_text(encoding="utf-8") if note.exists() else ""
        line = f"{target.name}\t{creator or '未知作者'}\t{url}\n"
        if line not in existing:
            note.write_text(existing + line, encoding="utf-8")
    except Exception:
        pass
    return str(target)


def attribution(music_path: str) -> str:
    """从下载记录里找这首曲子的作者信息，用于成片署名。"""
    try:
        note = DOWNLOAD_DIR / "配乐来源.txt"
        if not note.exists():
            return ""
        name = Path(music_path).name
        for line in note.read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if parts and parts[0] == name:
                return f"{parts[1]}（{parts[2]}）" if len(parts) > 2 else parts[1]
    except Exception:
        pass
    return ""


# ---------- 按内容推荐搜索词 ----------
_MOOD_RULES = (
    (("AI", "人工智能", "科技", "工具", "效率", "编程", "算法"), "calm technology minimal"),
    (("一人公司", "副业", "赚钱", "创业", "商业", "客户"), "inspiring corporate uplifting"),
    (("内耗", "焦虑", "情绪", "成长", "治愈", "自我"), "emotional piano reflective"),
    (("知识", "学习", "复盘", "方法", "教程", "读书"), "soft ambient study"),
    (("自媒体", "短视频", "口播", "vlog"), "light vlog background"),
)


def local_queries(topic: str, text: str = "") -> list[str]:
    combined = f"{topic} {text[:800]}"
    hits = [q for signals, q in _MOOD_RULES if any(s in combined for s in signals)]
    if not hits:
        hits = ["calm background"]
    return hits[:3]


def suggest_queries(topic: str, text: str = "") -> list[str]:
    """优先让大模型按内容给出英文检索词（曲库以英文标签为主）；失败走本地规则。"""
    from . import llm

    if not llm.is_configured():
        return local_queries(topic, text)
    system = "你是短视频配乐选曲助手。只输出 JSON 数组，不要解释。"
    user = (
        "根据下面的口播内容，给出 3 组适合做背景音乐的英文检索词。"
        "要求：纯音乐、不抢人声、情绪贴合内容；每组 2-4 个英文单词，用空格分隔，不要出现歌手名。\n"
        f"主题：{topic}\n内容：{text[:2000]}\n"
        '输出 JSON 数组，例如 ["calm piano minimal","warm corporate ambient","soft technology background"]'
    )
    try:
        content, _ = llm.chat(system, user, max_tokens=200, temperature=0.5)
        data = llm._extract_json(content)
        queries = []
        if isinstance(data, list):
            for item in data:
                q = re.sub(r"[^A-Za-z0-9 \-]", "", str(item)).strip()
                if 3 <= len(q) <= 60:
                    queries.append(q)
        return (queries or local_queries(topic, text))[:3]
    except Exception:
        return local_queries(topic, text)


def auto_pick(topic: str, text: str, need_seconds: float) -> dict:
    """联网找一首并下载，返回 {path, track, queries}。联网不通时退回本地音乐库。"""
    queries = suggest_queries(topic, text)
    last_error = ""
    for query in queries:
        try:
            candidates = search_online(query, need_seconds=need_seconds, limit=6)
        except Exception as e:  # noqa
            last_error = str(e)
            if "限流" in last_error:
                raise
            continue
        for track in candidates:
            try:
                path = download(track["url"], track["title"], track["creator"])
            except Exception as e:  # noqa
                last_error = str(e)
                continue
            return {"path": path, "track": track, "queries": queries, "fallback": False}
    # 联网不可用：用音乐库里已有的曲子兜底，至少能直接剪
    library = list_library()
    if library:
        item = library[0]
        return {
            "path": item["path"],
            "track": {"title": item["name"], "creator": "本地音乐库", "license": "local",
                      "license_note": "本地文件", "duration_text": "", "url": ""},
            "queries": queries,
            "fallback": True,
            "note": last_error or "联网曲库不可用",
        }
    raise RuntimeError(last_error or "没有找到合适的配乐，请换个主题词、把 mp3 放进 music 文件夹，或直接上传音乐")
