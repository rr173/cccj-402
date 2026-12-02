"""把重放终端文本渲染成终端窗口风格的 PNG“截图”。

运行时核心演示不依赖 Pillow；本工具是证据生成器：
  python -m patrol_quota.screenshot --input evidence/return_replay.txt \
      --output evidence/return_replay.png --title "归还响应重放 · 额度不会变成 11"
中文字体优先使用项目自带 assets/fonts/wqy-microhei.ttc，ASCII 用 DejaVu Sans Mono
保证等宽对齐；Pillow 不可用时回退输出 SVG。
"""
from __future__ import annotations

import argparse
import html
import unicodedata
from pathlib import Path

from .config import FONT_CANDIDATES

PALETTE = {
    "bg": "#0b0f17",
    "window": "#111826",
    "titlebar": "#1a2333",
    "default": "#cdd9ea",
    "muted": "#8b9bb4",
    "cmd": "#7dd3fc",
    "ok": "#86efac",
    "fail": "#fca5a5",
    "warn": "#fbbf24",
    "header": "#93c5fd",
    "tag": "#c4b5fd",
    "green_dot": "#ff5f57",
    "yellow_dot": "#febc2e",
    "red_dot": "#28c840",
}


def find_cjk_font() -> Path | None:
    for p in FONT_CANDIDATES:
        if p.exists():
            return p
    return None


def is_wide(ch: str) -> bool:
    if ord(ch) < 0x2E80:
        return False
    return unicodedata.east_asian_width(ch) in ("W", "F", "A") or ord(ch) >= 0x3000


def line_color(line: str) -> str:
    s = line.strip()
    if s.startswith("$"):
        return PALETTE["cmd"]
    if "[FAIL]" in line:
        return PALETTE["fail"]
    if "buggy" in line or ("变成 11" in line and "反例" in line):
        return PALETTE["warn"]
    if s.startswith("--") or s.startswith("==") or s.startswith("结论"):
        return PALETTE["header"]
    if s.startswith("[patrol-quota]") or s.startswith("[capture]"):
        return PALETTE["tag"]
    if "[OK]" in line:
        return PALETTE["ok"]
    if "≤" in line or "8 +" in line or "8<=10" in line or "A3+B4+C1=8" in line:
        return PALETTE["ok"]
    return PALETTE["default"]


def render_svg_fallback(lines: list[str], out_png: Path, title: str) -> Path:
    out_svg = out_png.with_suffix(".svg")
    line_h = 26
    width = 1280
    height = 90 + len(lines) * line_h + 40
    tspan = []
    for i, ln in enumerate(lines):
        color = line_color(ln)
        y = 70 + i * line_h
        tspan.append(
            f'<text x="28" y="{y}" font-family="Noto Sans CJK SC, WenQuanYi Micro Hei, '
            f'DejaVu Sans Mono, monospace" font-size="17" fill="{color}" '
            f'xml:space="preserve">{html.escape(ln)}</text>'
        )
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">
<rect width="100%" height="100%" fill="{PALETTE['bg']}"/>
<rect x="0" y="0" width="{width}" height="52" fill="{PALETTE['titlebar']}"/>
<circle cx="26" cy="26" r="7" fill="{PALETTE['green_dot']}"/>
<circle cx="50" cy="26" r="7" fill="{PALETTE['yellow_dot']}"/>
<circle cx="74" cy="26" r="7" fill="{PALETTE['red_dot']}"/>
<text x="104" y="32" font-family="sans-serif" font-size="16" fill="{PALETTE['muted']}">{html.escape(title)}</text>
{chr(10).join(tspan)}
</svg>"""
    out_svg.write_text(svg, encoding="utf-8")
    return out_svg


def render_terminal_png(text: str, out_path: Path | str, title: str = "patrol-quota · 重放终端") -> Path:
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = text.splitlines()
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return render_svg_fallback(lines, out, title)

    cjk_path = find_cjk_font()
    mono_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
    mono_bold_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf")

    mono_size = 19
    mono = ImageFont.truetype(str(mono_path), mono_size) if mono_path.exists() else \
        ImageFont.load_default()
    mono_bold = ImageFont.truetype(str(mono_bold_path), mono_size) if mono_bold_path.exists() else mono

    # 让中文字号的字宽约等于 2 个等宽列
    col_w = mono.getlength("M")
    cjk_size = mono_size
    cjk = mono
    if cjk_path is not None:
        probe = ImageFont.truetype(str(cjk_path), 20, index=0)
        adv = probe.getlength("中")
        cjk_size = max(14, round(20 * (2 * col_w / adv)))
        cjk = ImageFont.truetype(str(cjk_path), cjk_size, index=0)
    title_font = ImageFont.truetype(str(cjk_path), 18, index=0) if cjk_path else mono_bold

    line_h = max(27, int(mono_size * 1.5))
    pad_x, pad_top, pad_bottom = 30, 22, 26
    title_bar_h = 54

    # 先量宽
    tmp = Image.new("RGB", (10, 10))
    d0 = ImageDraw.Draw(tmp)

    def line_width(ln: str) -> float:
        w = 0.0
        for ch in ln:
            font = cjk if is_wide(ch) else mono
            w += d0.textlength(ch, font=font)
        return w

    max_w = max([line_width(ln) for ln in lines] + [d0.textlength(title, font=title_font) + 160])
    width = int(min(1760, max(960, max_w + 2 * pad_x)))
    height = title_bar_h + pad_top + len(lines) * line_h + pad_bottom

    img = Image.new("RGB", (width, height), PALETTE["bg"])
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([0, 0, width - 1, height - 1], radius=16, fill=PALETTE["window"])
    draw.rounded_rectangle([0, 0, width - 1, title_bar_h + 16], radius=16, fill=PALETTE["titlebar"])
    draw.rectangle([0, title_bar_h - 18, width, title_bar_h + 16], fill=PALETTE["titlebar"])

    for i, color in enumerate([PALETTE["green_dot"], PALETTE["yellow_dot"], PALETTE["red_dot"]]):
        cx = 28 + i * 28
        draw.ellipse([cx - 7, title_bar_h // 2 - 7, cx + 7, title_bar_h // 2 + 7], fill=color)
    title_x = 118
    draw.text((title_x, title_bar_h // 2 - 10), title, font=title_font, fill=PALETTE["muted"])
    sub = "patrol-quota · offline quota replay"
    sub_font = ImageFont.truetype(str(mono_path), 15) if mono_path.exists() else mono
    sub_w = sub_font.getlength(sub)
    sub_x = width - 30 - sub_w
    title_w = title_font.getlength(title)
    if title_x + title_w + 28 < sub_x:  # 标题与副标题不重叠才绘制
        draw.text((sub_x, title_bar_h // 2 - 8), sub, font=sub_font, fill=PALETTE["muted"])

    y = title_bar_h + pad_top
    for ln in lines:
        color = line_color(ln)
        x = pad_x
        for ch in ln:
            wide = is_wide(ch)
            font = cjk if wide else mono
            # 标题行/命令行略加粗效果：对 ASCII 命令用 bold 字体
            if not wide and ln.lstrip().startswith("$"):
                font = mono_bold
            draw.text((x, y), ch, font=font, fill=color)
            x += draw.textlength(ch, font=font)
        y += line_h

    img.save(out, format="PNG")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="patrol_quota.screenshot")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--title", default="归还响应重放 · A 还 1 转 C · 额度恒为 10")
    args = parser.parse_args(argv)
    text = Path(args.input).read_text(encoding="utf-8")
    out = render_terminal_png(text, args.output, title=args.title)
    print(f"screenshot written: {out}")
    if out.suffix == ".svg":
        print("Pillow unavailable; produced SVG fallback.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
