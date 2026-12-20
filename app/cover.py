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
    img = img.convert("RGB")
    scale = max(w / img.width, h / img.height)
    img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    left = (img.width - w) // 2
    top = (img.height - h) // 2
    return img.crop((left, top, left + w, top + h))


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
               keywords: list[str], fill, highlight, line_gap: int, stroke_width: int) -> int:
    """逐字绘制，命中关键词的字用高亮色；黑色描边保证在复杂背景上清晰。"""
    for line in lines:
        hit = _highlight_set(line, keywords)
        cx = x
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
    mask = _gradient((W, H), vertical, strong=200 if vertical else 185)
    dark = Image.new("RGB", (W, H), (0, 0, 0))
    base = Image.composite(dark, base, mask)
    draw = ImageDraw.Draw(base)

    title_font = _font(round((96 if vertical else 104) * s))
    sub_font = _font(round((44 if vertical else 46) * s), bold=False)
    line_gap = round(14 * s)
    if vertical:
        text_x, max_w = round(80 * s), W - round(160 * s)
    else:
        text_x, max_w = round(110 * s), int(W * 0.52)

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
    else:
        text_y = (H - total_h) // 2 - round(20 * s)
    # 标题左侧装饰条
    bar_w = round(14 * s)
    draw.rounded_rectangle((text_x - round(36 * s), text_y + round(8 * s),
                           text_x - round(36 * s) + bar_w, text_y + total_h - round(14 * s)),
                           radius=max(4, round(6 * s)), fill=YELLOW)
    title_stroke = max(2, round(7 * s))
    sub_stroke = max(2, round(4 * s))
    # 黄字黑边在手机缩略图上更醒目；关键词用白字黑边区分。
    bottom = _draw_rich(draw, lines, text_x, text_y, title_font, keywords, YELLOW, WHITE,
                        line_gap, title_stroke)
    if sub_lines:
        y = bottom + round(30 * s)
        for line in sub_lines:
            draw.text(
                (text_x, y), line, font=sub_font, fill=WHITE,
                stroke_width=sub_stroke, stroke_fill=(0, 0, 0),
            )
            y += sub_font.size + round(10 * s)
    out.parent.mkdir(parents=True, exist_ok=True)
    base.save(out, quality=92)
    return out
