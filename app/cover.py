"""封面：抽取视频帧，叠加渐变与标题文字，关键词高亮。"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .config import FONT_BOLD, FONT_FALLBACK, FONT_REGULAR

YELLOW = (255, 225, 0)
WHITE = (255, 255, 255)


def _font(size: int, bold: bool = True):
    for p in ([FONT_BOLD, FONT_FALLBACK] if bold else [FONT_REGULAR, FONT_FALLBACK]):
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def extract_frame(video: Path, t: float, out: Path) -> Path:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{max(0, t):.2f}",
         "-i", str(video), "-frames:v", "1", "-q:v", "2", str(out)],
        check=True,
    )
    return out


def _fit(img: Image.Image, w: int, h: int) -> Image.Image:
    """铺满画布。比例一致直接裁切居中；比例不一致（横竖混剪）用模糊放大版垫底，
    主体完整缩小居中，和成片的画面处理方式一致。"""
    img = img.convert("RGB")
    if abs(img.width / img.height - w / h) <= 0.02:
        scale = max(w / img.width, h / img.height)
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
        left = (img.width - w) // 2
        top = (img.height - h) // 2
        return img.crop((left, top, left + w, top + h))
    bg = _fit_blur(img, w, h)
    scale = min(w / img.width, h / img.height)
    fg = img.resize((max(2, round(img.width * scale)), max(2, round(img.height * scale))), Image.LANCZOS)
    bg.paste(fg, ((w - fg.width) // 2, (h - fg.height) // 2))
    return bg


def _fit_blur(img: Image.Image, w: int, h: int) -> Image.Image:
    """同一帧缩小、模糊、放大，作为垫底背景（与视频里的模糊背景一致）。"""
    from PIL import ImageFilter

    from PIL import ImageFilter

    small_w = max(2, w // 8)
    small_h = max(2, h // 8)
    bg = img.resize((small_w, small_h), Image.BILINEAR)
    return bg.filter(ImageFilter.GaussianBlur(6)).resize((w, h), Image.BILINEAR)


def _gradient(size: tuple[int, int], vertical: bool, strong: int = 170) -> Image.Image:
    """黑色渐变遮罩：竖屏下半部加深（标题集中在中部偏下）；横屏从左到右由深到透明。"""
    w, h = size
    mask = Image.new("L", (w if not vertical else 1, h if vertical else 1))
    px = mask.load()
    n = h if vertical else w
    for i in range(n):
        ratio = i / max(1, n - 1)
        if not vertical:
            # 前 55% 保持较深，之后线性过渡到 0
            if ratio < 0.55:
                a = strong
            else:
                a = int(strong * (1 - (ratio - 0.55) / 0.45))
        else:
            # 前 40% 透明，之后线性加深，保证中部偏下的文字有足够对比度
            if ratio < 0.4:
                a = 0
            else:
                a = int(strong * (ratio - 0.4) / 0.6)
        if vertical:
            px[0, i] = a
        else:
            px[i, 0] = a
    return mask.resize((w, h), Image.BILINEAR)


def _wrap(text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    lines: list[str] = []
    cur = ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if font.getlength(cur + ch) > max_width and cur:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return lines


def _highlight_set(line: str, keywords: list[str]) -> set[int]:
    hit: set[int] = set()
    for k in keywords:
        if len(k) < 2:
            continue
        pos = 0
        while True:
            i = line.find(k, pos)
            if i < 0:
                break
            hit.update(range(i, i + len(k)))
            pos = i + len(k)
    return hit


def _draw_rich(draw: ImageDraw.ImageDraw, lines: list[str], x: int, y: int, font,
               keywords: list[str], fill, highlight, line_gap: int, stroke_width: int,
               center_w: int | None = None) -> int:
    """逐字绘制，命中关键词的字用高亮色；黑色描边保证在复杂背景上清晰。

    center_w 给定时按该宽度逐行居中（横屏封面用），否则从 x 开始左对齐。
    """
    for line in lines:
        hit = _highlight_set(line, keywords)
        cx = (center_w - font.getlength(line)) / 2 if center_w else x
        for idx, ch in enumerate(line):
            draw.text(
                (cx, y), ch, font=font,
                fill=highlight if idx in hit else fill,
                stroke_width=stroke_width, stroke_fill=(0, 0, 0),
            )
            cx += font.getlength(ch)
        y += font.size + line_gap
    return y


def make_cover(frame: Path, out: Path, title: str, subtitle: str, keywords: list[str],
               vertical: bool, out_w: int | None = None, out_h: int | None = None) -> Path:
    if out_w and out_h:
        W, H = out_w, out_h
    elif vertical:
        W, H = 1080, 1920
    else:
        W, H = 1920, 1080
    # 字号/边距随画布短边缩放，2K/4K 封面不会显得字小
    s = min(W, H) / 1080
    base = _fit(Image.open(frame), W, H)
    if vertical:
        mask = _gradient((W, H), True, strong=200)
    else:
        # 横屏文字水平居中、放在下三分之一（人物通常在中间，避免压脸）：
        # 整幅轻压暗 + 下半部渐深
        from PIL import ImageChops
        floor = Image.new("L", (W, H), 70)
        mask = ImageChops.lighter(floor, _gradient((W, H), True, strong=200))
    dark = Image.new("RGB", (W, H), (0, 0, 0))
    base = Image.composite(dark, base, mask)
    draw = ImageDraw.Draw(base)

    title_font = _font(round((96 if vertical else 104) * s))
    sub_font = _font(round((44 if vertical else 46) * s), bold=False)
    line_gap = round(14 * s)
    if vertical:
        text_x, max_w = round(80 * s), W - round(160 * s)
    else:
        text_x, max_w = round(110 * s), int(W * 0.8)

    lines = _wrap(title.strip() or "点击查看", title_font, max_w)
    sub_lines = _wrap(subtitle.strip(), sub_font, max_w) if subtitle.strip() else []
    # 先算整个文字块（标题+副标题）的高度，再决定起始位置
    total_h = len(lines) * (title_font.size + line_gap)
    if sub_lines:
        total_h += round(30 * s) + len(sub_lines) * (sub_font.size + round(10 * s))
    if vertical:
        # 文字块中心落在画面 58% 高度处，集中显示、不再靠上
        text_y = round(H * 0.58 - total_h / 2)
        text_y = max(round(H * 0.18), min(text_y, round(H * 0.72)))
        # 标题左侧装饰条
        bar_w = round(14 * s)
        draw.rounded_rectangle((text_x - round(36 * s), text_y + round(8 * s),
                               text_x - round(36 * s) + bar_w, text_y + total_h - round(14 * s)),
                               radius=max(4, round(6 * s)), fill=YELLOW)
    else:
        # 水平居中；竖直放在下三分之一，避开画面中间的人物
        text_y = round(H * 0.66 - total_h / 2)
        text_y = max(round(H * 0.3), min(text_y, H - total_h - round(60 * s)))
    title_stroke = max(2, round(7 * s))
    sub_stroke = max(2, round(4 * s))
    # 黄字黑边在手机缩略图上更醒目；关键词用白字黑边区分。
    bottom = _draw_rich(draw, lines, text_x, text_y, title_font, keywords, YELLOW, WHITE,
                        line_gap, title_stroke, center_w=None if vertical else W)
    if sub_lines:
        y = bottom + round(30 * s)
        for line in sub_lines:
            sx = text_x if vertical else (W - sub_font.getlength(line)) / 2
            draw.text(
                (sx, y), line, font=sub_font, fill=WHITE,
                stroke_width=sub_stroke, stroke_fill=(0, 0, 0),
            )
            y += sub_font.size + round(10 * s)
    out.parent.mkdir(parents=True, exist_ok=True)
    base.save(out, quality=92)
    return out
