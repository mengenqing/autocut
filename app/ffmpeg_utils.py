"""ffmpeg / ffprobe 的轻量封装：探测媒体信息、选择编码器、带进度执行。"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable

from .config import APP_DIR

_ffmpeg_path = shutil.which("ffmpeg")
_ffprobe_path = shutil.which("ffprobe") or (_ffmpeg_path.replace("ffmpeg", "ffprobe") if _ffmpeg_path else None)


class FFmpegError(RuntimeError):
    pass


def ffmpeg_bin() -> str:
    if not _ffmpeg_path or not Path(_ffmpeg_path).exists():
        raise FFmpegError("未找到 ffmpeg，请先安装 ffmpeg 并加入 PATH。")
    return _ffmpeg_path


def ffprobe_bin() -> str:
    return _ffprobe_path or "ffprobe"


def probe(path: str) -> dict:
    """返回 duration / width / height / fps / has_audio。"""
    cmd = [
        ffprobe_bin(), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", path,
    ]
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    if out.returncode != 0:
        raise FFmpegError(f"无法读取媒体信息：{Path(path).name}")
    info = json.loads(out.stdout or "{}")
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    fps = 30.0
    if v and v.get("avg_frame_rate") not in (None, "0/0"):
        num, _, den = v["avg_frame_rate"].partition("/")
        try:
            fps = float(num) / float(den or 1)
        except ValueError:
            pass
    duration = float(info.get("format", {}).get("duration") or (v or {}).get("duration") or 0)
    return {
        "duration": duration,
        "width": int(v["width"]) if v else 0,
        "height": int(v["height"]) if v else 0,
        "fps": round(fps, 2),
        "has_audio": a is not None,
    }


_encoder_cache_file = APP_DIR / "work" / ".encoder_cache"
_encoder_lock = threading.Lock()


def _test_encoder(name: str) -> bool:
    try:
        r = subprocess.run(
            [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "color=c=black:s=320x240:d=0.3",
             "-c:v", name, "-f", "null", "-"],
            capture_output=True, timeout=30,
        )
        return r.returncode == 0
    except Exception:
        return False


def detect_encoder(force: bool = False) -> str:
    """自动选择最快的 H.264 编码器：AMD 核显 > NVIDIA > CPU。结果缓存。"""
    with _encoder_lock:
        if not force and _encoder_cache_file.exists():
            cached = _encoder_cache_file.read_text(encoding="utf-8").strip()
            if cached in ("h264_amf", "h264_nvenc", "libx264"):
                return cached
        chosen = "libx264"
        for name in ("h264_amf", "h264_nvenc", "libx264"):
            if _test_encoder(name):
                chosen = name
                break
        _encoder_cache_file.write_text(chosen, encoding="utf-8")
        return chosen


_BITRATE_BY_TIER = {
    # 平均码率 / 峰值码率，按输出分辨率档位（H.264 口播视频）
    "1080p": ("8M", "12M"),
    "2k": ("14M", "22M"),
    "4k": ("32M", "48M"),
}


def encoder_args(encoder: str, tier: str = "1080p") -> list[str]:
    avg_br, max_br = _BITRATE_BY_TIER.get(tier, _BITRATE_BY_TIER["1080p"])
    if encoder == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "speed", "-rc", "vbr_peak",
                "-b:v", avg_br, "-maxrate", max_br, "-bf", "0"]
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "23",
                "-b:v", "0", "-maxrate", max_br]
    # 软编码用 CRF 控质量，分辨率越高越慢
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]


class CancelToken:
    def __init__(self) -> None:
        self.cancelled = False
        self._procs: list[subprocess.Popen] = []
        self._lock = threading.Lock()

    def cancel(self) -> None:
        self.cancelled = True
        with self._lock:
            for p in self._procs:
                try:
                    p.kill()
                except Exception:
                    pass

    def check(self) -> None:
        if self.cancelled:
            raise InterruptedError("任务已取消")


def run_ffmpeg(
    args: list[str],
    *,
    cwd: Path | None = None,
    cancel: CancelToken | None = None,
    on_progress: Callable[[float], None] | None = None,
    total_duration: float | None = None,
    timeout: int | None = None,
    loglevel: str = "error",
) -> str:
    """执行 ffmpeg；若提供 total_duration，则根据 out_time 回调 0~1 进度。返回 stderr 文本。"""
    cancel = cancel or CancelToken()
    cancel.check()
    cmd = [ffmpeg_bin(), "-hide_banner", "-nostdin", "-y", *args]
    if on_progress is not None and total_duration:
        cmd += ["-progress", "pipe:1", "-stats_period", "0.5", "-loglevel", "error"]
    else:
        cmd += ["-loglevel", loglevel]

    env = dict(os.environ)
    proc = subprocess.Popen(
        cmd, cwd=str(cwd) if cwd else None, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="ignore", bufsize=1,
    )
    with cancel._lock:
        cancel._procs.append(proc)

    # 用独立线程持续排空 stderr：否则 ffmpeg 输出较多（如真实口播有大量 silencedetect 事件）
    # 时，stderr 管道缓冲区写满后 ffmpeg 会阻塞，而主线程还在等 stdout EOF，形成死锁。
    err_lines: list[str] = []

    def _read_err() -> None:
        try:
            assert proc.stderr is not None
            for line in proc.stderr:
                err_lines.append(line)
        except Exception:
            pass

    err_thread = threading.Thread(target=_read_err, daemon=True)
    err_thread.start()

    last_reported = -1.0
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if cancel.cancelled:
                break
            line = line.strip()
            # 注意：ffmpeg 进度里的 out_time_ms / out_time_us 实际都是微秒
            if line.startswith("out_time_ms=") or line.startswith("out_time_us="):
                try:
                    t = int(line.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
                if t >= last_reported:
                    last_reported = t
                    on_progress(max(0.0, min(1.0, t / total_duration))) if on_progress else None
        proc.wait(timeout=timeout)
    finally:
        err_thread.join(timeout=5)
        with cancel._lock:
            if proc in cancel._procs:
                cancel._procs.remove(proc)
        for s in (proc.stdout, proc.stderr):
            try:
                s.close()
            except Exception:
                pass
    cancel.check()
    err = "".join(err_lines)
    if proc.returncode != 0:
        raise FFmpegError(err.strip()[-800:] or f"ffmpeg 退出码 {proc.returncode}")
    return err


_progress_re = re.compile(r"out_time_ms=(\d+)")


def extract_audio_16k(src: str, dst: Path, cancel: CancelToken) -> None:
    run_ffmpeg(["-i", src, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dst)], cancel=cancel)


def _atempo_chain(speed: float) -> str:
    """把任意总倍速拆成多级 atempo，每级落在 0.5~2.0 的稳定区间。

    单级 atempo 只在 0.5~100 有效，0.1x 这种慢放必须链式叠加（0.5 × 0.5 × 0.4）。
    """
    parts: list[str] = []
    s = speed
    while s < 0.5:
        parts.append("atempo=0.5")
        s /= 0.5
    while s > 2.0:
        parts.append("atempo=2.0")
        s /= 2.0
    parts.append(f"atempo={s:.4f}")
    return ",".join(parts)


def change_speed(src: str, speed: float, dst: Path, cancel: CancelToken) -> None:
    """音视频整体变速（视频 setpts、音频 atempo 链），输出中间文件。speed>1 加速、<1 减速。

    后续静音检测/识别/跳剪全部基于该文件，时间轴天然对齐；支持 0.1x~3.0x 任意一倍速。
    """
    run_ffmpeg([
        "-i", src,
        "-filter_complex",
        f"[0:v]setpts=PTS/{speed:.4f}[v];[0:a]{_atempo_chain(speed)}[a]",
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
        str(dst),
    ], cancel=cancel)
