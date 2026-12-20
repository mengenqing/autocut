"""人声与背景音乐的混音链路：成片渲染和试听共用同一套滤镜，保证试听与成片一致。"""
from __future__ import annotations

from pathlib import Path

from .ffmpeg_utils import CancelToken, probe, run_ffmpeg

VOICE_LOUDNESS = "loudnorm=I=-16:TP=-1.5:LRA=11"


def build_audio_chain(total: float, *, loudnorm: bool, voice_db: float, bgm_index: int | None,
                      music_db: float, ducking: bool, fade: float, music_start: float,
                      voice_label: str = "acat", out_label: str = "aout") -> list[str]:
    """生成 audio 相关滤镜。bgm_index 为 None 时只处理人声（保持原有行为）。"""
    voice = []
    if loudnorm:
        voice.append(VOICE_LOUDNESS)
    voice.append("aresample=48000")
    voice.append("aformat=sample_fmts=fltp:channel_layouts=stereo")
    if abs(voice_db) > 0.01:
        voice.append(f"volume={voice_db:.1f}dB")

    if bgm_index is None:
        return [f"[{voice_label}]" + ",".join(voice) + f"[{out_label}]"]

    fade = max(0.0, min(float(fade), max(0.0, total / 2)))
    music = (f"atrim=start={music_start:.3f}:end={music_start + total:.3f},asetpts=PTS-STARTPTS,"
             f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
             f"volume={music_db:.1f}dB")
    if fade > 0.05:
        music += (f",afade=t=in:st=0:d={fade:.2f}"
                  f",afade=t=out:st={max(0.0, total - fade):.2f}:d={fade:.2f}")

    parts = [f"[{bgm_index}:a]" + music + "[bgmraw]"]
    if ducking:
        parts.append(f"[{voice_label}]" + ",".join(voice) + ",asplit=2[voice][vsc]")
        # 人声超过阈值才压低音乐：threshold 为线性幅度，0.08≈-22dB，正好在人声常态电平附近，
        # 说话时音乐约让 4dB，停顿/轻声时音乐抬回来。attack/release 取毫秒。
        parts.append("[bgmraw][vsc]sidechaincompress=threshold=0.06:ratio=3:attack=20:release=300"
                     ":makeup=1[bgm]")
    else:
        parts.append(f"[{voice_label}]" + ",".join(voice) + "[voice]")
        parts.append("[bgmraw]anull[bgm]")
    # normalize=0：不做等分衰减，音量完全由两个滑块决定；最后限幅防爆音
    parts.append("[voice][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                 f"alimiter=limit=0.95:level=false[{out_label}]")
    return parts


def music_duration(path: str) -> float:
    try:
        return float(probe(path)["duration"])
    except Exception:
        return 0.0


def render_preview(video: str, music: str, *, start: float, duration: float, voice_db: float,
                   music_db: float, loudnorm: bool, ducking: bool, fade: float,
                   music_start: float, out_path: Path, cancel: CancelToken | None = None) -> Path:
    """用与成片相同的音频链路，导出试听片段（只有声音，体积小、速度快）。"""
    video_dur = float(probe(video)["duration"])
    start = max(0.0, min(start, max(0.0, video_dur - duration)))
    end = min(video_dur, start + duration)
    duration = max(1.0, end - start)

    # 先把人声截到试听区间并把时间轴归零，音乐再按「全片时间轴」对齐，两边才在同一时间轴上
    # 淡入淡出只属于成片的头尾，试听取中段，这里不做淡入淡出，听到的就是成片中间的真实比例
    music_at = music_start + start
    chain = build_audio_chain(duration, loudnorm=loudnorm, voice_db=voice_db, bgm_index=1,
                              music_db=music_db, ducking=ducking, fade=0.0,
                              music_start=music_at)
    chain.insert(0, f"[0:a]atrim=start={start:.3f}:end={start + duration:.3f},"
                    "asetpts=PTS-STARTPTS[acat]")
    chain.append("[aout]anull[apv]")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "-i", video,
        "-stream_loop", "-1", "-t", f"{music_at + duration + 1:.3f}", "-i", music,
        "-filter_complex", ";".join(chain),
        "-map", "[apv]", "-vn", "-c:a", "aac", "-b:a", "192k", str(out_path),
    ]
    run_ffmpeg(args, cancel=cancel or CancelToken(), timeout=180)
    return out_path


