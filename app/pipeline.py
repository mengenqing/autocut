"""一键剪辑流水线：探测 → 静音分析 → 语音识别 → 字幕/配图规划 → 单次渲染 → 封面。"""
from __future__ import annotations

import json
import shutil
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import copygen
from . import cover as cover_mod
from . import llm
from . import style as style_mod
from . import translate
from .alignment import align_with_local_audio
from .asr import Word, transcribe
from .audiomix import build_audio_chain, music_duration
from .ffmpeg_utils import (CancelToken, change_speed, detect_encoder, encoder_args,
                           extract_audio_16k, probe, run_ffmpeg)
from .images import _filename_tokens, plan_images
from .music import attribution
from .publish import (
    SENSITIVE_FILE, hits_to_dict, load_rules, mask_cover_text, mask_cues,
    recommend_topics, topic_line,
)
from .silence import CutPlan, detect_silence, plan_cuts, plan_from_cuts
from .subtitles import (Cue, build_cues, enforce_caps, extract_keywords, filler_clusters,
                        mark_highlights, split_fillers, split_keywords, to_ass, to_srt)

ProgressFn = Callable[[str, float], None]   # (阶段描述, 总进度 0~1)
LogFn = Callable[[str], None]


@dataclass
class JobResult:
    output_dir: Path
    video: Path
    cover: Path
    srt: Path | None
    ass: Path | None
    report: Path
    cover_vertical: Path | None = None
    cover_horizontal: Path | None = None
    cover_title: str = ""
    cover_subtitle: str = ""
    platform_covers: dict = field(default_factory=dict)
    summary: dict = field(default_factory=dict)
    sensitive_hits: list[dict] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    topic_source: str = ""
    topic_line: str = ""
    bgm: dict | None = None


def _even(n: int) -> int:
    n = int(n)
    return n if n % 2 == 0 else n - 1


# 各导出档位的（短边，长边）目标像素
RES_BOX = {
    "1080p": (1080, 1920),
    "2k": (1440, 2560),
    "4k": (2160, 3840),
}


def target_dimensions(src_w: int, src_h: int, mode, tier: str) -> tuple[int, int]:
    """按源比例与画布模式计算成片画布（偶数尺寸）。

    mode：keep 保持原比例 | vertical 竖屏 9:16 | landscape 横屏 16:9。
    低清源会被放大到目标档位。
    """
    if isinstance(mode, bool):          # 兼容旧的布尔参数
        mode = "vertical" if mode else "keep"
    short_t, long_t = RES_BOX.get(tier, RES_BOX["1080p"])
    if mode == "vertical":
        if src_w >= src_h:
            return short_t, long_t                       # 横屏转竖屏：固定 9:16 模糊背景画布
        ratio = min(short_t / min(src_w, src_h), long_t / max(src_w, src_h))
        return _even(src_w * ratio), _even(src_h * ratio)
    if mode == "landscape":
        if src_h > src_w:
            return long_t, short_t                       # 竖屏转横屏：固定 16:9 模糊背景画布
        ratio = min(long_t / max(src_w, src_h), short_t / min(src_w, src_h))
        return _even(src_w * ratio), _even(src_h * ratio)
    ratio = long_t / max(src_w, src_h)                   # 保持比例：长边对齐目标
    return _even(src_w * ratio), _even(src_h * ratio)



def build_filter_graph(keeps: list[tuple[float, float]], placements, out_w: int, out_h: int,
                       fps: int, canvas_mode, src_w: int, src_h: int,
                       image_mode: str, loudnorm: bool, ass_name: str | None, n_images: int,
                       audio: dict | None = None, jump_zoom: float = 0.0) -> tuple[list[str], str]:
    """返回 (filter_complex 文本, 视频输出标签)。图片输入编号从 1 开始。

    canvas_mode：keep / vertical / landscape，前两者之外的比例差用模糊背景填充。
    jump_zoom：跳剪处推镜百分比（整片一条连续缩放曲线），0 表示不推。
    """
    f = []
    audio = audio or {}
    total = float(audio.get("total") or 0.0)
    if isinstance(canvas_mode, bool):        # 兼容旧的 vertical 布尔参数
        canvas_mode = "vertical" if canvas_mode else "keep"
    zoom = max(0.0, min(10.0, float(jump_zoom or 0.0)))
    can_zoom = zoom > 0 and src_w % 2 == 0 and src_h % 2 == 0
    if len(keeps) > 1 or keeps[0][0] > 0.01:
        n = len(keeps)
        for i, (s, e) in enumerate(keeps):
            f.append(f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[v{i}]")
            f.append(f"[0:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS[a{i}]")
        f.append("".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vraw]")
        f.append("".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[acat]")
        # 手机录像常见可变帧率，统一成恒定帧率再编码
        f.append(f"[vraw]fps={fps}[vcat]")
    else:
        f.append("[0:v]fps=%d[vcat]" % fps)
        f.append("[0:a]anull[acat]")

    # 跳剪推镜：整条时间轴只挂一次 zoompan，按段落给连续的缩放曲线
    # （偶段 1.00→1+z，奇段 1+z→1.00，切点首尾数值相等）。
    # 早期版本是“奇数段固定放大 z”，切点画面尺寸突变，段落一多就一卡一卡；
    # 而逐段挂 zoompan 会同时缓存几十路画面，14G 机器直接 OOM。
    if can_zoom:
        segs, cum = [], 0
        for i, (s, e) in enumerate(keeps):
            nf = max(2, round(max(0.04, e - s) * fps))
            z_hi = 1 + zoom / 100
            a, b = (1.0, z_hi) if i % 2 == 0 else (z_hi, 1.0)
            segs.append((cum, nf, a, b))
            cum += nf
        tail = f"({segs[-1][2]:.4f}+({segs[-1][3] - segs[-1][2]:.4f})*(on-{segs[-1][0]})/{segs[-1][1] - 1})"
        for c, nf, a, b in reversed(segs[:-1]):
            piece = f"({a:.4f}+({b - a:.4f})*(on-{c})/{nf - 1})"
            tail = f"if(lt(on,{c + nf}),{piece},{tail})"
        f.append(f"[vcat]zoompan=z='{tail}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                 f"d=1:s={src_w}x{src_h}:fps={fps},setsar=1[vzoom]")
        vcat = "vzoom"
    else:
        vcat = "vcat"

    # 画布：目标比例与源比例不一致时，用同一帧的模糊放大版铺满，主体完整不裁切
    fill_blur = canvas_mode != "keep" and abs((src_w / src_h) - (out_w / out_h)) > 0.02
    if fill_blur:
        f.append(f"[{vcat}]split=2[bg][fg]")
        # 先缩小再模糊再放大，画质够用且快数倍
        bw, bh = _even(out_w // 4), _even(out_h // 4)
        f.append(f"[bg]scale={bw}:{bh}:force_original_aspect_ratio=increase,"
                 f"crop={bw}:{bh},boxblur=luma_radius=8:luma_power=2,scale={out_w}:{out_h}[bg2]")
        f.append(f"[fg]scale={out_w}:-2:flags=lanczos[fg2]")
        f.append("[bg2][fg2]overlay=(W-w)/2:(H-h)/2:shortest=1[vbase]")
    else:
        if (src_w, src_h) != (out_w, out_h):
            f.append(f"[{vcat}]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                     f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2[vbase]")
        else:
            f.append(f"[{vcat}]null[vbase]")

    cur = "vbase"
    for k, p in enumerate(placements):
        dur = p.end - p.start
        n_frames = max(2, round(dur * fps))
        if image_mode == "fit":
            # 完整展示图片（不裁切）+ 自身模糊版铺满背景。
            # 推拉动效：先放大到 2 倍再交给 zoompan，整数取整误差缩回后只有亚像素，避免慢放大时抖动。
            bw, bh = out_w // 4, out_h // 4
            ss = 2 if max(out_w, out_h) <= 1920 else 1   # 2K/4K 本身像素密度高，无需再超采样
            sw, sh = _even(out_w * ss), _even(out_h * ss)
            zoom = f"1.06-0.05*min(on/{n_frames},1)"     # 从 1.06 缓慢回到 1.0
            f.append(f"[{k + 1}:v]split=2[ia{k}][ib{k}]")
            f.append(f"[ia{k}]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,"
                     f"crop={out_w}:{out_h},scale={bw}:{bh},boxblur=luma_radius=8:luma_power=2,"
                     f"scale={out_w}:{out_h}[ibg{k}]")
            f.append(f"[ib{k}]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease[ifg{k}]")
            f.append(f"[ibg{k}][ifg{k}]overlay=(W-w)/2:(H-h)/2[ic0{k}]")
            f.append(f"[ic0{k}]scale={sw}:{sh}:flags=bicubic,format=yuv420p,"
                     f"zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                     f":d=1:s={out_w}x{out_h}:fps={fps},format=yuva420p,"
                     f"setpts=PTS-STARTPTS+{p.start:.3f}/TB,"
                     f"fade=t=in:st={p.start:.3f}:d=0.3:alpha=1,fade=t=out:st={p.end - 0.3:.3f}:d=0.3:alpha=1[img{k}]")
            f.append(f"[{cur}][img{k}]overlay=0:0:eof_action=pass:"
                     f"enable='between(t,{p.start:.3f},{p.end:.3f})'[v{k + 1}]")
        else:  # card 居中卡片：完整展示 + 白边 + 从下方上浮淡入，上滑淡出
            card_w = int(out_w * 0.82) // 2 * 2
            card_h = int(out_h * 0.72) // 2 * 2
            f.append(f"[{k + 1}:v]scale={card_w}:{card_h}:force_original_aspect_ratio=decrease,"
                     f"pad=iw+24:ih+24:12:12:white,format=yuva420p,"
                     f"setpts=PTS-STARTPTS+{p.start:.3f}/TB,"
                     f"fade=t=in:st={p.start:.3f}:d=0.35:alpha=1,"
                     f"fade=t=out:st={p.end - 0.3:.3f}:d=0.3:alpha=1[img{k}]")
            y_expr = (f"(H-h)/2+40*(1-min((t-{p.start:.3f})/0.35,1))"
                      f"-30*max(0,(t-({p.end - 0.3:.3f}))/0.3)")
            f.append(f"[{cur}][img{k}]overlay=x=(W-w)/2:y='{y_expr}':eof_action=pass:"
                     f"enable='between(t,{p.start:.3f},{p.end:.3f})'[v{k + 1}]")
        cur = f"v{k + 1}"

    f.append(f"[{cur}]" + (f"ass={ass_name}," if ass_name else "") + "format=yuv420p[vout]")
    f.extend(build_audio_chain(
        total, loudnorm=loudnorm,
        voice_db=float(audio.get("voice_db", 0.0)),
        bgm_index=audio.get("bgm_index"),
        music_db=float(audio.get("music_db", -8.0)),
        ducking=bool(audio.get("ducking", True)),
        fade=float(audio.get("fade", 1.5)),
        music_start=float(audio.get("music_start", 0.0)),
    ))
    return f, "vout"


def merge_sources(paths: list[str], out_path: Path, canvas_mode: str, tier: str, fps: int,
                  cancel: CancelToken, progress: ProgressFn, log: LogFn) -> float:
    """按给定顺序把多段视频拼成一条，返回总时长。

    统一到同一个画布：比例一致的直接缩放；比例不一致的（横竖混剪）用同一帧的
    模糊放大版铺满，主体完整显示、不裁切。同时统一帧率与音频格式（48k 立体声），
    没有音轨的段落补静音，保证后续静音分析、识别、跳剪的时间轴是一条直线。
    """
    infos = [probe(p) for p in paths]
    cw, ch = target_dimensions(infos[0]["width"], infos[0]["height"], canvas_mode, tier)
    log(f"合并 {len(paths)} 段视频 → 统一画布 {cw}x{ch}（{canvas_mode}）")
    total = sum(max(0.1, inf["duration"]) for inf in infos)

    args: list[str] = []
    parts: list[str] = []
    idx = 0
    for i, (p, inf) in enumerate(zip(paths, infos)):
        args += ["-i", p]
        vi = idx
        idx += 1
        same_ar = abs((inf["width"] / inf["height"]) - (cw / ch)) <= 0.02
        if same_ar:
            parts.append(f"[{vi}:v]scale={cw}:{ch}:force_original_aspect_ratio=decrease,"
                         f"pad={cw}:{ch}:(ow-iw)/2:(oh-ih)/2,fps={fps},setsar=1[v{i}]")
        else:
            bw, bh = _even(cw // 4), _even(ch // 4)
            parts.append(
                f"[{vi}:v]split=2[m{i}][n{i}];"
                f"[m{i}]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
                f"boxblur=luma_radius=8:luma_power=2,scale={cw}:{ch}[b{i}];"
                f"[n{i}]scale={cw}:{ch}:force_original_aspect_ratio=decrease[f{i}];"
                f"[b{i}][f{i}]overlay=(W-w)/2:(H-h)/2,fps={fps},setsar=1[v{i}]")
        if inf["has_audio"]:
            parts.append(f"[{vi}:a]aresample=48000,"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")
        else:
            args += ["-f", "lavfi", "-t", f"{max(0.1, inf['duration']):.3f}",
                     "-i", "anullsrc=r=48000:cl=stereo"]
            ai = idx
            idx += 1
            parts.append(f"[{ai}:a]aresample=48000,"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")
    joined = "".join(f"[v{i}][a{i}]" for i in range(len(paths)))
    parts.append(f"{joined}concat=n={len(paths)}:v=1:a=1[vout][aout]")

    progress("合并多段视频", 0.005)
    run_ffmpeg(args + ["-filter_complex", ";".join(parts), "-map", "[vout]", "-map", "[aout]",
                       "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                       "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                       "-movflags", "+faststart", str(out_path)],
               cwd=out_path.parent, cancel=cancel, total_duration=total,
               on_progress=lambda r: progress("合并多段视频", 0.005 + 0.03 * r))
    return total


def run_pipeline(video: str, images: list[str], settings: dict, work_dir: Path,
                 output_root: Path, cancel: CancelToken,
                 progress: ProgressFn, log: LogFn,
                 videos: list[str] | None = None) -> JobResult:
    t0 = time.time()
    work_dir.mkdir(parents=True, exist_ok=True)
    paths = [str(p) for p in (videos or []) if str(p).strip()]
    if not paths:
        paths = [str(video)] if video else []
    if not paths:
        raise RuntimeError("没有选择口播视频。")
    for p in paths:
        if not Path(p).exists():
            raise FileNotFoundError(f"视频不存在：{p}")
    orig_stem = Path(paths[0]).stem
    out_dir = output_root / f"{orig_stem}_AutoCut_{datetime.now():%Y%m%d_%H%M}"
    out_dir.mkdir(parents=True, exist_ok=True)

    # 0a. 多段视频按拖入顺序合并成一条（统一画布/帧率/音频）
    video = paths[0]
    if len(paths) > 1:
        merged = work_dir / "merged.mp4"
        merged_fps = max(24, min(60, round(probe(paths[0])["fps"])))
        merge_sources(paths, merged, settings.get("canvas_mode", "keep"),
                      settings.get("resolution", "1080p"), merged_fps, cancel, progress, log)
        video = str(merged)
        log(f"已合并 {len(paths)} 段：{' → '.join(Path(p).name for p in paths)}")

    # 0b. 变速：先变速，后续静音分析、识别、跳剪、封面都基于变速后的文件，字幕天然对齐
    speed = float(settings.get("playback_speed", 1.0) or 1.0)
    if abs(speed - 1.0) > 0.001:
        progress("视频变速", 0.01)
        speed_file = work_dir / "speed.mp4"
        change_speed(video, speed, speed_file, cancel)
        video = str(speed_file)
        log(f"已按 {speed:g}x 变速，后续剪辑与识别基于变速后的视频")
    stem = orig_stem

    # 1. 探测
    progress("分析视频", 0.02)
    info = probe(video)
    if not info["has_audio"]:
        raise RuntimeError("这个视频没有音轨，无法识别口播。")
    dur = info["duration"]
    log(f"视频：{Path(video).name}  时长 {dur:.1f}s  {info['width']}x{info['height']}  {info['fps']}fps")
    encoder = detect_encoder()
    hw = {"h264_amf": "AMD 核显硬件编码", "h264_nvenc": "NVIDIA 硬件编码", "libx264": "CPU 编码"}[encoder]
    log(f"编码器：{hw}")

    # 2. 抽取音频 + 静音分析
    wav = work_dir / "audio16k.wav"
    extract_audio_16k(video, wav, cancel)
    progress("分析停顿", 0.05)
    if settings["enable_jumpcut"]:
        from .silence import effective_noise_db
        noise_db, speech_level = effective_noise_db(str(wav), settings["noise_db"])
        if noise_db < settings["noise_db"] - 0.5:
            log(f"这段录音偏轻（说话电平 {speech_level:.0f}dB），静音阈值自动从 {settings['noise_db']}dB 调到 {noise_db:.0f}dB，避免把人声当静音剪掉")
        silences = detect_silence(str(wav), noise_db, settings["min_pause"])
        plan = plan_cuts(silences, dur, settings["min_pause"], settings["keep_pad"])
        if plan.total_after < dur * 0.35 and dur > 10:
            log(f"⚠ 跳剪会去掉 {dur - plan.total_after:.0f}s（{(dur - plan.total_after) / dur:.0%}），"
                f"已改为只剪超过 1.5s 的长停顿，防止误删")
            long_sil = [(s, e) for s, e in silences if e - s >= 1.5]
            plan = plan_cuts(long_sil, dur, 1.5, settings["keep_pad"])
    else:
        plan = CutPlan(keeps=[(0.0, dur)], cuts=[], total_before=dur, total_after=dur)
    cut_total = dur - plan.total_after
    log(f"检测到 {len(plan.cuts)} 处停顿/静音，预计剪掉 {cut_total:.1f}s，成片约 {plan.total_after:.1f}s")

    # 3. 语音识别（云端豆包或本地 faster-whisper）
    progress("语音识别（首次运行需下载模型）", 0.08)
    extra = split_keywords(settings["extra_keywords"])
    asr_mode = settings.get("asr_mode", "local")
    skip_fillers = False
    if asr_mode == "cloud":
        try:
            from .cloud_asr import transcribe_cloud
            tr, cloud_usage = transcribe_cloud(
                wav, dur, cancel, on_log=lambda m: log(m),
                model=settings.get("cloud_asr_model"),
            )
            skip_fillers = True
            log(f"云端识别完成：{len(tr.words)} 个片段，模型 {tr.model}")
            try:
                tr.words = align_with_local_audio(
                    wav, dur, cancel, tr.words, guide_size="base", on_log=log,
                    progress=lambda r: progress("校准云端时间轴", 0.08 + 0.20 * r),
                )
            except Exception as align_error:  # noqa: BLE001
                log(f"⚠ 云端时间校准失败，保留云端原始时间戳：{align_error}")
            in_audio = cloud_usage.get("input_audio_tokens", 0)
            in_text = cloud_usage.get("input_text_tokens",
                                     max(0, cloud_usage.get("input_tokens", 0) - in_audio))
            out_tok = cloud_usage.get("output_tokens", 0)
            # 方舟公开价：音频输入 45 元/M、文本输入 3 元/M、输出 15 元/M
            cost = (in_audio * 45 + in_text * 3 + out_tok * 15) / 1e6
            log(f"云端 tokens：音频输入 {in_audio} + 文本 {in_text}，输出 {out_tok}，约 ¥{cost:.4f}")
        except Exception as e:  # noqa
            log(f"⚠ 云端识别失败：{e}，自动回退本地识别")
            asr_mode = "local"
    if asr_mode == "flash":
        try:
            from .cloud_asr import transcribe_speech
            tr = transcribe_speech(
                wav, dur, cancel,
                variant=settings.get("speech_variant", "turbo"),
                on_log=lambda m: log(m),
            )
            skip_fillers = True
            log(f"语音识别完成：{len(tr.words)} 个词，模型 {tr.model}")
        except Exception as e:  # noqa
            log(f"⚠ 云端识别失败：{e}，自动回退本地识别")
            asr_mode = "local"
    if asr_mode == "local":
        # 把主题、关键词、图片文件名里的词作为热词，提高专有名词准确率
        hot = list(extra)
        if settings.get("video_topic", "").strip():
            hot += split_keywords(settings["video_topic"]) or [settings["video_topic"].strip()]
        for img in images[:20]:
            hot += [t for t in _filename_tokens(img) if len(t) >= 2][:3]
        tr = transcribe(wav, settings["model_size"], dur, cancel,
                        lambda r: progress("语音识别", 0.08 + 0.32 * r), hot_words=hot)
        log(f"识别完成：{len(tr.words)} 个词，模型 {tr.model}")

    # 3b. 语气词处理：不上字幕；扎堆的连画面一起剪掉（云端已在文本中剔除语气词，跳过）
    if skip_fillers:
        kept_words, fillers, clusters = tr.words, [], []
    elif settings.get("remove_fillers", True):
        boundaries = [b for s, e in plan.cuts for b in (s, e)]
        kept_words, fillers = split_fillers(tr.words, boundaries)
    else:
        kept_words, fillers = tr.words, []
    if not skip_fillers:
        clusters = filler_clusters(fillers) if (settings.get("cut_filler_clusters", True) and fillers) else []
        if fillers:
            log(f"已从字幕去掉 {len(fillers)} 个语气词（嗯/啊/呃等）")
        if clusters:
            plan = plan_from_cuts(list(plan.cuts) + clusters, dur)
            log(f"语气词扎堆 {len(clusters)} 处，已连画面一起剪掉 {sum(e - s for s, e in clusters):.1f}s")

    # 4. 时间戳映射到剪辑后时间轴
    final_words: list[Word] = []
    for w in kept_words:
        s, e = plan.remap(w.start), plan.remap(w.end)
        if e - s < 0.02:
            continue
        final_words.append(Word(start=s, end=e, text=w.text))
    if not final_words:
        raise RuntimeError("识别结果为空，无法生成字幕。")

    # 5. 字幕与关键词
    progress("生成字幕", 0.41)
    # 画布尺寸（先算，字幕每行字数取决于可用宽度）
    canvas_mode = settings.get("canvas_mode", "keep")
    if canvas_mode not in ("keep", "vertical", "landscape"):
        canvas_mode = "keep"
    tier = settings.get("resolution", "1080p")
    src_w, src_h = info["width"], info["height"]
    out_w, out_h = target_dimensions(src_w, src_h, canvas_mode, tier)
    if (out_w, out_h) != (src_w, src_h):
        log(f"输出分辨率：{out_w}x{out_h}（{tier}，源 {src_w}x{src_h}）")
    font_px = max(24, round(settings["font_size"] * min(out_w, out_h) / 1080))
    max_chars = max(6, min(16, int(out_w * 0.9) // font_px))
    if settings.get("subtitle_style") == "netfeel":
        max_chars = min(max_chars, 9)   # 网感模板单行 5~8 字，短句快切才跟得上口播

    cues: list[Cue] = build_cues(final_words, max_chars=max_chars)
    keywords = extract_keywords(tr.text) if settings["highlight_keywords"] else []
    extra = split_keywords(settings["extra_keywords"])

    # 5b. 大模型上下文纠错（可选）
    llm_usage = {"prompt_tokens": 0, "completion_tokens": 0}
    use_llm = bool(settings.get("enable_llm")) and llm.is_configured()
    if settings.get("enable_llm") and not llm.is_configured():
        log("⚠ 未配置大模型 API Key，已跳过大模型增强（本地逻辑照常运行）")
    if use_llm and settings["highlight_keywords"]:
        try:
            selected, usage = llm.extract_keywords(tr.text, settings.get("video_topic", ""), keywords)
            for k in llm_usage:
                llm_usage[k] += usage.get(k, 0)
            if selected:
                keywords = selected
                log(f"大模型精选 {len(keywords)} 个主题高亮词（已校验均来自原字幕）")
        except Exception as e:  # noqa
            log(f"⚠ 大模型关键词筛选失败，使用本地关键词：{e}")
    if use_llm and settings.get("llm_correct_subtitles"):
        progress("大模型纠正字幕", 0.42)
        try:
            fixed, usage = llm.correct_lines([c.plain for c in cues], settings.get("video_topic", ""),
                                             list(dict.fromkeys(extra + keywords)))
            for k in llm_usage:
                llm_usage[k] += usage.get(k, 0)
            changed = sum(1 for c, f in zip(cues, fixed) if c.plain != f)
            llm.apply_correction(cues, fixed)
            log(f"大模型纠正了 {changed}/{len(cues)} 条字幕")
        except Exception as e:  # noqa
            log(f"⚠ 大模型纠错失败，保留原始字幕：{e}")

    # 5c. 兜底：无论是否经过大模型，超长条一律重新拆短（大模型可能把长句/重复内容带回来）
    cues = enforce_caps(cues, max_chars=max_chars)

    mark_highlights(cues, keywords, extra, settings["max_highlight_per_line"])
    hl_cues = sum(1 for c in cues if c.hl)
    log(f"字幕 {len(cues)} 条，高亮关键词 {len(set(extra) | set(keywords))} 个，覆盖 {hl_cues} 条字幕")

    # 5d. 双语字幕（网感风格）：中文大字 + 下方英文小字
    bilingual = bool(settings.get("subtitle_bilingual")) and bool(settings["enable_subtitles"])
    if bilingual:
        if not llm.is_configured():
            log("⚠ 双语字幕需要大模型翻译，当前未配置 API Key，本次只出中文字幕")
            bilingual = False
        else:
            progress("翻译英文字幕", 0.43)
            try:
                n_en, usage = translate.attach(cues, settings.get("video_topic", ""))
                for k in llm_usage:
                    llm_usage[k] += usage.get(k, 0)
                log(f"英文字幕已生成 {n_en}/{len(cues)} 条（每条一句，小字排在中文下方）")
            except Exception as e:  # noqa: BLE001
                log(f"⚠ 英文字幕生成失败，本次只出中文字幕：{e}")
                bilingual = False

    # 5d. 发布话题推荐
    topics: list[str] = []
    topic_source = ""
    publish_topic_line = ""
    if settings.get("enable_topic_recommend", True):
        topics, topic_source = recommend_topics(
            tr.text, settings.get("video_topic", ""), list(dict.fromkeys(keywords + extra)),
            use_llm=use_llm, limit=int(settings.get("topic_count", 8)),
        )
        publish_topic_line = topic_line(topics)
        source_label = "大模型" if topic_source == "llm" else "本地规则"
        log(f"已生成 {len(topics)} 个发布话题（{source_label}）：{publish_topic_line}")

    # 6. 配图
    placements = []
    if settings["enable_images"] and images:
        llm_hints = {}
        if use_llm and settings.get("llm_place_images"):
            progress("大模型分析配图位置", 0.44)
            try:
                llm_hints, usage = llm.plan_images_llm([Path(p).name for p in images], [c.plain for c in cues],
                                                       settings.get("video_topic", ""))
                for k in llm_usage:
                    llm_usage[k] += usage.get(k, 0)
                for name, h in llm_hints.items():
                    where = f"第{h['cue_index'] + 1}句" if h["cue_index"] >= 0 else "无对应台词"
                    log(f"  · 大模型：{name} → 关键词 {h['keywords']}，建议 {where}" + (f"（{h['reason']}）" if h["reason"] else ""))
            except Exception as e:  # noqa
                log(f"⚠ 大模型配图分析失败，改用本地匹配：{e}")
        if llm_usage["prompt_tokens"] or llm_usage["completion_tokens"]:
            cost = (llm_usage["prompt_tokens"] * 0.3 + llm_usage["completion_tokens"] * 0.6) / 1e6
            log(f"大模型消耗：输入 {llm_usage['prompt_tokens']} + 输出 {llm_usage['completion_tokens']} tokens，约 ¥{cost:.4f}")
        repeat_map = {p: settings.get("image_repeat", "first") for p in images}
        repeat_map.update(settings.get("image_repeat_overrides") or {})
        placements = plan_images(images, cues, plan.total_after,
                                 image_duration=settings["image_duration"],
                                 min_gap=settings["image_min_gap"],
                                 start_offset=settings["image_start_offset"],
                                 smart_match=settings["smart_image_match"],
                                 llm_hints=llm_hints, repeat_map=repeat_map)
        used = len(placements)
        log(f"配图 {used}/{len(images)} 张已安排位置" + ("，其余因时长不足跳过" if used < len(images) else ""))
        for p in placements:
            log(f"  · {Path(p.image).name} → {p.start:.1f}s~{p.end:.1f}s（{p.reason}）")

    # 6b. 发布前风险词检测：配图语义匹配完成后再打码，避免影响前面的匹配
    sensitive_hits = []
    sensitive_rules = load_rules()
    if settings.get("enable_sensitive_check", True):
        sensitive_hits = mask_cues(cues, sensitive_rules)
        if sensitive_hits:
            log(f"检测到 {len(sensitive_hits)} 处风险词，已在字幕中打 *")
            for hit in sensitive_hits:
                log(f"  · 第{hit.cue_index}条 {hit.word}：{hit.reason}")
        else:
            log("风险词检测通过，未发现本地词库中的词")

    # 7. 字幕文件
    if canvas_mode == "vertical" and src_w >= src_h:
        log("横屏视频 → 竖屏 9:16（上下模糊背景，主体完整）")
    elif canvas_mode == "landscape" and src_h > src_w:
        log("竖屏视频 → 横屏 16:9（左右模糊背景，主体完整）")

    ass_path = work_dir / "subs.ass"
    srt_path = work_dir / "subs.srt"
    font_family, _font_dir = style_mod.resolve(settings.get("subtitle_font") or "")
    fonts_sub = style_mod.stage_font(settings.get("subtitle_font") or "", work_dir / "fonts")
    # ffmpeg 以 work_dir 为工作目录渲染，这里只能写相对目录（绝对路径里的冒号会被当成滤镜分隔符）
    ass_arg = "subs.ass:fontsdir=fonts" if fonts_sub else "subs.ass"
    if settings["enable_subtitles"] and settings.get("subtitle_style") == "netfeel":
        log(f"字幕风格：网感（字体 {font_family}，字号 {settings['font_size']}，"
            f"位置距底 {settings['subtitle_position']}%{('，双语英文' if bilingual else '')}）")
    ass_text = (to_ass(cues, out_w, out_h, settings["font_size"], settings["subtitle_position"],
                       settings["highlight_scale"], font=font_family,
                       bold=bool(settings.get("subtitle_bold")),
                       outline_scale=float(settings.get("subtitle_outline", 3.0)),
                       spacing=float(settings.get("subtitle_spacing", 0.0)),
                       bilingual=bilingual,
                       en_font_size=int(settings.get("bilingual_font_size", 40)),
                       en_font=str(settings.get("bilingual_font") or ""))
                if settings["enable_subtitles"] else None)
    if ass_text:
        ass_path.write_text(ass_text, encoding="utf-8")
    srt_path.write_text(to_srt(cues), encoding="utf-8")

    # 7b. 背景音乐（可选）：铺满整片、循环、淡入淡出，音量与人声闪避都在同一次渲染里完成
    bgm_path = str(settings.get("bgm_path") or "").strip()
    bgm_index: int | None = None
    bgm_meta: dict = {}
    bgm_start = 0.0
    if settings.get("enable_bgm") and bgm_path:
        if not Path(bgm_path).exists():
            log(f"⚠ 找不到背景音乐文件，已跳过配乐：{bgm_path}")
        else:
            bgm_dur = music_duration(bgm_path)
            bgm_start = max(0.0, float(settings.get("bgm_start", 0.0) or 0.0))
            if bgm_dur and bgm_start >= bgm_dur - 1:
                bgm_start = 0.0
            bgm_index = 1 + len(placements)
            bgm_meta = {
                "path": bgm_path, "name": Path(bgm_path).name,
                "duration": round(bgm_dur, 1), "music_start": round(bgm_start, 2),
                "music_volume_db": float(settings.get("bgm_volume_db", -8.0)),
                "voice_volume_db": float(settings.get("voice_volume_db", 0.0)),
                "ducking": bool(settings.get("bgm_ducking", True)),
                "fade": float(settings.get("bgm_fade", 1.5)),
                "looped": bool(bgm_dur and bgm_dur < plan.total_after),
                "attribution": attribution(bgm_path),
            }
            log(f"背景音乐：{Path(bgm_path).name}（{bgm_dur:.0f}s，音乐 {bgm_meta['music_volume_db']:+.1f}dB，"
                f"人声 {bgm_meta['voice_volume_db']:+.1f}dB，闪避 {'开' if bgm_meta['ducking'] else '关'}"
                f"{'，循环铺满' if bgm_meta['looped'] else ''}）")
    elif settings.get("enable_bgm"):
        log("未选择背景音乐，本次只保留人声")

    # 8. 单次渲染
    fps = max(24, min(60, round(info["fps"])))
    f, vlabel = build_filter_graph(plan.keeps, placements, out_w, out_h, fps, canvas_mode, src_w, src_h,
                                   settings["image_mode"], settings["enable_loudnorm"],
                                   ass_arg if ass_text else None, len(placements),
                                   audio={
                                       "total": plan.total_after,
                                       "voice_db": float(settings.get("voice_volume_db", 0.0)),
                                       "bgm_index": bgm_index,
                                       "music_db": float(settings.get("bgm_volume_db", -8.0)),
                                       "ducking": bool(settings.get("bgm_ducking", True)),
                                       "fade": float(settings.get("bgm_fade", 1.5)),
                                       "music_start": bgm_start,
                                   },
                                   jump_zoom=float(settings.get("jump_zoom", 0.0) or 0.0))
    args: list[str] = ["-i", video]
    for p in placements:
        d = p.end - p.start + 0.5
        args += ["-loop", "1", "-framerate", str(fps), "-t", f"{d:.3f}", "-i", p.image]
    if bgm_index is not None:
        args += ["-stream_loop", "-1", "-t", f"{plan.total_after:.3f}", "-i", bgm_path]
    args += ["-filter_complex", ";".join(f), "-map", f"[{vlabel}]", "-map", "[aout]",
             *encoder_args(encoder, tier), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
             "-movflags", "+faststart", "final.tmp.mp4"]
    progress("渲染成片", 0.45)
    render_t = time.time()
    run_ffmpeg(args, cwd=work_dir, cancel=cancel, total_duration=plan.total_after,
               on_progress=lambda r: progress("渲染成片", 0.45 + 0.5 * r))
    final_path = out_dir / f"{stem}_成片.mp4"
    shutil.move(str(work_dir / "final.tmp.mp4"), final_path)
    log(f"渲染完成，用时 {time.time() - render_t:.0f}s")

    # 9. 封面
    progress("生成封面", 0.96)
    title = settings["cover_title"].strip()
    cover_subtitle = settings["cover_subtitle"]
    # 封面标题留空时，按「文案技能」文件让大模型写封面文案；失败回退本地金句规则
    if not title and settings.get("enable_llm", True) and llm.is_configured():
        try:
            cc = copygen.generate_cover_copy(tr.text, settings.get("video_topic", ""), keywords)
            if cc.get("title"):
                title = cc["title"]
                if not cover_subtitle.strip():
                    cover_subtitle = cc.get("subtitle", "")
                log("封面文案由大模型按「文案技能」生成")
        except Exception:
            pass
    if not title:
        ranked = sorted(cues, key=lambda c: (-len(c.hl), cues.index(c)))
        title = next((c.plain for c in ranked if 6 <= len(c.plain) <= 18), cues[0].plain)
        title = title[:18]
    cover_time: float | None = None
    if settings["cover_time"].strip():
        try:
            cover_time = float(settings["cover_time"])
        except ValueError:
            cover_time = None
    if cover_time is None:
        busy = [(p.start, p.end) for p in placements]
        for c in sorted(cues, key=lambda c: (-len(c.hl), cues.index(c))):
            mid = (c.start + c.end) / 2
            if not any(s - 0.3 <= mid <= e + 0.3 for s, e in busy):
                cover_time = mid
                break
        if cover_time is None:
            cover_time = min(1.0, plan.total_after / 2)
    # 从原片取封面帧（避免带上已烧录的字幕）。
    # 多段混剪时成片画布是统一后的（横竖混排会带模糊边），封面改从对应的那一段原始素材取帧，
    # 主体才够大；时间换算：成片时间 → 变速前（合并时间轴）→ 落在第几段、段内时间。
    src_t = plan.unmap(cover_time) * speed
    cover_src, cover_src_t = Path(paths[0]), src_t
    if len(paths) > 1:
        acc = 0.0
        for p in paths:
            seg_dur = probe(p)["duration"]
            if src_t < acc + seg_dur or p == paths[-1]:
                cover_src, cover_src_t = Path(p), max(0.0, src_t - acc)
                break
            acc += seg_dur
    frame = cover_mod.extract_frame(cover_src, cover_src_t, work_dir / "frame.jpg")
    # 底图存进成片文件夹：之后在发布页签改标题重新生成封面时，不用重跑剪辑
    shutil.copy2(frame, out_dir / "封面底图.jpg")
    cover_kw = list(dict.fromkeys(extra + keywords))
    if settings.get("enable_sensitive_check", True):
        title, cover_subtitle, cover_hits = mask_cover_text(
            title, cover_subtitle, sensitive_rules,
        )
        if cover_hits:
            log("封面文字检测到风险词，已打 *")
    # 同时出竖屏、横屏两张通用封面；比例不一致时用模糊背景垫底，主体完整不裁切。
    # 封面横竖与视频画布比例（canvas_mode）是两个概念：封面永远横竖各一张，
    # 封面.jpg 固定指向竖屏版（口播主发布形态），不随画布比例变化。
    cover_path = out_dir / "封面.jpg"
    cover_v = out_dir / "封面_竖屏.jpg"
    cover_h = out_dir / "封面_横屏.jpg"
    cover_mod.make_cover(frame, cover_v, title, cover_subtitle, cover_kw, vertical=True)
    cover_mod.make_cover(frame, cover_h, title, cover_subtitle, cover_kw, vertical=False)
    shutil.copy2(cover_v, cover_path)
    # 勾选了哪个平台，就再出该平台发布页要的横、竖两张封面（比例按平台规格，与画布无关）
    pub_codes = [c for c in (settings.get("publish_platforms") or []) if c in copygen.PLATFORM_CODES]
    platform_covers = copygen.render_platform_covers(
        frame, out_dir, title, cover_subtitle, cover_kw, pub_codes, cover_v, cover_h)
    if platform_covers:
        names = "、".join(m["name"] for m in copygen.PLATFORMS if m["code"] in platform_covers)
        log(f"已按勾选平台生成横竖封面：{names}")

    # 10. 收尾
    shutil.copy2(srt_path, out_dir / "字幕.srt")
    if ass_text:
        shutil.copy2(ass_path, out_dir / "字幕.ass")
    report = {
        "video": video, "videos": paths, "images": images, "settings": settings,
        "source": info, "encoder": encoder,
        "cuts": [{"start": round(s, 2), "end": round(e, 2)} for s, e in plan.cuts],
        "duration_before": round(dur, 2), "duration_after": round(plan.total_after, 2),
        "keywords": keywords, "extra_keywords": extra,
        "placements": [asdict(p) for p in placements],
        "cues": [{"start": round(c.start, 2), "end": round(c.end, 2), "text": c.text,
                  "en": c.en, "hl": c.hl} for c in cues],
        "sensitive_file": str(SENSITIVE_FILE),
        "sensitive_hits": hits_to_dict(sensitive_hits),
        "topics": topics,
        "topic_source": topic_source,
        "topic_line": publish_topic_line,
        "bgm": bgm_meta if bgm_meta else None,
        "subtitle_style": {
            "preset": settings.get("subtitle_style", "classic"),
            "font": font_family, "size": settings["font_size"],
            "position_pct": settings["subtitle_position"],
            "bold": bool(settings.get("subtitle_bold")),
            "outline": float(settings.get("subtitle_outline", 3.0)),
            "bilingual": bilingual, "en_size": int(settings.get("bilingual_font_size", 40)),
        },
        "cover_time": round(cover_time, 2), "elapsed_sec": round(time.time() - t0, 1),
        "cover_title": title, "cover_subtitle": cover_subtitle,
        "platform_covers": platform_covers,
    }
    report_path = out_dir / "剪辑报告.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    wav.unlink(missing_ok=True)
    progress("完成", 1.0)
    return JobResult(output_dir=out_dir, video=final_path, cover=cover_path,
                     cover_vertical=cover_v, cover_horizontal=cover_h,
                     cover_title=title, cover_subtitle=cover_subtitle,
                     srt=out_dir / "字幕.srt",
                     ass=(out_dir / "字幕.ass") if ass_text else None, report=report_path,
                     platform_covers=platform_covers,
                     sensitive_hits=hits_to_dict(sensitive_hits), topics=topics,
                     topic_source=topic_source, topic_line=publish_topic_line,
                     bgm=(bgm_meta or None),
                     summary={"before": round(dur, 1), "after": round(plan.total_after, 1),
                              "cuts": len(plan.cuts), "images": len(placements), "cues": len(cues),
                              "elapsed": round(time.time() - t0), "encoder": hw})



