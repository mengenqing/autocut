"""字幕风格与字体：内置字体、系统字体清单、风格预设。

内置字体放在 assets/fonts/ 下（开源可商用），渲染时通过 ass 滤镜的 fontsdir 加载，
不依赖用户系统是否安装；系统字体（微软雅黑/黑体/楷体等）直接按家族名引用。
"""
from __future__ import annotations

import shutil
import struct
from pathlib import Path

from .config import APP_DIR

FONT_DIR = APP_DIR / "assets" / "fonts"
FONT_DIR.mkdir(parents=True, exist_ok=True)

# 内置字体：文件名 → 展示名（家族名从字体文件里读，读不到时用这里的兜底名）
BUNDLED = {
    "MaShanZheng-Regular.ttf": ("马善政毛笔楷（手写）", "Ma Shan Zheng"),
    "ZCOOLKuaiLe-Regular.ttf": ("站酷快乐体", "ZCOOL KuaiLe"),
    "ZCOOLQingKeHuangYou-Regular.ttf": ("站酷庆科黄油体", "ZCOOL QingKe HuangYou"),
    "LongCang-Regular.ttf": ("龙藏体", "Long Cang"),
}

# 系统字体：家族名 → (展示名, 文件)
SYSTEM = {
    "Microsoft YaHei": ("微软雅黑", r"C:\Windows\Fonts\msyh.ttc"),
    "SimHei": ("黑体", r"C:\Windows\Fonts\simhei.ttf"),
    "KaiTi": ("楷体", r"C:\Windows\Fonts\simkai.ttf"),
    "FangSong": ("仿宋", r"C:\Windows\Fonts\simfang.ttf"),
    "DengXian": ("等线", r"C:\Windows\Fonts\Deng.ttf"),
    "Noto Sans SC": ("思源黑体", r"C:\Windows\Fonts\NotoSansSC-VF.ttf"),
    "Noto Serif SC": ("思源宋体", r"C:\Windows\Fonts\NotoSerifSC-VF.ttf"),
}


def _name_from_ttf(path: Path, index: int = 0) -> str:
    """读取 TTF/OTF/TTC 的家族名（name 表 nameID=1），失败返回空串。"""
    try:
        data = path.read_bytes()
        off = 0
        if data[:4] == b"ttcf":
            num = struct.unpack(">I", data[8:12])[0]
            offsets = struct.unpack(f">{num}I", data[12:12 + 4 * num])
            off = offsets[min(index, num - 1)]
        num_tables = struct.unpack(">H", data[off + 4:off + 6])[0]
        name_off = None
        for i in range(num_tables):
            rec = off + 12 + 16 * i
            if data[rec:rec + 4] == b"name":
                name_off = struct.unpack(">I", data[rec + 8:rec + 12])[0]
                break
        if name_off is None:
            return ""
        count = struct.unpack(">H", data[name_off + 2:name_off + 4])[0]
        str_off = name_off + struct.unpack(">H", data[name_off + 4:name_off + 6])[0]
        best = ""
        for i in range(count):
            rec = name_off + 6 + 12 * i
            platform, encoding, language, name_id, length, offset = struct.unpack(">HHHHHH", data[rec:rec + 12])
            if name_id != 1:
                continue
            raw = data[str_off + offset:str_off + offset + length]
            try:
                text = raw.decode("utf-16-be") if platform in (0, 3) else raw.decode("latin-1")
            except Exception:
                continue
            text = text.strip()
            if not text:
                continue
            # 优先英文名（libass 在各语言环境下都能匹配上）
            if platform == 3 and language == 0x409:
                return text
            if not best:
                best = text
        return best
    except Exception:
        return ""


def list_fonts() -> list[dict]:
    """返回可选字体：[{name, family, label, source, ready}]。"""
    out: list[dict] = []
    for filename, (label, fallback) in BUNDLED.items():
        path = FONT_DIR / filename
        if not path.exists():
            continue
        family = _name_from_ttf(path) or fallback
        out.append({"name": family, "family": family, "label": label,
                    "source": "内置", "ready": True})
    for family, (label, filename) in SYSTEM.items():
        path = Path(filename)
        if path.exists():
            out.append({"name": family, "family": family, "label": label,
                        "source": "系统", "ready": True})
    return out


def resolve(name: str) -> tuple[str, Path | None]:
    """把界面选择的名字解析成 (libass 家族名, 需要随渲染加载的字体目录或 None)。"""
    name = (name or "").strip()
    for filename, (label, fallback) in BUNDLED.items():
        path = FONT_DIR / filename
        if not path.exists():
            continue
        family = _name_from_ttf(path) or fallback
        if name in (family, fallback, label, filename, path.stem):
            return family, FONT_DIR
    if name in SYSTEM and Path(SYSTEM[name][1]).exists():
        return name, None
    # 名字不认识（比如用户手改配置）时退回微软雅黑，避免整片字幕丢字
    return "Microsoft YaHei", None


def stage_font(name: str, target_dir: Path) -> str:
    """把选中的内置字体复制到渲染目录，返回可直接用于 ass 滤镜的 fontsdir 名。

    只复制用到的那一个，避免每次任务都拷贝整个字体目录；系统字体返回空串。
    """
    family, font_dir = resolve(name)
    if not font_dir:
        return ""
    for filename, (label, fallback) in BUNDLED.items():
        src = font_dir / filename
        if not src.exists():
            continue
        if family in (fallback, _name_from_ttf(src) or fallback) or name in (label, filename, src.stem):
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target_dir / filename)
            return str(target_dir)
    return ""


# 风格预设：一键套用一组参数（前端只做展示，真值以后端为准）
PRESETS = {
    "netfeel": {
        "label": "网感（大字 + 双语字幕）",
        "note": "参考开拍「网感剪辑」模板：手写粗体大字、白字黑边、关键词黄色、下方英文小字、字幕居中偏下",
        "settings": {
            "subtitle_style": "netfeel",
            "subtitle_font": "Ma Shan Zheng",
            "font_size": 105,
            "subtitle_position": 30,
            "subtitle_bold": True,
            "subtitle_outline": 7,
            "subtitle_spacing": 11,
            "subtitle_bilingual": True,
            "bilingual_font_size": 40,
            "bilingual_font": "Georgia",
            "highlight_keywords": True,
            "highlight_scale": 100,
            "jump_zoom": 3.0,
            "noise_db": -32,
            "min_pause": 0.25,
            "keep_pad": 0.08,
        },
    },
    "classic": {
        "label": "经典（底部小字幕）",
        "note": "AutoCut 原来的样式：微软雅黑、单语、贴底",
        "settings": {
            "subtitle_style": "classic",
            "subtitle_font": "Microsoft YaHei",
            "font_size": 60,
            "subtitle_position": 9,
            "subtitle_bold": False,
            "subtitle_outline": 3,
            "subtitle_spacing": 0,
            "subtitle_bilingual": False,
            "bilingual_font_size": 40,
            "bilingual_font": "",
            "highlight_keywords": True,
            "highlight_scale": 112,
            "jump_zoom": 0.0,
            "noise_db": -35,
            "min_pause": 0.45,
            "keep_pad": 0.18,
        },
    },
}

