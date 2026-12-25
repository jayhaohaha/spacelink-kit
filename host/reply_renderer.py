#!/usr/bin/env python3
"""Render Chinese/English AI replies into crisp 2-bit anti-aliased 224x248 pages
for the Spacelink ST7789 LCD, compressed with RLE + Base64 for fast USB/Wi-Fi transfer.
"""
from __future__ import annotations

import base64
import re
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

REPLY_W = 224
REPLY_H = 248
REPLY_STRIDE = REPLY_W // 4
REPLY_BUF_SIZE = REPLY_STRIDE * REPLY_H

FONT_CANDIDATES: list[tuple[str, tuple[int, ...]]] = [
    # Linux (Noto Sans CJK SC = index 2)
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", (2, 0)),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", (2, 0)),
    ("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", (0,)),
    # macOS (PingFang SC / Heiti SC)
    ("/System/Library/Fonts/PingFang.ttc", (0,)),
    ("/System/Library/Fonts/STHeiti Medium.ttc", (0,)),
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", (0,)),
    # Windows (Microsoft YaHei / SimHei)
    ("C:/Windows/Fonts/msyh.ttc", (0,)),
    ("C:/Windows/Fonts/msyhbd.ttc", (0,)),
    ("C:/Windows/Fonts/simhei.ttf", (0,)),
    # Generic fallback
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", (0,)),
]


def load_cjk_font(size: int = 17) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path, indices in FONT_CANDIDATES:
        p = Path(path)
        if not p.exists():
            continue
        for idx in indices:
            try:
                return ImageFont.truetype(str(p), size=size, index=idx)
            except Exception:
                continue
    return ImageFont.load_default()


def clean_markdown(md: str) -> str:
    """Turn Markdown AI replies into clean, readable plain text for small screens."""
    text = md.replace("\r\n", "\n")
    # Convert markdown links [label](url) -> label
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    # Strip fenced code block markers, keep content
    text = re.sub(r"```[a-zA-Z0-9_-]*\n?", "", text)
    # Strip inline bold/italic/code markers
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    # Strip heading hashes
    text = re.sub(r"(?m)^#{1,6}\s+", "", text)
    # Strip blockquote markers
    text = re.sub(r"(?m)^>\s*", "", text)
    # Replace markdown list dashes with clean bullet dot
    text = re.sub(r"(?m)^\s*[-*]\s+", "• ", text)
    # Collapse >2 consecutive blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def wrap_lines(text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, max_w: int) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        if not para.strip():
            if lines and lines[-1] != "":
                lines.append("")
            continue
        cur = ""
        for ch in para:
            cand = cur + ch
            if font.getlength(cand) <= max_w:
                cur = cand
            else:
                if cur:
                    lines.append(cur)
                cur = ch
        if cur:
            lines.append(cur)
    while lines and lines[-1] == "":
        lines.pop()
    return lines or ["(无内容)"]


def pack_2bit(gray_img: Image.Image) -> bytes:
    """Quantize 8-bit grayscale (0..255) into 4-level 2-bit packed rows (MSB-first)."""
    arr = np.asarray(gray_img, dtype=np.uint8)
    # 4 smooth anti-aliased levels: 0 (<45), 1 (45..119), 2 (120..189), 3 (>=190)
    q = np.zeros_like(arr, dtype=np.uint8)
    q[arr >= 45] = 1
    q[arr >= 120] = 2
    q[arr >= 190] = 3
    q = q.reshape(REPLY_H, REPLY_STRIDE, 4)
    packed = (q[:, :, 0] << 6) | (q[:, :, 1] << 4) | (q[:, :, 2] << 2) | q[:, :, 3]
    return packed.tobytes()


def rle_encode(raw: bytes) -> bytes:
    """Encode bytes with simple byte RLE matching voice_main.c:
    - 0x00..0x7F: literal run of (ctrl + 1) bytes
    - 0x80..0xFF: repeat next byte ((ctrl - 0x80) + 3) times (max 130)
    """
    out = bytearray()
    n = len(raw)
    i = 0
    while i < n:
        # Count identical run starting at i
        run = 1
        while i + run < n and raw[i + run] == raw[i] and run < 130:
            run += 1
        if run >= 3:
            out.append(0x80 + (run - 3))
            out.append(raw[i])
            i += run
        else:
            lit_start = i
            while i < n and (i - lit_start) < 128:
                # Stop literal run if a >=3 repeat starts here
                if i + 2 < n and raw[i] == raw[i + 1] == raw[i + 2]:
                    break
                i += 1
            lit_len = i - lit_start
            out.append(lit_len - 1)
            out.extend(raw[lit_start:i])
    return bytes(out)


def render_reply_pages(markdown_text: str, font_size: int = 17, max_pages: int = 12) -> list[list[str]]:
    """Render an AI reply into a list of pages.
    Each page is a list of base64 chunks (<=160 chars each) of RLE-encoded 2-bit pixels.
    """
    font = load_cjk_font(font_size)
    cleaned = clean_markdown(markdown_text)
    margin_x = 4
    margin_y = 4
    line_h = font_size + 6  # 23 px per line -> 10 lines comfortably in 248 px
    lines_per_page = max(1, (REPLY_H - margin_y * 2) // line_h)

    all_lines = wrap_lines(cleaned, font, REPLY_W - margin_x * 2)
    pages_lines: list[list[str]] = []
    for idx in range(0, len(all_lines), lines_per_page):
        chunk = all_lines[idx : idx + lines_per_page]
        # Drop leading blank lines on subsequent pages
        while chunk and chunk[0] == "":
            chunk = chunk[1:]
        if chunk:
            pages_lines.append(chunk)
        if len(pages_lines) >= max_pages:
            break
    if not pages_lines:
        pages_lines = [["(无内容)"]]

    encoded_pages: list[list[str]] = []
    for page in pages_lines:
        img = Image.new("L", (REPLY_W, REPLY_H), 0)
        draw = ImageDraw.Draw(img)
        y = margin_y
        for line in page:
            if line:
                draw.text((margin_x, y), line, fill=255, font=font)
            y += line_h
        raw_2bit = pack_2bit(img)
        assert len(raw_2bit) == REPLY_BUF_SIZE
        compressed = rle_encode(raw_2bit)
        b64 = base64.b64encode(compressed).decode("ascii")
        chunks = [b64[i : i + 160] for i in range(0, len(b64), 160)]
        encoded_pages.append(chunks)
    return encoded_pages


if __name__ == "__main__":
    sample = "**完全可以！**\n\n- 中文排版测试 123\n- 支持 Wi-Fi 与 USB 自动推送，按 UP/DOWN 翻页！"
    pages = render_reply_pages(sample)
    total_b64 = sum(len(c) for p in pages for c in p)
    print(f"Rendered {len(pages)} page(s), total base64={total_b64} chars (~{total_b64*3//4} RLE bytes)")
