"""语音识别：基于 faster-whisper（本地 CPU、int8），输出带时间戳的词。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

# 国内直连 HuggingFace 常超时，默认走镜像站（用户可自行用环境变量覆盖）
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

from .config import MODEL_DIR  # noqa: E402
from .ffmpeg_utils import CancelToken  # noqa: E402


@dataclass
class Word:
    start: float
    end: float
    text: str


@dataclass
class Transcript:
    words: list[Word]
    text: str
    model: str


_model_cache: dict[str, object] = {}
_t2s = None


def _simplify(s: str) -> str:
    """识别结果偶尔混入繁体，统一转为简体；顺手替换模型爱用的小字号分号。"""
    global _t2s
    s = s.replace("﹔", "，").replace("﹑", "，").replace("﹕", "：")
    if _t2s is None:
        try:
            from opencc import OpenCC
            _t2s = OpenCC("t2s").convert
        except Exception:
            _t2s = lambda x: x  # noqa
    return _t2s(s)


_MS_BASE = ("https://modelscope.cn/api/v1/models/himyworld/fasterwhisper/"
            "repo?Revision=master&FilePath=")
_MS_FILES = ("config.json", "tokenizer.json", "vocabulary.txt", "model.bin")


def _download_modelscope(size: str, local: Path) -> None:
    """从 ModelScope（国内 CDN）下载完整模型到 local 目录。"""
    import urllib.request

    local.mkdir(parents=True, exist_ok=True)
    for name in _MS_FILES:
        url = _MS_BASE + f"{size}/{name}"
        target = local / name
        try:
            with urllib.request.urlopen(url, timeout=60) as r, open(target, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
        except Exception as e:  # 清理残缺文件，交给上层决定是否退回 HF
            target.unlink(missing_ok=True)
            raise RuntimeError(f"模型 {size} 从 ModelScope 下载失败：{e}") from e


def _load_model(size: str):
    if size in _model_cache:
        return _model_cache[size]
    from faster_whisper import WhisperModel  # 延迟导入，启动更快

    local = MODEL_DIR / size
    if not (local.exists() and any(local.iterdir())):
        try:
            _download_modelscope(size, local)
        except Exception:
            local = None  # 退回 HuggingFace（含镜像）自动下载
    model_path = str(local) if local and local.exists() and any(local.iterdir()) else size
    model = WhisperModel(
        model_path,
        device="cpu",
        compute_type="int8",
        cpu_threads=max(2, min(8, os.cpu_count() or 4)),
        download_root=str(MODEL_DIR),
    )
    _model_cache[size] = model
    return model


def transcribe(
    wav: Path,
    model_size: str,
    duration: float,
    cancel: CancelToken,
    on_progress: Callable[[float], None] | None = None,
    hot_words: list[str] | None = None,
) -> Transcript:
    model = _load_model(model_size)
    prompt = "以下是一段普通话口播，请使用简体中文并加上标点符号。"
    if hot_words:
        prompt += "可能出现的相关词语：" + "，".join(hot_words[:30]) + "。"
    segments, info = model.transcribe(
        str(wav),
        language="zh",
        word_timestamps=True,
        vad_filter=True,
        # 放宽 VAD：给句首句尾留足缓冲，避免把正常说话的开头/结尾切掉造成“识别不全”
        vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 200},
        beam_size=5,
        best_of=5,
        # 模型卡壳（重复/低置信度）时自动用更高温度重试
        temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
        condition_on_previous_text=True,
        compression_ratio_threshold=2.4,
        log_prob_threshold=-1.0,
        no_speech_threshold=0.6,
        initial_prompt=prompt,
    )
    words: list[Word] = []
    texts: list[str] = []
    for seg in segments:
        cancel.check()
        if on_progress and duration > 0:
            on_progress(min(1.0, seg.end / duration))
        texts.append(_simplify(seg.text.strip()))
        for w in (seg.words or []):
            t = _simplify(w.word.strip())
            if not t:
                continue
            words.append(Word(start=max(0.0, w.start), end=max(w.start, w.end), text=t))
    if not words:
        raise RuntimeError("没有识别到任何人声，请检查视频是否有声音，或调低静音阈值。")
    return Transcript(words=words, text="".join(texts), model=model_size)
