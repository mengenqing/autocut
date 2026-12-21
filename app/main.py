"""AutoCut 本地工作台服务：FastAPI + 原生文件选择框 + 单任务队列。"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import traceback
import uuid
import webbrowser
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import copygen
from . import llm
from . import style as style_mod
from .audiomix import render_preview
from .config import DEFAULT_SETTINGS, DEFAULT_SETTINGS_FILE, save_default_settings, HOST, MUSIC_DIR, OUTPUT_DIR, UPLOAD_DIR, WEB_DIR, WORK_DIR, PORT
from .ffmpeg_utils import CancelToken, detect_encoder, probe
from .music import auto_pick, download as download_music, list_library, search_online, suggest_queries
from .pipeline import run_pipeline
from .publish import SENSITIVE_FILE


def _install_quiet_event_loop() -> None:
    """静默 Windows 上浏览器提前断连产生的 ConnectionResetError(10054) 噪音。

    浏览器取消在途请求（轮询被 clearInterval、预览视频拖动/切换、刷新页面）时会
    重置 TCP 连接，asyncio 的 Proactor 清理回调随后调用 shutdown() 抛 10054 并
    打印整段 traceback。该异常发生在连接拆除阶段，不影响剪辑任务本身，静默即可。
    """
    import asyncio
    import asyncio.proactor_events as proactor_events
    import sys

    if sys.platform != "win32":
        return

    # 从源头包住抛异常的位置：连接拆除时的 shutdown() 抛 10054，
    # 直接吞掉就不会传播到 asyncio 的日志处理器，也不依赖 loop 是否被替换。
    _orig_lost = proactor_events._ProactorBasePipeTransport._call_connection_lost

    def _quiet_lost(self, exc):
        try:
            _orig_lost(self, exc)
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass

    proactor_events._ProactorBasePipeTransport._call_connection_lost = _quiet_lost

    class _QuietProactorPolicy(asyncio.WindowsProactorEventLoopPolicy):
        def new_event_loop(self):
            loop = super().new_event_loop()

            def _handler(loop, context):
                exc = context.get("exception")
                message = str(context.get("message", ""))
                if isinstance(exc, (ConnectionResetError, BrokenPipeError)) or "ConnectionResetError" in message:
                    return
                loop.default_exception_handler(context)

            loop.set_exception_handler(_handler)
            return loop

    asyncio.set_event_loop_policy(_QuietProactorPolicy())


app = FastAPI(title="AutoCut 工作台")
SERVER_STARTED_AT = round(time.time(), 3)


@app.middleware("http")
async def no_cache_static_assets(request, call_next):
    """本机工作台的页面脚本很小，禁止浏览器复用旧 CSS/JS，避免界面更新后点击无效。"""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith((".html", ".css", ".js")):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# ---------- 原生文件选择框 ----------
def native_pick(kind: str, title: str, multiple: bool = False) -> list[str]:
    result: dict = {"paths": []}

    def run() -> None:
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            if kind == "folder":
                p = filedialog.askdirectory(title=title, parent=root)
                result["paths"] = [p] if p else []
            elif kind == "video":
                picked = filedialog.askopenfilenames(title=title, parent=root, filetypes=[
                    ("视频文件", "*.mp4 *.mov *.mkv *.avi *.m4v *.flv *.webm *.ts"), ("所有文件", "*.*")])
                result["paths"] = list(picked)
            elif kind == "music":
                p = filedialog.askopenfilename(title=title, parent=root, filetypes=[
                    ("音频文件", "*.mp3 *.m4a *.wav *.aac *.flac *.ogg *.opus"), ("所有文件", "*.*")])
                result["paths"] = [p] if p else []
            else:
                paths = filedialog.askopenfilenames(title=title, parent=root, filetypes=[
                    ("图片文件", "*.png *.jpg *.jpeg *.webp *.bmp *.gif"), ("所有文件", "*.*")])
                result["paths"] = list(paths)
            root.destroy()
        except Exception as e:  # noqa
            result["error"] = str(e)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=600)
    return result.get("paths", [])


# ---------- 任务 ----------
class Job:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.id: str | None = None
        self.status = "idle"       # idle | running | done | error | cancelled
        self.stage = ""
        self.progress = 0.0
        self.logs: list[str] = []
        self.result = None
        self.error = ""
        self.cancel = CancelToken()
        self.started_at = 0.0

    def snapshot(self) -> dict:
        return {
            "id": self.id, "status": self.status, "stage": self.stage, "progress": round(self.progress, 3),
            "logs": self.logs[-200:], "result": self.result, "error": self.error,
            "elapsed": round(time.time() - self.started_at, 1) if self.started_at and self.status == "running" else None,
        }


job = Job()


def _run_job(videos: list[str], images: list[str], settings: dict) -> None:
    job_dir = WORK_DIR / datetime.now().strftime("%Y%m%d_%H%M%S")
    job_dir.mkdir(parents=True, exist_ok=True)
    # 只保留最近 2 个工作目录
    for old in sorted(WORK_DIR.iterdir())[:-2]:
        if old.is_dir() and old.name.startswith("20"):
            subprocess.run(["cmd", "/c", "rmdir", "/s", "/q", str(old)], capture_output=True)

    def progress(stage: str, p: float) -> None:
        job.stage, job.progress = stage, p

    def log(msg: str) -> None:
        job.logs.append(f"[{datetime.now():%H:%M:%S}] {msg}")

    try:
        res = run_pipeline(videos[0], images, settings, job_dir, OUTPUT_DIR, job.cancel, progress, log,
                           videos=videos)
        job.result = {
            "dir": str(res.output_dir), "video": str(res.video), "cover": str(res.cover),
            "cover_vertical": str(res.cover_vertical) if res.cover_vertical else None,
            "cover_horizontal": str(res.cover_horizontal) if res.cover_horizontal else None,
            "cover_title": res.cover_title, "cover_subtitle": res.cover_subtitle,
            "platform_covers": res.platform_covers,
            "srt": str(res.srt) if res.srt else None, "ass": str(res.ass) if res.ass else None,
            "summary": res.summary, "sensitive_hits": res.sensitive_hits,
            "topics": res.topics, "topic_source": res.topic_source,
            "topic_line": res.topic_line,
            "bgm": res.bgm,
        }
        job.status = "done"
        log("✅ 全部完成")
        try:
            copy = copygen.auto_after_cut(str(res.output_dir), settings, log)
            if copy:
                job.result["platform_copy"] = copy
        except Exception as e:  # noqa
            log(f"平台文案未生成：{e}")
    except InterruptedError:
        job.status = "cancelled"
        job.stage = "已取消"
        log("已取消")
    except Exception as e:  # noqa
        job.status = "error"
        job.error = str(e)
        log("❌ 失败：" + str(e))
        traceback.print_exc()


# ---------- 请求模型 ----------
class StartRequest(BaseModel):
    video: str | None = None
    videos: list[str] = []
    images: list[str] = []
    settings: dict = {}


class SettingsSaveRequest(BaseModel):
    settings: dict = {}
    save_as_default: bool = False


def _merged_settings(s: dict) -> dict:
    out = dict(DEFAULT_SETTINGS)
    out.update({k: v for k, v in s.items() if k in out})
    return out


@app.post("/api/settings/save")
def save_settings(req: SettingsSaveRequest) -> dict:
    merged = _merged_settings(req.settings)
    saved_default = False
    if req.save_as_default:
        merged = save_default_settings(merged)
        DEFAULT_SETTINGS.clear()
        DEFAULT_SETTINGS.update(merged)
        saved_default = True
    return {
        "settings": merged,
        "saved_default": saved_default,
        "default_file": str(DEFAULT_SETTINGS_FILE),
    }


# ---------- 大模型配置（Key 只在本机 config.local.json 配置，界面不录入） ----------
class LLMConfig(BaseModel):
    llm_model: str | None = None


@app.get("/api/llm")
def llm_get() -> dict:
    from .cloud_asr import get_speech_key
    from .llm import mask_secret

    key = llm.get_key()
    speech_key = get_speech_key()
    return {"configured": bool(key), "model": llm.get_model(),
            "key_masked": mask_secret(key),
            "speech_configured": bool(speech_key),
            "speech_key_masked": mask_secret(speech_key)}


@app.post("/api/llm")
def llm_set(req: LLMConfig) -> dict:
    data = llm.load_local()
    if req.llm_model is not None and req.llm_model.strip():
        data["llm_model"] = req.llm_model.strip()
    llm.save_local(data)
    return llm_get()


@app.post("/api/llm/test")
def llm_test() -> dict:
    try:
        return llm.test_connection()
    except Exception as e:  # noqa
        raise HTTPException(400, str(e))


@app.get("/api/state")
def state() -> dict:
    return {
        "settings": DEFAULT_SETTINGS,
        "encoder": detect_encoder(),
        "job": job.snapshot(),
        "output_dir": str(OUTPUT_DIR),
        "music_dir": str(MUSIC_DIR),
        "default_settings_file": str(DEFAULT_SETTINGS_FILE),
        "server_started_at": SERVER_STARTED_AT,
        "sensitive_file": str(SENSITIVE_FILE),
        "copy_skill_file": str(copygen.SKILL_FILE),
        "fonts": style_mod.list_fonts(),
        "style_presets": {k: {"label": v["label"], "note": v["note"], "settings": v["settings"]}
                          for k, v in style_mod.PRESETS.items()},
        "platforms": copygen.PLATFORMS,
        "version": "1.1",
    }


@app.get("/api/fonts")
def fonts() -> dict:
    return {"fonts": style_mod.list_fonts(),
            "presets": {k: {"label": v["label"], "note": v["note"], "settings": v["settings"]}
                        for k, v in style_mod.PRESETS.items()}}


class PickRequest(BaseModel):
    kind: str


class PathRequest(BaseModel):
    path: str


@app.post("/api/pick")
def pick(req: PickRequest) -> dict:
    kind = req.kind
    titles = {"video": "选择口播视频", "images": "选择图片素材（可多选）", "folder": "选择文件夹",
              "music": "选择背景音乐"}
    if kind not in titles:
        raise HTTPException(400, "kind 无效")
    return {"paths": native_pick(kind, titles[kind], multiple=kind in ("images", "video"))}


@app.post("/api/upload")
async def upload(kind: str = Form("image"), files: list[UploadFile] = File(...)) -> dict:
    paths = []
    for f in files:
        safe = Path(f.filename or "file").name
        dst = UPLOAD_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}_{safe}"
        with dst.open("wb") as fp:
            while chunk := await f.read(1 << 20):
                fp.write(chunk)
        paths.append(str(dst))
    return {"paths": paths}


@app.post("/api/probe")
def do_probe(req: PathRequest) -> dict:
    try:
        return probe(req.path)
    except Exception as e:
        raise HTTPException(400, str(e))


# ---------- 背景音乐 ----------
@app.get("/api/music/library")
def music_library() -> dict:
    return {"dir": str(MUSIC_DIR), "items": list_library()}


class MusicSearchRequest(BaseModel):
    query: str
    need_seconds: float = 60


@app.post("/api/music/search")
def music_search(req: MusicSearchRequest) -> dict:
    try:
        return {"items": search_online(req.query, need_seconds=float(req.need_seconds or 60))}
    except Exception as e:  # noqa
        raise HTTPException(400, str(e))


class MusicSuggestRequest(BaseModel):
    topic: str = ""
    text: str = ""


@app.post("/api/music/suggest")
def music_suggest(req: MusicSuggestRequest) -> dict:
    try:
        return {"queries": suggest_queries(req.topic, req.text)}
    except Exception as e:  # noqa
        raise HTTPException(400, str(e))


class MusicDownloadRequest(BaseModel):
    url: str
    title: str = ""
    creator: str = ""


@app.post("/api/music/download")
def music_download(req: MusicDownloadRequest) -> dict:
    try:
        path = download_music(req.url, req.title, req.creator)
        return {"path": path, "name": Path(path).name,
                "duration": round(float(probe(path)["duration"]), 1)}
    except Exception as e:  # noqa
        raise HTTPException(400, f"下载失败：{e}")


class MusicAutoRequest(BaseModel):
    topic: str = ""
    text: str = ""
    need_seconds: float = 60


@app.post("/api/music/auto")
def music_auto(req: MusicAutoRequest) -> dict:
    try:
        result = auto_pick(req.topic, req.text, float(req.need_seconds or 60))
        result["duration"] = round(float(probe(result["path"])["duration"]), 1)
        return result
    except Exception as e:  # noqa
        raise HTTPException(400, str(e))


# ---------- 配乐试听：与成片同一条音频链路 ----------
class PreviewRequest(BaseModel):
    video: str
    music: str
    voice_db: float = 0.0
    music_db: float = -20.0
    ducking: bool = True
    loudnorm: bool = True
    fade: float = 1.5
    music_start: float = 0.0
    start: float | None = None
    duration: float = 20.0


_preview_lock = threading.Lock()


@app.post("/api/preview/mix")
def preview_mix(req: PreviewRequest) -> dict:
    if job.status == "running":
        raise HTTPException(409, "剪辑任务正在进行，请等任务结束后再试听")
    if not Path(req.video).exists():
        raise HTTPException(400, "视频文件不存在")
    if not Path(req.music).exists():
        raise HTTPException(400, "音乐文件不存在，请先选择或下载配乐")
    if not _preview_lock.acquire(blocking=False):
        raise HTTPException(409, "正在生成试听，请稍候")
    try:
        info = probe(req.video)
        duration = max(6.0, min(float(req.duration or 20.0), 30.0))
        start = req.start
        if start is None:
            start = max(0.0, min(info["duration"] * 0.35, max(0.0, info["duration"] - duration)))
        out_dir = WORK_DIR / "preview"
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"mix_{int(time.time())}.m4a"
        render_preview(req.video, req.music, start=float(start), duration=duration,
                       voice_db=float(req.voice_db), music_db=float(req.music_db),
                       loudnorm=bool(req.loudnorm), ducking=bool(req.ducking),
                       fade=float(req.fade), music_start=float(req.music_start), out_path=out)
        for old in sorted(out_dir.glob("mix_*.m4a"))[:-5]:
            old.unlink(missing_ok=True)
        return {"path": str(out), "start": round(float(start), 2), "duration": round(duration, 1)}
    except HTTPException:
        raise
    except Exception as e:  # noqa
        raise HTTPException(400, f"试听生成失败：{e}")
    finally:
        _preview_lock.release()


@app.post("/api/job/start")
def start(req: StartRequest) -> dict:
    if job.status == "running":
        raise HTTPException(409, "已有任务在运行")
    videos = [p for p in (req.videos or []) if str(p).strip()]
    if not videos and req.video:
        videos = [req.video]
    if not videos:
        raise HTTPException(400, "请先选择口播视频")
    for p in videos:
        if not Path(p).exists():
            raise HTTPException(400, f"视频文件不存在：{Path(p).name}")
    for p in req.images:
        if not Path(p).exists():
            raise HTTPException(400, f"图片不存在：{p}")
    job.reset()
    job.id = uuid.uuid4().hex[:8]
    job.status = "running"
    job.stage = "准备中"
    job.started_at = time.time()
    names = "、".join(Path(p).name for p in videos)
    job.logs.append(f"任务开始：{names}（{len(videos)} 段），{len(req.images)} 张图片")
    threading.Thread(target=_run_job, args=(videos, req.images, _merged_settings(req.settings)), daemon=True).start()
    return {"id": job.id}


@app.post("/api/job/cancel")
def cancel() -> dict:
    if job.status == "running":
        job.cancel.cancel()
    return {"ok": True}


@app.post("/api/open")
def open_path(req: PathRequest) -> dict:
    p = Path(req.path)
    if not p.exists():
        raise HTTPException(404, "路径不存在")
    if p.is_dir():
        os.startfile(str(p))
    else:
        subprocess.run(["explorer", "/select,", str(p)])
    return {"ok": True}


# ---------- 按平台发布文案（剪辑前勾选，剪完自动生成） ----------
class CopyGenerateRequest(BaseModel):
    dir: str
    codes: list[str] = []
    title: str = ""
    subtitle: str = ""


@app.post("/api/copygen/generate")
def copygen_generate(req: CopyGenerateRequest) -> dict:
    try:
        payload = copygen.generate_copy(req.dir, req.codes or None,
                                        title=req.title, subtitle=req.subtitle)
        copygen.save_copy(req.dir, payload)
        return payload
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa
        raise HTTPException(400, f"文案生成失败：{e}")


class CopyLoadRequest(BaseModel):
    dir: str


@app.post("/api/copygen/load")
def copygen_load(req: CopyLoadRequest) -> dict:
    payload = copygen.load_copy(req.dir)
    return {"found": bool(payload), "payload": payload}


class CopySaveRequest(BaseModel):
    dir: str
    items: dict


@app.post("/api/copygen/save")
def copygen_save(req: CopySaveRequest) -> dict:
    if not req.items:
        raise HTTPException(400, "没有可保存的文案")
    try:
        record = copygen.save_copy(req.dir, {"items": req.items, "source": "manual"})
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "time": record["time"]}


@app.get("/media")
def media(path: str) -> FileResponse:
    p = Path(path).resolve()
    # 本机单用户服务，仅允许预览图片/视频类文件
    if p.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".mp4", ".mov", ".m4v", ".webm", ".mkv",
                                ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus"}:
        raise HTTPException(403, "不支持的预览类型")
    if not p.exists():
        raise HTTPException(404, "文件不存在")
    return FileResponse(str(p))


app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")


def main() -> None:
    import socket

    import uvicorn

    _install_quiet_event_loop()

    # 端口被占用时给出明确提示，而不是抛一串英文报错
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex((HOST, PORT)) == 0:
            print(f"[AutoCut] Port {PORT} is already in use.")
            print("[AutoCut] Another AutoCut window is probably still running - use that one,")
            print("[AutoCut] or close it and run start.bat again.")
            webbrowser.open(f"http://127.0.0.1:{PORT}")
            return
    if not os.environ.get("AUTOCUT_NO_BROWSER"):
        threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")).start()
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
