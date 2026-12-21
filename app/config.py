"""全局配置与路径定义。"""
from __future__ import annotations

import json
import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = APP_DIR / "web"
OUTPUT_DIR = APP_DIR / "output"
UPLOAD_DIR = APP_DIR / "uploads"
MODEL_DIR = APP_DIR / "models"
WORK_DIR = APP_DIR / "work"
DATA_DIR = APP_DIR / "data"
MUSIC_DIR = APP_DIR / "music"
DEFAULT_SETTINGS_FILE = APP_DIR / "config.defaults.json"

for _d in (OUTPUT_DIR, UPLOAD_DIR, MODEL_DIR, WORK_DIR, DATA_DIR, MUSIC_DIR):
    _d.mkdir(parents=True, exist_ok=True)

HOST = "127.0.0.1"
PORT = int(os.environ.get("AUTOCUT_PORT", "7860"))

# HuggingFace 在国内直连不稳定，默认走镜像；用户已设置则尊重用户设置。
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

FONT_REGULAR = r"C:\Windows\Fonts\msyh.ttc"
FONT_BOLD = r"C:\Windows\Fonts\msyhbd.ttc"
FONT_FALLBACK = r"C:\Windows\Fonts\simhei.ttf"


BUILTIN_SETTINGS = {
    # 跳剪
    "enable_jumpcut": True,
    "noise_db": -35,          # 低于此音量视为静音
    "min_pause": 0.45,        # 停顿超过该时长才剪
    "keep_pad": 0.18,         # 剪掉停顿时两端各保留的缓冲
    # 字幕
    "enable_subtitles": True,
    "highlight_keywords": True,
    "max_highlight_per_line": 2,
    "extra_keywords": "",     # 用户手动指定必高亮的词，逗号分隔
    "font_size": 60,          # 针对 1080 高度；按分辨率自动缩放
    "subtitle_position": 9,   # 字幕距底部的高度（占画面高度百分比）
    "highlight_scale": 112,   # 高亮词放大百分比
    "subtitle_style": "classic",   # classic（原样式）| netfeel（大字双语，参考开拍网感模板）
    "subtitle_font": "Microsoft YaHei",  # 字体家族名，见 app/style.py 的可选清单
    "subtitle_bold": False,        # 加粗
    "subtitle_outline": 3.0,       # 黑色描边粗细（1080 基准像素）
    "subtitle_spacing": 0.0,       # 汉字字间距（1080 基准像素，网感模板会拉开一点）
    "subtitle_bilingual": False,   # 中文字幕下方加一行英文小字幕（需配置大模型）
    "bilingual_font_size": 40,     # 英文字幕字号（1080 基准）
    "bilingual_font": "",          # 英文字幕字体（留空=跟中文同款）
    "remove_fillers": True,   # 语气词（嗯/啊/呃）不上字幕
    "cut_filler_clusters": True,  # 语气词扎堆处连画面一起剪掉
    # 配图
    "enable_images": True,
    "image_mode": "fit",          # fit（完整展示+模糊背景）| card（居中卡片）
    "smart_image_match": True,    # 文件名匹配失败时，用图片文字识别去对台词
    "image_duration": 4.0,
    "image_min_gap": 6.0,
    "image_start_offset": 3.0,
    "image_repeat": "first",      # first：只在首次提到时展示 | every：每次提到都展示
    "image_repeat_overrides": {},  # 单张图片的覆盖：{图片路径: "first"|"every"}
    # 大模型增强（需在界面填写 API Key）
    "enable_llm": False,
    "llm_correct_subtitles": True,
    "llm_place_images": True,
    "video_topic": "",            # 视频主题 / 专有名词，帮助识别与纠错
    # 画面与声音
    "canvas_mode": "keep",        # keep | vertical | landscape
    "playback_speed": 1.0,        # 0.1~3.0，滑块 0.1 一档；先变速再剪辑识别
    "jump_zoom": 0.0,             # 跳剪处交替放大的百分比（网感模板常见的“推一下”），0=关闭
    "resolution": "1080p",        # 1080p | 2k | 4k（按长边/竖屏短边档位缩放）
    "enable_loudnorm": True,
    # 背景音乐
    "enable_bgm": False,
    "bgm_path": "",            # 本次任务选用的音乐文件（来源：上传 / 音乐库 / 联网下载）
    "bgm_volume_db": -8.0,    # 背景音乐相对人声的增益
    "voice_volume_db": 0.0,    # 人声增益（响度统一之后再叠加）
    "bgm_ducking": True,       # 说话时音乐自动压低
    "bgm_fade": 1.5,           # 片头淡入 / 片尾淡出秒数
    "bgm_start": 0.0,          # 从音乐的哪一秒开始用
    # 识别模型
    "asr_mode": "local",          # local | flash（豆包语音专用 ASR）| cloud（方舟大模型）
    "model_size": "medium",       # base | small | medium | large-v3
    "speech_variant": "turbo",    # flash 路径：turbo（极速版，同步）| idle（闲时版，异步）
    "cloud_asr_model": "doubao-seed-2-2-turbo-261215",  # cloud 路径的方舟模型
    # 封面
    "cover_title": "",
    "cover_subtitle": "",
    "cover_time": "",             # 留空自动选取
    # 发布辅助
    "enable_sensitive_check": True,
    "enable_topic_recommend": True,
    "topic_count": 8,
    # 发布文案（剪辑前勾选平台，剪辑完成后自动生成各平台标题/简介/话题）
    "publish_platforms": ["dy"],
}


def _coerce_setting(key: str, value):
    expected = BUILTIN_SETTINGS[key]
    if isinstance(expected, bool):
        return value if isinstance(value, bool) else None
    if isinstance(expected, (int, float)):
        if isinstance(value, bool):
            return None
        # 允许手改 JSON 时写成数字字符串（如 "10" / "0.45"），统一转成字段原生类型
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip()):
            try:
                return type(expected)(value)
            except (TypeError, ValueError):
                return None
        return None
    if isinstance(expected, dict):
        return value if isinstance(value, dict) else None
    if isinstance(expected, list):
        return value if isinstance(value, list) else None
    if isinstance(expected, str):
        return value if isinstance(value, str) else None
    return None


def load_default_settings() -> dict:
    settings = dict(BUILTIN_SETTINGS)
    if not DEFAULT_SETTINGS_FILE.exists():
        return settings
    try:
        raw = json.loads(DEFAULT_SETTINGS_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return settings
        for key, value in raw.items():
            if key not in BUILTIN_SETTINGS:
                continue
            coerced = _coerce_setting(key, value)
            if coerced is not None:
                settings[key] = coerced
    except Exception:
        pass
    return settings


def save_default_settings(settings: dict) -> dict:
    output = {}
    for key, fallback in BUILTIN_SETTINGS.items():
        value = settings.get(key, fallback)
        coerced = _coerce_setting(key, value)
        output[key] = fallback if coerced is None else coerced
    DEFAULT_SETTINGS_FILE.write_text(
        json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    return output


DEFAULT_SETTINGS = load_default_settings()




