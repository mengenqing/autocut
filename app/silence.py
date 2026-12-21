"""静音检测与跳剪区间计算。"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass

from .ffmpeg_utils import CancelToken, FFmpegError, run_ffmpeg

_sd_start = re.compile(r"silence_start:\s*([-\d.]+)")
_sd_end = re.compile(r"silence_end:\s*([-\d.]+)")
# astats 在整窗无声时输出 RMS_level=-inf，正则必须认 inf，否则只会匹配到孤零零的 "-"
_rms = re.compile(r"RMS_level=(-?inf|-?\d+(?:\.\d+)?)", re.I)


def _rms_value(token: str) -> float:
    """把 astats 的数值文本转成浮点；-inf / inf / 异常值一律按“不是有效人声电平”处理。"""
    try:
        return float(token)
    except ValueError:
        return float("-inf") if token.lstrip().startswith("-") else float("inf")


@dataclass
class CutPlan:
    keeps: list[tuple[float, float]]     # 保留区间（原始时间轴）
    cuts: list[tuple[float, float]]      # 被剪掉区间
    total_before: float
    total_after: float

    def remap(self, t: float) -> float:
        """把原始时间戳映射到剪辑后的时间轴（落在被剪区间内的点归到下一个保留片段起点）。"""
        acc = 0.0
        for s, e in self.keeps:
            if t < s:
                return acc
            if t <= e:
                return acc + (t - s)
            acc += e - s
        return acc

    def unmap(self, t: float) -> float:
        """把剪辑后时间轴的时间戳还原到原始时间轴（用于从原片取封面帧）。"""
        acc = 0.0
        for s, e in self.keeps:
            if t <= acc + (e - s):
                return s + max(0.0, t - acc)
            acc += e - s
        return self.total_before


def speech_level_db(media: str) -> float:
    """估算人声响度：按 1 秒窗口取 RMS，取偏响的那部分（第 70 百分位）作为说话电平。"""
    try:
        err = run_ffmpeg(["-i", media, "-af",
                          "astats=metadata=1:reset=16000,ametadata=print:key=lavfi.astats.Overall.RMS_level",
                          "-f", "null", "-"], loglevel="info")
    except FFmpegError:
        return -20.0
    vals = sorted(v for v in (_rms_value(m.group(1)) for m in _rms.finditer(err)) if v > -90)
    if not vals:
        return -20.0
    return vals[int(len(vals) * 0.7)]


def effective_noise_db(media: str, noise_db: float) -> tuple[float, float]:
    """返回 (实际使用的静音阈值, 说话电平)。

    固定阈值对录音偏轻的片段会失效：说话电平只有 -36dB 的录屏，用 -32dB 做阈值会把
    整段人声都判成静音、整段剪掉，成片看起来像被加速。这里把阈值限制在“说话电平以下
    至少 10dB”，人声再轻也不会被误剪。
    """
    level = speech_level_db(media)
    return min(noise_db, level - 10.0), level


def detect_silence(media: str, noise_db: float, min_dur: float) -> list[tuple[float, float]]:
    """返回静音区间列表 [(start, end)]，单位秒。"""
    noise_db, _level = effective_noise_db(media, noise_db)
    try:
        err = run_ffmpeg(["-i", media, "-af", f"silencedetect=noise={noise_db}dB:d={min_dur}",
                          "-f", "null", "-"], loglevel="info")
    except FFmpegError as e:
        raise FFmpegError(f"静音检测失败：{e}") from e
    silences: list[tuple[float, float]] = []
    pending: float | None = None
    for line in err.splitlines():
        m = _sd_start.search(line)
        if m:
            pending = max(0.0, float(m.group(1)))
            continue
        m = _sd_end.search(line)
        if m and pending is not None:
            end = float(m.group(1))
            if end > pending:
                silences.append((pending, end))
            pending = None
    if pending is not None:
        silences.append((pending, float("inf")))
    return silences


def plan_cuts(silences: list[tuple[float, float]], duration: float,
              min_pause: float, keep_pad: float) -> CutPlan:
    """根据静音区间生成保留/剪掉区间。

    规则：
    - 开头/结尾的静音直接去掉（开头只保留 keep_pad）
    - 中间超过 min_pause 的停顿，两端各留 keep_pad，其余剪掉
    - 剪掉后过短的保留片段（<0.25s）并入相邻剪掉区间，避免闪帧
    """
    cuts: list[tuple[float, float]] = []
    for s, e in silences:
        e = min(e, duration)
        if e - s < min_pause:
            continue
        if s < 0.05:                      # 片头静音
            cuts.append((0.0, max(0.0, e - keep_pad)))
        elif e >= duration - 0.05:        # 片尾静音
            cuts.append((min(duration, s + keep_pad), duration))
        else:
            cs, ce = s + keep_pad, e - keep_pad
            if ce - cs >= 0.12:
                cuts.append((cs, ce))

    # 合并重叠/相邻区间
    cuts.sort()
    merged: list[tuple[float, float]] = []
    for s, e in cuts:
        if merged and s <= merged[-1][1] + 0.02:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))

    # 生成保留区间
    keeps: list[tuple[float, float]] = []
    cursor = 0.0
    for s, e in merged:
        if s - cursor > 0.25:
            keeps.append((cursor, s))
        cursor = max(cursor, e)
    if duration - cursor > 0.25:
        keeps.append((cursor, duration))

    # 剔除过短片段
    keeps = [k for k in keeps if k[1] - k[0] >= 0.25]
    if not keeps:
        keeps = [(0.0, duration)]

    # 重新根据保留区间反推剪掉区间，保证二者互补
    cuts_out: list[tuple[float, float]] = []
    cursor = 0.0
    for s, e in keeps:
        if s > cursor + 0.01:
            cuts_out.append((cursor, s))
        cursor = e
    if cursor < duration - 0.01:
        cuts_out.append((cursor, duration))

    total_after = sum(e - s for s, e in keeps)
    return CutPlan(keeps=keeps, cuts=cuts_out, total_before=duration, total_after=total_after)


def plan_from_cuts(cuts: list[tuple[float, float]], duration: float) -> CutPlan:
    """根据一组剪掉区间（可来自静音检测 + 语气词扎堆）生成保留区间。"""
    merged: list[tuple[float, float]] = []
    for s, e in sorted(cuts):
        if e <= s:
            continue
        s, e = max(0.0, s), min(duration, e)
        if merged and s <= merged[-1][1] + 0.02:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    keeps: list[tuple[float, float]] = []
    cursor = 0.0
    for s, e in merged:
        if s - cursor > 0.25:
            keeps.append((cursor, s))
        cursor = max(cursor, e)
    if duration - cursor > 0.25:
        keeps.append((cursor, duration))
    keeps = [k for k in keeps if k[1] - k[0] >= 0.25] or [(0.0, duration)]
    cuts_out: list[tuple[float, float]] = []
    cursor = 0.0
    for s, e in keeps:
        if s > cursor + 0.01:
            cuts_out.append((cursor, s))
        cursor = e
    if cursor < duration - 0.01:
        cuts_out.append((cursor, duration))
    return CutPlan(keeps=keeps, cuts=cuts_out, total_before=duration,
                   total_after=sum(e - s for s, e in keeps))
