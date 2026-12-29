#!/usr/bin/env python3
# Copyright (C) 2026 Spyro24
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""PeriPage A6 network-to-USB bridge.

Emulates an IPP Everywhere printer on the network (advertised via mDNS), accepts
print jobs (PDF, images, PWG raster, URF), rasterizes them for the 384-dot /
203 dpi PeriPage A6 thermal head and sends the raw raster protocol over USB.

Usage:
    python3 peripage_bridge.py                # run IPP + mDNS, print to USB
    python3 peripage_bridge.py --dry-run FILE # write protocol stream to FILE
    python3 peripage_bridge.py --info         # list USB printer devices
"""

from __future__ import annotations

import argparse
import base64
import glob
import io
import json
import logging
import math
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

try:
    from PIL import Image, ImageChops, ImageOps
except ImportError:  # pragma: no cover
    Image = None

try:
    import usb.core
    import usb.util
except ImportError:  # pragma: no cover
    usb = None

# ---------------------------------------------------------------------------
# PeriPage A6 protocol
# ---------------------------------------------------------------------------

PAPER_WIDTH_DOTS = 384          # printable width of 58 mm paper at 203 dpi
DPI = 203
MAX_PAGE_ROWS = 3276 * DPI // 25  # 3276 mm max roll page
USB_VID = 0x09C5                # PeriPage
USB_PID = 0x0200

CMD_ENABLE = b"\x10\xff\xfe\x01"
CMD_RESET = b"\x1b\x40"
# Android/community A6 drivers send 12 NUL padding bytes with the start/reset
# packet; harmless for firmware that stops reading after ESC @ and required by
# firmware that expects a fixed 16-byte reset record.
CMD_RESET_PAD = b"\x00" * 12
CMD_DISABLE = b"\x10\xff\xfe\x45"
CMD_LABEL = b"\x1d\x0c"
CMD_GSV0 = b"\x1d\x76\x30\x00"

DEFAULT_SETTINGS = {
    "density": None,       # None = leave printer default; 0..2 = light..dark
    "feed_mm": 8.0,         # paper feed after each job when feed_after_print (0..300 mm)
    "feed_after_print": True,  # advance paper after every print job
    "manual_feed_mm": 10.0, # distance used by the "Feed paper" action (0..300 mm)
    "label_mode": False,    # send 1D 0C after each page
    "brightness": 0,        # -100..100
    "contrast": 0,          # -100..100
    "dither": "floyd",      # floyd | bayer | threshold
    "threshold": 128,       # 0..255 (only for threshold dither)
}

SETTINGS_LIMITS = {
    "feed_mm": (0.0, 300.0),
    "manual_feed_mm": (0.0, 300.0),
    "brightness": (-100, 100),
    "contrast": (-100, 100),
    "threshold": (0, 255),
    "density": (0, 2),
}

BAYER8 = [
    0, 32, 8, 40, 2, 34, 10, 42,
    48, 16, 56, 24, 50, 18, 58, 26,
    12, 44, 4, 36, 14, 46, 6, 38,
    60, 28, 52, 20, 62, 30, 54, 22,
    3, 35, 11, 43, 1, 33, 9, 41,
    51, 19, 59, 27, 49, 17, 57, 25,
    15, 47, 7, 39, 13, 45, 5, 37,
    63, 31, 55, 23, 61, 29, 53, 21,
]


def default_config_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "peripage-bridge", "config.json")


def normalize_settings(raw: dict | None, base: dict | None = None) -> dict:
    out = dict(base or DEFAULT_SETTINGS)
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if k in DEFAULT_SETTINGS})
    lo, hi = SETTINGS_LIMITS["density"]
    d = out.get("density")
    if d is None or d == "":
        out["density"] = None
    else:
        try:
            out["density"] = max(lo, min(hi, int(d)))
        except (TypeError, ValueError):
            out["density"] = None
    for key, default in (("feed_mm", 8.0), ("manual_feed_mm", 10.0)):
        lo, hi = SETTINGS_LIMITS[key]
        try:
            out[key] = max(lo, min(hi, float(out.get(key, default))))
        except (TypeError, ValueError):
            out[key] = default
    out["feed_after_print"] = bool(out.get("feed_after_print", True))
    out["label_mode"] = bool(out.get("label_mode"))
    for key in ("brightness", "contrast", "threshold"):
        lo, hi = SETTINGS_LIMITS[key]
        try:
            out[key] = max(lo, min(hi, int(round(float(out.get(key, DEFAULT_SETTINGS[key]))))))
        except (TypeError, ValueError):
            out[key] = DEFAULT_SETTINGS[key]
    if out.get("dither") not in ("floyd", "bayer", "threshold"):
        out["dither"] = "floyd"
    return out


def load_settings(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return normalize_settings(data)
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(path: str, settings: dict) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def estimate_job_seconds(pages: list, settings: dict) -> float:
    """Rough physical print/feed duration at ~203 dpi for waiting on the A6."""
    rows = sum(int(getattr(p, "height", 0) or 0) for p in (pages or []))
    feed = 0.0
    if settings.get("feed_after_print", True) or not pages:
        feed = float(settings.get("feed_mm", 0.0) or 0.0)
    # ~24 rows per 10 ms raster feed, but thermal printing of dark rows is much
    # slower; feed motor moves ~15 mm/s. Conservative estimate + base margin.
    return max(0.5, min(300.0, 0.5 + rows * 0.008 + feed * 0.065))


def esc_j_feed(mm: float, dpi: int = DPI) -> bytes:
    """ESC J n - feed n dots (8 dots/mm at 203 dpi).

    n is one byte (max 255 dots ≈ 31.9 mm); longer feeds are chained.
    """
    total = max(0, round(mm * dpi / 25.4))
    out = bytearray()
    while total > 0:
        n = min(255, total)
        out += bytes((0x1B, 0x4A, n))
        total -= n
    return bytes(out)


def pack_1bit(image: "Image.Image") -> bytes:
    """Convert grayscale image to packed 1-bit raster (MSB first, 1 = ink)."""
    if image.mode != "1":
        image = image.convert("L").convert("1")
    data = bytearray(image.tobytes())
    # PIL mode "1": 1 = white, 0 = black. Invert bits so 1 = ink.
    for i, b in enumerate(data):
        data[i] = b ^ 0xFF
    return bytes(data)


def _tone_lut(brightness: int, contrast: int) -> list[int]:
    c = (100 + contrast) / 100.0
    b = brightness * 1.28
    return [max(0, min(255, round((v - 128) * c + 128 + b))) for v in range(256)]


def _no_dither():
    d = getattr(Image, "Dither", None)
    return d.NONE if d is not None else 0


def dither_image(image: "Image.Image", settings: dict) -> "Image.Image":
    """Convert grayscale image to 1-bit using the selected dither mode."""
    mode = settings.get("dither", "floyd")
    if mode == "bayer":
        tile = Image.new("L", (8, 8))
        tile.putdata([min(255, v * 4 + 2) for v in BAYER8])
        w, h = image.size
        th = Image.new("L", (w, h))
        for y in range(0, h, 8):
            for x in range(0, w, 8):
                th.paste(tile, (x, y))
        diff = ImageChops.subtract(image, th)
        return diff.point(lambda v: 0 if v == 0 else 255).convert("1", dither=_no_dither())
    if mode == "threshold":
        t = int(settings.get("threshold", 128))
        return image.point(lambda v: 255 if v >= t else 0).convert("1", dither=_no_dither())
    return image.convert("1", dither=Image.Dither.FLOYDSTEINBERG)


def protocol_page(image: "Image.Image", label_mode: bool | None = None,
                  settings: dict | None = None) -> bytes:
    """Build protocol bytes for one page image (grayscale, width <= 384)."""
    settings = settings or DEFAULT_SETTINGS
    if label_mode is None:
        label_mode = bool(settings.get("label_mode", False))
    if image.mode != "L":
        image = image.convert("L")
    brightness = int(settings.get("brightness", 0) or 0)
    contrast = int(settings.get("contrast", 0) or 0)
    if brightness or contrast:
        image = image.point(_tone_lut(brightness, contrast))
    if image.width > PAPER_WIDTH_DOTS:
        h = round(image.height * PAPER_WIDTH_DOTS / image.width)
        image = image.resize((PAPER_WIDTH_DOTS, h), Image.LANCZOS)
    elif image.width < PAPER_WIDTH_DOTS:
        canvas = Image.new("L", (PAPER_WIDTH_DOTS, image.height), 255)
        canvas.paste(image, ((PAPER_WIDTH_DOTS - image.width) // 2, 0))
        image = canvas
    bilevel = dither_image(image, settings)
    raw = pack_1bit(bilevel)
    row_bytes = image.width // 8
    rows = image.height
    row_bytes = max(1, row_bytes)
    # Trim trailing bytes per row if width not multiple of 8
    if image.width != row_bytes * 8:
        stride = (image.width + 7) // 8
        if stride != row_bytes:
            fixed = bytearray()
            for y in range(rows):
                fixed += raw[y * stride:y * stride + row_bytes]
            raw = bytes(fixed)
    out = bytearray()
    # Split into bands of 24 rows (matches vendor driver)
    for y0 in range(0, rows, 24):
        band_rows = min(24, rows - y0)
        band = raw[y0 * row_bytes:(y0 + band_rows) * row_bytes]
        out += CMD_GSV0
        out += struct.pack("<HH", row_bytes, band_rows)
        out += band
    if label_mode:
        out += CMD_LABEL
    return bytes(out)


def build_job_stream(pages: list["Image.Image"], settings: dict | None = None) -> bytes:
    st = normalize_settings(settings) if settings is not None else dict(DEFAULT_SETTINGS)
    density = st.get("density")
    out = bytearray()
    out += CMD_ENABLE + CMD_RESET + CMD_RESET_PAD
    if density is not None:
        out += bytes((0x10, 0xFF, 0x10, 0x00, max(0, min(2, int(density)))))
    for page in pages:
        out += protocol_page(page, label_mode=st["label_mode"], settings=st)
    if st.get("feed_after_print", True):
        out += esc_j_feed(float(st.get("feed_mm", 8.0)))
    out += CMD_DISABLE
    return bytes(out)


def _load_font(names: tuple[str, ...], size: int):
    from PIL import ImageFont
    for name in names:
        for base in ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/TTF",
                     "/usr/share/fonts/dejavu"):
            path = os.path.join(base, name)
            if os.path.exists(path):
                try:
                    return ImageFont.truetype(path, size)
                except Exception:
                    pass
    return ImageFont.load_default()


def make_test_image() -> "Image.Image":
    """Build a 384-dot wide test page (density, gradient, lines, text)."""
    from PIL import ImageDraw
    w, h = PAPER_WIDTH_DOTS, 380
    img = Image.new("L", (w, h), 255)
    d = ImageDraw.Draw(img)
    f_title = _load_font(("DejaVuSans-Bold.ttf", "DejaVuSans.ttf"), 28)
    f_sub = _load_font(("DejaVuSans.ttf",), 14)
    f_mono = _load_font(("DejaVuSansMono.ttf",), 14)
    f_small = _load_font(("DejaVuSans.ttf",), 12)
    d.text((16, 12), "PeriPage A6", fill=0, font=f_title)
    d.text((16, 48), "Thermal test page  ·  203 dpi  ·  58 mm", fill=0, font=f_sub)
    d.rectangle((16, 72, w - 16, 76), fill=0)
    # Smooth horizontal gradient (dither comparison)
    for x in range(16, w - 16):
        v = round((x - 16) * 255 / (w - 32))
        d.line((x, 88, x, 132), fill=v)
    d.text((16, 136), "Gradient 0-255", fill=0, font=f_small)
    # 8-step wedge
    steps = [0, 36, 73, 109, 146, 182, 219, 255]
    bw = (w - 32) // len(steps)
    for i, v in enumerate(steps):
        x0 = 16 + i * bw
        d.rectangle((x0, 156, x0 + bw - 2, 184), fill=v, outline=0)
    d.text((16, 188), "Step wedge 0-100%", fill=0, font=f_small)
    # Fine horizontal lines (stepper / feed test)
    for y in range(208, 244, 2):
        d.line((16, y, w - 16, y), fill=0)
    # Vertical bars (thermal head element test)
    for x in range(16, w - 16, 4):
        d.line((x, 248, x, 268), fill=0)
    d.text((16, 272), "Fine lines + head element test", fill=0, font=f_small)
    d.text((16, 294), "The quick brown fox jumps over the lazy dog.", fill=0, font=f_sub)
    d.text((16, 314), "0123456789 !@#$%^&*() ABC abc", fill=0, font=f_mono)
    d.rectangle((16, 340, w - 16, 368), fill=0)
    d.text((28, 346), "If this text is crisp, the bridge works.", fill=255, font=f_sub)
    return img


# ---------------------------------------------------------------------------
# Document rendering
# ---------------------------------------------------------------------------

def image_from_bytes(data: bytes) -> list:
    im = Image.open(io.BytesIO(data))
    if getattr(im, "n_frames", 1) > 1:
        pages = []
        for i in range(im.n_frames):
            im.seek(i)
            pages.append(im.convert("L").copy())
        return pages
    return [im.convert("L")]


def _flatten_white(im: "Image.Image") -> "Image.Image":
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    if im.mode not in ("L", "RGB"):
        return im.convert("RGB")
    return im


def render_svg(data: bytes, width: int = PAPER_WIDTH_DOTS * 2) -> list:
    """Rasterize an SVG document (rendered at 2x printer width, flattened on white)."""
    try:
        import cairosvg  # type: ignore
    except ImportError:
        cairosvg = None
    if cairosvg is not None:
        try:
            png = cairosvg.svg2png(bytestring=data, output_width=width,
                                   background_color="white")
            return [_flatten_white(Image.open(io.BytesIO(png))).convert("L")]
        except Exception as exc:  # noqa: BLE001
            logging.warning("cairosvg failed, trying external SVG tools: %s", exc)
    with tempfile.TemporaryDirectory(prefix="peripage-svg-") as td:
        src = os.path.join(td, "in.svg")
        out = os.path.join(td, "out.png")
        with open(src, "wb") as f:
            f.write(data)
        cmds = []
        if shutil.which("rsvg-convert"):
            cmds.append(["rsvg-convert", "-w", str(width), "-f", "png", "-o", out, src])
        if shutil.which("inkscape"):
            cmds.append(["inkscape", src, "--export-type=png",
                         f"--export-filename={out}", f"--export-width={width}",
                         "--export-background=white", "--export-background-opacity=1"])
        for tool in ("magick", "convert"):
            if shutil.which(tool):
                cmds.append([tool, "-background", "white", src, "-resize",
                             f"{width}x", "-flatten", "png:" + out])
        errors = []
        for cmd in cmds:
            try:
                if os.path.exists(out):
                    os.remove(out)
                res = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, timeout=45)
                if res.returncode == 0 and os.path.exists(out):
                    im = Image.open(out)
                    im.load()
                    return [_flatten_white(im).convert("L")]
                errors.append((cmd[0], res.stderr.decode("utf-8", "replace").strip()[:200]))
            except Exception as exc:  # noqa: BLE001
                errors.append((cmd[0], str(exc)))
    detail = "; ".join(f"{tool}: {err}" for tool, err in errors) if errors else "no SVG renderer installed"
    raise RuntimeError("SVG rendering needs cairosvg, rsvg-convert, Inkscape or ImageMagick (" + detail + ")")


def render_pdf(data: bytes, dpi: int = DPI) -> list:
    if not shutil.which("pdftoppm"):
        raise RuntimeError("pdftoppm (poppler-utils) is required to print PDFs")
    with tempfile.TemporaryDirectory(prefix="peripage-") as td:
        pdf = os.path.join(td, "in.pdf")
        with open(pdf, "wb") as f:
            f.write(data)
        prefix = os.path.join(td, "page")
        # Render grayscale at printer resolution
        subprocess.run(
            ["pdftoppm", "-r", str(dpi), "-gray", "-png", pdf, prefix],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        pages = []
        for path in sorted(glob.glob(prefix + "*.png")):
            pages.append(Image.open(path).convert("L").copy())
        return pages


def decode_urf(data: bytes) -> list:
    """Decode Apple URF raster into grayscale PIL images."""
    if data[:8] != b"UNIRAST\x00":
        raise ValueError("not URF data")
    page_count = struct.unpack(">I", data[8:12])[0] or 1
    pos = 12
    pages = []
    for _ in range(page_count):
        hdr = data[pos:pos + 32]
        pos += 32
        bpp = hdr[0]
        width, height = struct.unpack(">II", hdr[12:20])
        px = max(1, bpp // 8)
        line = bytearray(width * px)
        rows = []
        y = 0
        while y < height:
            repeat = data[pos] + 1
            pos += 1
            col = 0
            while col < width:
                code = data[pos]
                pos += 1
                if code == 128:
                    for c in range(col, width):
                        line[c * px:(c + 1) * px] = b"\xff" * px
                    col = width
                elif code < 128:
                    run = code + 1
                    pixel = data[pos:pos + px]
                    pos += px
                    for _r in range(run):
                        if col >= width:
                            break
                        line[col * px:(col + 1) * px] = pixel
                        col += 1
                else:
                    run = 257 - code
                    n = min(run, width - col)
                    line[col * px:(col + n) * px] = data[pos:pos + n * px]
                    pos += run * px
                    col += n
            if px == 1:
                gray = bytes(line)
            else:
                gray = bytearray(width)
                for c in range(width):
                    r, g, b = line[c * 3], line[c * 3 + 1], line[c * 3 + 2]
                    gray[c] = (299 * r + 587 * g + 114 * b) // 1000
                gray = bytes(gray)
            rows.extend(gray for _ in range(repeat) if y < height)
            y += repeat
        img = Image.frombytes("L", (width, height), b"".join(rows[:height]))
        pages.append(img)
    return pages


def decode_pwg(data: bytes) -> list:
    """Decode PWG/Apple raster (RaS2) into grayscale PIL images."""
    if data[:4] not in (b"RaS2", b"2SaR"):
        raise ValueError("not PWG raster data")
    little = data[:4] == b"2SaR"
    endian = "<" if little else ">"
    pos = 4
    pages = []
    while pos + 1796 <= len(data):
        hdr = data[pos:pos + 1796]
        if not hdr.startswith(b"PwgRaster") and not hdr.startswith(b"PwgRaster\x00"):
            # seek next header
            nxt = data.find(b"PwgRaster", pos + 1)
            if nxt < 0:
                break
            pos = nxt
            continue
        pos += 1796
        width = struct.unpack(endian + "I", hdr[372:376])[0]
        height = struct.unpack(endian + "I", hdr[376:380])[0]
        bits_per_color = struct.unpack(endian + "I", hdr[384:388])[0]
        bits_per_pixel = struct.unpack(endian + "I", hdr[388:392])[0]
        bytes_per_line = struct.unpack(endian + "I", hdr[392:396])[0]
        color_space = struct.unpack(endian + "I", hdr[400:404])[0]
        num_colors = struct.unpack(endian + "I", hdr[420:424])[0] or 1
        if not (0 < width < 20000 and 0 < height < 100000 and 0 < bytes_per_line < 100000):
            break
        bpp = bits_per_pixel or bits_per_color * num_colors
        if bpp <= 0:
            bpp = 8 * num_colors
        px = max(1, bpp // 8) if bpp >= 8 else 1
        img_lines = []
        y = 0
        while y < height:
            if pos >= len(data):
                break
            repeat = data[pos] + 1
            pos += 1
            line = bytearray()
            while len(line) < bytes_per_line and pos < len(data):
                code = data[pos]
                pos += 1
                if code == 128:
                    line.extend(b"\xff" * (bytes_per_line - len(line)))
                elif code < 128:
                    run = code + 1
                    if pos >= len(data):
                        break
                    val = data[pos]
                    pos += 1
                    line.extend(bytes((val,)) * run)
                else:
                    run = 257 - code
                    line.extend(data[pos:pos + run])
                    pos += run
            line = line[:bytes_per_line]
            if bpp < 8:
                # 1-bit black, 1=black per PWG? convert
                gray = bytearray(width)
                for x in range(width):
                    bit = (line[x // 8] >> (7 - (x % 8))) & 1
                    gray[x] = 0 if bit else 255
                gray_row = bytes(gray)
            elif px == 1:
                gray_row = bytes(line[:width])
            else:
                gray = bytearray(width)
                for x in range(width):
                    o = x * min(px, num_colors if num_colors > 1 else px)
                    if o + 2 < len(line):
                        r, g, b = line[o], line[o + 1], line[o + 2]
                        gray[x] = (299 * r + 587 * g + 114 * b) // 1000
                    else:
                        gray[x] = line[o] if o < len(line) else 255
                gray_row = bytes(gray)
            for _r in range(min(repeat, height - y)):
                img_lines.append(gray_row)
            y += min(repeat, height - y)
        if len(img_lines) == height:
            pages.append(Image.frombytes("L", (width, height), b"".join(img_lines)))
        if pos + 4 <= len(data) and data[pos:pos + 4] in (b"RaS2", b"2SaR"):
            pos += 4
            little = data[pos - 4:pos] == b"2SaR"
            endian = "<" if little else ">"
    return pages


def render_document(data: bytes, content_type: str | None) -> list:
    ct = (content_type or "").lower().split(";")[0].strip()
    if data[:4] == b"%PDF":
        return render_pdf(data)
    head = data[:4096].lstrip()
    if ct == "image/svg+xml" or head.startswith(b"<svg") or (
            head.startswith(b"<?xml") and b"<svg" in head):
        return render_svg(data)
    if data[:8] == b"UNIRAST\x00" or ct == "image/urf":
        return decode_urf(data)
    if data[:4] in (b"RaS2", b"2SaR") or ct in ("image/pwg-raster", "application/vnd.cups-raster"):
        return decode_pwg(data)
    if ct == "text/plain" or (ct == "application/octet-stream" and b"\x00" not in data[:1024]):
        text = data.decode("utf-8", "replace")
        return render_text(text)
    try:
        return image_from_bytes(data)
    except Exception:
        if b"\x00" not in data[:1024]:
            return render_text(data.decode("utf-8", "replace"))
        raise


def render_text(text: str) -> list:
    from PIL import ImageDraw, ImageFont
    font = None
    for cand in ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
                 "/usr/share/fonts/TTF/DejaVuSansMono.ttf"):
        if os.path.exists(cand):
            try:
                font = ImageFont.truetype(cand, 22)
                break
            except Exception:
                pass
    if font is None:
        font = ImageFont.load_default()
    max_chars = 32
    lines = []
    for raw in text.expandtabs(4).splitlines() or [""]:
        while len(raw) > max_chars:
            lines.append(raw[:max_chars])
            raw = raw[max_chars:]
        lines.append(raw)
    line_h = 28
    img = Image.new("L", (PAPER_WIDTH_DOTS, max(1, len(lines)) * line_h + 8), 255)
    draw = ImageDraw.Draw(img)
    for i, line in enumerate(lines):
        draw.text((4, 4 + i * line_h), line, fill=0, font=font)
    return [img]


# ---------------------------------------------------------------------------
# USB / file backends
# ---------------------------------------------------------------------------

def scan_usb_printers(vid: int = USB_VID, pid: int = USB_PID) -> list[dict]:
    """Return info dicts for PeriPage devices and other USB printer-class devices."""
    if usb is None:
        return []
    devices: list[dict] = []
    seen: set[tuple[int, int]] = set()

    def add_dev(d) -> None:
        key = (int(d.bus), int(d.address))
        if key in seen:
            return
        seen.add(key)
        info = {
            "bus": int(d.bus),
            "address": int(d.address),
            "vid": f"0x{d.idVendor:04x}",
            "pid": f"0x{d.idProduct:04x}",
            "vendor_id": int(d.idVendor),
            "product_id": int(d.idProduct),
            "is_peripage": int(d.idVendor) == vid and int(d.idProduct) == pid,
            "manufacturer": "",
            "product": "",
            "serial": "",
        }
        for field, attr in (("manufacturer", "iManufacturer"), ("product", "iProduct"),
                            ("serial", "iSerialNumber")):
            try:
                info[field] = usb.util.get_string(d, getattr(d, attr)) or ""
            except Exception:
                info[field] = ""
        devices.append(info)

    try:
        found = usb.core.find(find_all=True, idVendor=vid, idProduct=pid)
        for d in found or []:
            add_dev(d)
    except Exception:
        pass
    if not devices:
        try:
            all_devs = usb.core.find(find_all=True)
        except Exception:
            all_devs = []
        for d in all_devs or []:
            try:
                if any(intf.bInterfaceClass == 7 for cfg in d for intf in cfg):
                    add_dev(d)
            except Exception:
                continue
    return devices


class FileBackend:
    def __init__(self, path: str):
        self.path = path

    def write(self, data: bytes):
        with open(self.path, "wb") as f:
            f.write(data)

    def read_status(self, timeout_ms: int = 1000) -> bytes:
        return b""

    def close(self):
        pass


class LpBackend:
    def __init__(self, path: str = "/dev/usb/lp0"):
        self.path = path

    def write(self, data: bytes):
        with open(self.path, "wb", buffering=0) as f:
            for i in range(0, len(data), 4096):
                f.write(data[i:i + 4096])

    def read_status(self, timeout_ms: int = 1000) -> bytes:
        return b""

    def close(self):
        pass


class UsbBackend:
    def __init__(self, vid: int = USB_VID, pid: int = USB_PID):
        if usb is None:
            raise RuntimeError("pyusb is not installed (python3 -m pip install pyusb)")
        dev = usb.core.find(idVendor=vid, idProduct=pid)
        if dev is None:
            dev = usb.core.find(idVendor=vid)
        if dev is None:
            raise RuntimeError(f"PeriPage USB device not found (VID {vid:04x} PID {pid:04x})")
        self.dev = dev
        try:
            if dev.is_kernel_driver_active(0):
                dev.detach_kernel_driver(0)
        except Exception:
            pass
        # Only send SET_CONFIGURATION when the device has no active config.
        # Re-sending it on every job open makes the A6 ignore subsequent
        # commands until the USB port is reset/cycled.
        try:
            dev.get_active_configuration()
        except Exception:
            try:
                dev.set_configuration()
            except Exception:
                pass
        try:
            usb.util.claim_interface(dev, 0)
        except Exception:
            pass
        self.ep_out = None
        self.ep_in = None
        cfg = dev.get_active_configuration()
        for intf in cfg:
            for ep in intf:
                if usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_OUT:
                    self.ep_out = ep
                elif usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN:
                    self.ep_in = ep
        if self.ep_out is None:
            raise RuntimeError("no bulk OUT endpoint on PeriPage device")

    # The A6 overruns/hangs if raster data is pushed much faster than the head
    # can consume it. ~1 KB every 40 ms (~25 KB/s, one 24-row band per ~45 ms)
    # matches known-working A6 drivers; a finite timeout avoids hanging forever.
    CHUNK = 1024
    CHUNK_DELAY = 0.04
    WRITE_TIMEOUT_MS = 15000
    READY_TIMEOUT_MS = 250

    def drain_input(self) -> bytes:
        out = bytearray()
        if self.ep_in is None:
            return bytes(out)
        for _ in range(64):
            try:
                data = bytes(self.ep_in.read(64, timeout=20))
            except Exception:
                break
            if not data:
                break
            out += data
        return bytes(out)

    def write(self, data: bytes):
        self.drain_input()
        try:
            for i in range(0, len(data), self.CHUNK):
                self.ep_out.write(data[i:i + self.CHUNK], timeout=self.WRITE_TIMEOUT_MS)
                if self.CHUNK_DELAY and i + self.CHUNK < len(data):
                    time.sleep(self.CHUNK_DELAY)
        except Exception as exc:  # noqa: BLE001
            try:
                usb.util.clear_halt(self.ep_out)
            except Exception:
                pass
            raise RuntimeError(f"USB write failed (printer may be locked up): {exc}") from exc

    def wait_ready(self, estimate_s: float, extra_wait: float = 5.0) -> bool:
        """Wait until the A6 stops printing/feeding.

        The end-of-job command (10 ff fe 45) makes the printer reply with 0xAA
        once it is idle again. If firmware never reports it, fall back to the
        estimated print duration so the next job never interrupts this one.
        """
        if self.ep_in is None:
            time.sleep(min(estimate_s, 60.0))
            return False
        start = time.monotonic()
        deadline = start + min(305.0, max(0.5, estimate_s) + extra_wait)
        saw_any = False
        while time.monotonic() < deadline:
            try:
                data = bytes(self.ep_in.read(64, timeout=self.READY_TIMEOUT_MS))
            except Exception:
                data = b""
            if data:
                saw_any = True
                if 0xAA in data:
                    return True
            if not saw_any and (time.monotonic() - start) >= estimate_s:
                # No status response from this firmware at all — rely on timing.
                return False
        return False

    def read_status(self, timeout_ms: int = 1000) -> bytes:
        if self.ep_in is None:
            return b""
        try:
            return bytes(self.ep_in.read(64, timeout=timeout_ms))
        except Exception:
            return b""

    def close(self):
        try:
            usb.util.release_interface(self.dev, 0)
        except Exception:
            pass


def reset_usb_printer(vid: int = USB_VID, pid: int = USB_PID) -> None:
    """Issue a USB port reset so a locked-up printer re-enumerates cleanly."""
    if usb is None:
        raise RuntimeError("pyusb is not installed")
    dev = usb.core.find(idVendor=vid, idProduct=pid)
    if dev is None:
        dev = usb.core.find(idVendor=vid)
    if dev is None:
        raise RuntimeError("printer not found on USB")
    try:
        if dev.is_kernel_driver_active(0):
            dev.detach_kernel_driver(0)
    except Exception:
        pass
    try:
        usb.util.dispose_resources(dev)
    except Exception:
        pass
    dev.reset()
    # Give the device a moment to re-enumerate; some hubs need longer.
    for _ in range(20):
        time.sleep(0.1)
        if usb.core.find(idVendor=vid, idProduct=pid) is not None:
            break


def decode_printer_port_status(raw: int | None) -> dict:
    """Decode the USB Printer Class GET_PORT_STATUS byte (parallel-port bits)."""
    if raw is None:
        return {"raw": None, "paper_empty": None, "selected": None,
                "not_error": None, "ready": None, "text": "Unknown"}
    raw = int(raw) & 0xFF
    paper_empty = bool(raw & 0x20)
    selected = bool(raw & 0x10)
    not_error = bool(raw & 0x08)
    ready = selected and not_error and not paper_empty
    problems = []
    if paper_empty:
        problems.append("Paper empty")
    if not selected:
        problems.append("Not selected")
    if not not_error:
        problems.append("Error")
    text = "Ready" if ready else (" / ".join(problems) or "Unknown")
    return {"raw": raw, "paper_empty": paper_empty, "selected": selected,
            "not_error": not_error, "ready": ready, "text": text}


def _read_usb_device_id(dev) -> str | None:
    """Read the IEEE 1284 device ID string via GET_DEVICE_ID (class request 0)."""
    try:
        raw = bytes(dev.ctrl_transfer(0xA1, 0, 0, 0, 1024, timeout=1000))
    except Exception:
        return None
    if not raw:
        return None
    start = len(raw)
    for marker in (b"MFG:", b"MDL:", b"CMD:", b"CLS:", b"DES:"):
        idx = raw.find(marker)
        if idx != -1 and idx < start:
            start = idx
    if start == len(raw):
        start = 0
        while start < len(raw) and not (32 <= raw[start] < 127):
            start += 1
    text = raw[start:].split(b"\x00", 1)[0].decode("ascii", "replace").strip()
    return text or None


def _read_usb_port_status(dev) -> int | None:
    """Read the USB Printer Class GET_PORT_STATUS byte (class request 1)."""
    try:
        raw = bytes(dev.ctrl_transfer(0xA1, 1, 0, 0, 1, timeout=500))
    except Exception:
        return None
    return raw[0] if raw else None


def read_usb_info(vid: int = USB_VID, pid: int = USB_PID,
                  timeout_ms: int = 1200) -> dict:
    """Query battery, IEEE 1284 device ID and port status in one USB session."""
    out = {"battery": None, "device_id": None, "printer_status": None}
    if usb is None:
        return out
    backend = None
    try:
        backend = UsbBackend(vid, pid)
        out["device_id"] = _read_usb_device_id(backend.dev)
        out["printer_status"] = decode_printer_port_status(
            _read_usb_port_status(backend.dev))
        if backend.ep_in is not None:
            try:
                backend.write(bytes.fromhex("10ff50f1"))
                deadline = time.monotonic() + timeout_ms / 1000.0
                data = bytearray()
                while time.monotonic() < deadline:
                    try:
                        chunk = bytes(backend.ep_in.read(64, timeout=150))
                    except Exception:
                        chunk = b""
                    if chunk:
                        data += chunk
                        if len(data) >= 2:
                            break
                if len(data) >= 2:
                    # Standard reply is 00 <percent>; tolerate extra bytes.
                    pct = data[1]
                    if pct > 100:
                        pct = data[-1]
                    out["battery"] = max(0, min(100, int(pct)))
            except Exception:
                logging.debug("battery query failed", exc_info=True)
    except Exception:
        logging.debug("usb info query failed", exc_info=True)
    finally:
        if backend is not None:
            backend.close()
    return out


def read_usb_battery(vid: int = USB_VID, pid: int = USB_PID,
                     timeout_ms: int = 1200) -> int | None:
    """Query the PeriPage battery percentage over USB (10 FF 50 F1 -> 00 <pct>)."""
    return read_usb_info(vid, pid, timeout_ms).get("battery")


def open_backend(args):
    spec = args.backend
    if spec == "usb":
        return UsbBackend(args.vid, args.pid)
    if spec.startswith("lp:"):
        return LpBackend(spec[3:])
    if spec.startswith("file:"):
        return FileBackend(spec[5:])
    if spec == "file":
        return FileBackend(args.output or "/tmp/peripage_out.bin")
    raise RuntimeError(f"unknown backend: {spec}")


# ---------------------------------------------------------------------------
# IPP encoding/decoding
# ---------------------------------------------------------------------------

class IppAttribute:
    __slots__ = ("tag", "name", "value")

    def __init__(self, tag: int, name: str, value):
        self.tag = tag
        self.name = name
        self.value = value


def parse_ipp(data: bytes):
    """Parse IPP request. Returns (version, op, request_id, attrs, document)."""
    if len(data) < 8:
        raise ValueError("short IPP request")
    major, minor, op, req_id = struct.unpack(">BBHI", data[:8])
    pos = 8
    attrs: list[IppAttribute] = []
    last_value = None
    while pos < len(data):
        tag = data[pos]
        pos += 1
        if tag == 0x03:  # end-of-attributes
            break
        if tag < 0x10:  # delimiter
            last_value = None
            continue
        if pos + 4 > len(data):
            break
        nlen = struct.unpack(">H", data[pos:pos + 2])[0]
        pos += 2
        if nlen:
            name = data[pos:pos + nlen].decode("utf-8", "replace")
            pos += nlen
        else:
            name = last_value.name if last_value else ""
        vlen = struct.unpack(">H", data[pos:pos + 2])[0]
        pos += 2
        raw = data[pos:pos + vlen]
        pos += vlen
        if tag in (0x21, 0x23) and vlen == 4:
            val = struct.unpack(">i", raw)[0]
        elif tag == 0x22 and vlen == 1:
            val = bool(raw[0])
        elif tag == 0x34 and vlen == 8:
            val = struct.unpack(">ii", raw)
        elif tag == 0x32 and vlen == 9:
            val = struct.unpack(">iiB", raw)
        elif tag in (0x42, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49, 0x41, 0x40):
            val = raw.decode("utf-8", "replace")
        else:
            val = raw
        attr = IppAttribute(tag, name, val)
        attrs.append(attr)
        last_value = attr
    document = data[pos:] if pos < len(data) else b""
    return (major, minor), op, req_id, attrs, document


def enc_value(tag: int, raw: bytes) -> bytes:
    return struct.pack(">BH", tag, len(raw)) + raw


def enc_attr(tag: int, name: str, value) -> bytes:
    if isinstance(value, bool):
        raw = bytes((1 if value else 0,))
    elif isinstance(value, int):
        if tag == 0x23:
            raw = struct.pack(">i", value)
        elif tag == 0x21:
            raw = struct.pack(">i", value)
        else:
            raw = struct.pack(">i", value)
    elif isinstance(value, tuple) and tag == 0x34:
        raw = struct.pack(">ii", *value)
    elif isinstance(value, tuple) and tag == 0x32:
        raw = struct.pack(">iiB", *value)
    elif isinstance(value, bytes):
        raw = value
    else:
        raw = str(value).encode("utf-8")
    nb = name.encode("utf-8") if name is not None else b""
    return struct.pack(">BH", tag, len(nb)) + nb + struct.pack(">H", len(raw)) + raw


def enc_attr_multi(tag: int, name: str, values) -> bytes:
    if not values:
        return b""
    out = enc_attr(tag, name, values[0])
    for v in values[1:]:
        out += enc_attr(tag, None, v)
    return out


def enc_collection(name: str | None, members: list[tuple[str, int, object]]) -> bytes:
    out = enc_attr(0x34, name, b"")
    for key, tag, val in members:
        out += enc_attr(0x4A, None, key.encode("utf-8"))
        if tag == 0x34 and isinstance(val, list):
            out += enc_collection(None, val)
        else:
            out += enc_attr(tag, None, val)
    out += enc_attr(0x37, None, b"")
    return out


def ipp_response(version, status: int, request_id: int,
                 operation_attrs: list | None = None,
                 extra_groups: list[tuple[int, bytes]] | None = None,
                 status_message: str = "") -> bytes:
    out = bytearray(struct.pack(">BBHI", version[0], version[1], status, request_id))
    # operation attributes group
    out.append(0x01)
    out += enc_attr(0x47, "attributes-charset", "utf-8")
    out += enc_attr(0x48, "attributes-natural-language", "en")
    for a in operation_attrs or []:
        out += a
    if status_message:
        out += enc_attr(0x41, "status-message", status_message)
    for tag, blob in extra_groups or []:
        out.append(tag)
        out += blob
    out.append(0x03)
    return bytes(out)


# ---------------------------------------------------------------------------
# IPP printer/job manager
# ---------------------------------------------------------------------------

class Job:
    def __init__(self, job_id: int, name: str, user: str):
        self.id = job_id
        self.name = name
        self.user = user
        self.state = 3  # pending
        self.reason = "job-hold-until-ready"
        self.uri = f"/ipp/print/jobs/{job_id}"
        self.created = int(time.time())
        self.processing = 0
        self.completed = 0
        self.document = bytearray()
        self.format = "application/octet-stream"
        self.pages = 0
        self.last_document = False
        self.started = False
        self.error = ""
        self.images: list | None = None
        self.feed_mm: float | None = None
        self.copies: int = 1
        self.lock = threading.Lock()


class PrinterState:
    def __init__(self, args):
        self.args = args
        self.host = args.host
        self.port = args.port
        self.name = args.name
        self.location = args.location
        self.uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"peripage-bridge-{args.name}"))
        self.start_time = int(time.time())
        self.jobs: dict[int, Job] = {}
        self.jobs_order: list[int] = []
        self.next_job_id = 1
        self.lock = threading.Lock()
        self.printer_state = 3  # idle
        self.printer_state_reasons = "none"
        self.busy = False
        self.uri = f"ipp://{self._advertise_host()}:{self.port}/ipp/print"
        self.http_url = f"http://{self._advertise_host()}:{self.port}/"
        self.print_lock = threading.Lock()
        self.backend = None
        self.config_path = getattr(args, "config", None) or default_config_path()
        settings = load_settings(self.config_path)
        overrides: dict = {}
        if getattr(args, "density", None) is not None:
            overrides["density"] = args.density
        if getattr(args, "feed", None) is not None:
            overrides["feed_mm"] = args.feed
        if getattr(args, "label", None):
            overrides["label_mode"] = True
        if overrides:
            settings = normalize_settings(overrides, settings)
        self.settings = settings
        self.mdns_running = False
        self._usb_cache: tuple[float, dict] = (0.0, {})
        self._usb_info_cache: tuple[float, dict] = (0.0, {})
        self._usb_info_lock = threading.Lock()

    def usb_info(self) -> dict:
        """Cached battery/device ID/port status, queried only while idle."""
        if self.args.backend != "usb":
            return {}
        now = time.time()
        with self.lock:
            ts, cached = self._usb_info_cache
            if ts and now - ts < 5.0:
                return dict(cached)
        if not self._usb_info_lock.acquire(blocking=False):
            return dict(self._usb_info_cache[1])
        try:
            if not self.print_lock.acquire(blocking=False):
                return dict(self._usb_info_cache[1])
            try:
                fresh = read_usb_info(self.args.vid, self.args.pid)
            finally:
                self.print_lock.release()
            with self.lock:
                merged = dict(self._usb_info_cache[1])
                for key in ("battery", "device_id", "printer_status"):
                    val = fresh.get(key)
                    if key == "printer_status":
                        if isinstance(val, dict) and val.get("raw") is not None:
                            merged[key] = val
                    elif val is not None:
                        merged[key] = val
                self._usb_info_cache = (now, merged)
                return dict(merged)
        finally:
            self._usb_info_lock.release()

    def battery(self) -> int | None:
        """Return cached battery percentage (queried only while printer is idle)."""
        return self.usb_info().get("battery")

    def usb_status(self, force: bool = False) -> dict:
        now = time.time()
        with self.lock:
            ts, cached = self._usb_cache
            if not force and cached and now - ts < 2.5:
                return cached
        result = {"available": usb is not None, "devices": [], "error": "",
                  "battery": None, "device_id": None, "printer_status": None}
        if usb is None:
            result["error"] = "pyusb is not installed"
        else:
            try:
                result["devices"] = scan_usb_printers(self.args.vid, self.args.pid)
            except Exception as exc:  # noqa: BLE001
                result["error"] = str(exc)
            if result["devices"]:
                info = self.usb_info()
                result["battery"] = info.get("battery")
                result["device_id"] = info.get("device_id")
                result["printer_status"] = info.get("printer_status")
        with self.lock:
            self._usb_cache = (now, result)
        return result

    def get_settings(self) -> dict:
        with self.lock:
            return dict(self.settings)

    def update_settings(self, partial: dict) -> dict:
        with self.lock:
            self.settings = normalize_settings(partial, self.settings)
            new = dict(self.settings)
        try:
            save_settings(self.config_path, new)
        except Exception:
            logging.exception("could not save settings to %s", self.config_path)
        logging.info("Settings updated: %s", new)
        return new

    def get_status(self) -> dict:
        state_names = {3: "pending", 4: "pending-held", 5: "processing",
                       6: "processing-stopped", 7: "canceled", 8: "aborted",
                       9: "completed"}
        usb = self.usb_status()
        with self.lock:
            jobs = []
            for jid in reversed(self.jobs_order[-25:]):
                job = self.jobs.get(jid)
                if job is None:
                    continue
                jobs.append({
                    "id": job.id,
                    "name": job.name,
                    "state": job.state,
                    "state_name": state_names.get(job.state, "unknown"),
                    "pages": job.pages,
                    "error": job.error,
                    "created": job.created,
                    "completed": job.completed,
                })
            return {
                "name": self.name,
                "uri": self.uri,
                "http_url": self.http_url,
                "printer_state": self.printer_state,
                "busy": self.printer_state != 3,
                "state": "printing" if self.printer_state == 4 else "idle",
                "backend": self.args.backend,
                "config_path": self.config_path,
                "settings": dict(self.settings),
                "jobs": jobs,
                "mdns": self.mdns_running,
                "now": int(time.time()),
                "usb": usb,
            }

    def _queue_ui_job(self, name: str, pages: list | None, feed_mm: float | None = None,
                      copies: int = 1, user: str = "ui") -> Job:
        with self.lock:
            jid = self.next_job_id
            self.next_job_id += 1
            job = Job(jid, name, user)
            job.images = pages
            job.feed_mm = feed_mm
            job.copies = max(1, min(20, int(copies or 1)))
            self.jobs[jid] = job
            self.jobs_order.append(jid)
        self.submit(job)
        return job

    def submit_images(self, pages: list, name: str = "Test page", copies: int = 1,
                      user: str = "ui") -> Job:
        return self._queue_ui_job(name, list(pages), copies=copies, user=user)

    def submit_test_page(self) -> Job:
        return self._queue_ui_job("Test page", [make_test_image()])

    def submit_feed(self, mm: float) -> Job:
        return self._queue_ui_job(f"Feed {mm:g} mm", [], feed_mm=mm)

    def reset_usb(self) -> dict:
        """Reset the USB device after a lockup (only with the USB backend)."""
        if self.args.backend != "usb":
            return {"ok": False, "message": "USB reset needs --backend usb (currently using a dry-run/file backend)"}
        if not self.print_lock.acquire(blocking=False):
            return {"ok": False, "message": "Printer is busy — wait for the current job to finish"}
        try:
            reset_usb_printer(self.args.vid, self.args.pid)
            with self.lock:
                self._usb_cache = (0.0, {})
            logging.warning("USB printer reset requested")
            return {"ok": True, "message": "USB reset sent; printer re-enumerated"}
        except Exception as exc:  # noqa: BLE001
            logging.exception("USB reset failed")
            return {"ok": False, "message": str(exc)}
        finally:
            self.print_lock.release()

    def submit_document(self, name: str, data: bytes, mime: str, copies: int = 1,
                        user: str = "web") -> Job:
        with self.lock:
            jid = self.next_job_id
            self.next_job_id += 1
            job = Job(jid, name, user)
            job.format = mime or "application/octet-stream"
            job.document = bytearray(data)
            job.copies = max(1, min(20, int(copies or 1)))
            self.jobs[jid] = job
            self.jobs_order.append(jid)
        self.submit(job)
        return job

    def _advertise_host(self) -> str:
        if self.host and self.host not in ("0.0.0.0", "::"):
            return self.host
        return get_local_ip()

    def get_backend(self):
        # Backend re-opened per job to survive replugging
        return open_backend(self.args)

    def submit(self, job: Job):
        with self.lock:
            if job.id not in self.jobs:
                self.jobs[job.id] = job
            if job.id not in self.jobs_order:
                self.jobs_order.append(job.id)
        t = threading.Thread(target=self.run_job, args=(job,), daemon=True)
        t.start()

    def run_job(self, job: Job):
        with self.print_lock:
            job.state = 5  # processing
            job.reason = "job-printing"
            job.processing = int(time.time())
            self.printer_state = 4
            self.printer_state_reasons = "processing-to-stop-point"
            usb_write_failed = False
            try:
                settings = self.get_settings()
                if job.feed_mm is not None:
                    # Explicit feed job (manual "Feed paper") always feeds, even
                    # when automatic feed-after-print is disabled.
                    settings["feed_mm"] = max(0.0, min(300.0, float(job.feed_mm)))
                    settings["feed_after_print"] = True
                if job.images is not None:
                    pages = list(job.images)
                else:
                    pages = render_document(bytes(job.document), job.format)
                    if not pages:
                        raise RuntimeError("document produced no pages")
                if job.copies > 1:
                    pages = pages * job.copies
                job.pages = len(pages)
                stream = build_job_stream(pages, settings)
                backend = self.get_backend()
                try:
                    try:
                        backend.write(stream)
                    except Exception:
                        if self.args.backend == "usb":
                            usb_write_failed = True
                        raise
                    if self.args.backend == "usb" and hasattr(backend, "wait_ready"):
                        # Never start the next job while this one is still
                        # printing/feeding: the start command (10 ff fe 01)
                        # stops the paper motor and wedges the A6 firmware.
                        est = estimate_job_seconds(pages, settings)
                        seen = backend.wait_ready(est)
                        logging.info("Job %s printer ready (ack=%s, est=%.1fs)", job.id, seen, est)
                    else:
                        time.sleep(0.3)
                finally:
                    backend.close()
                if self.args.keep_stream:
                    with open(self.args.keep_stream, "wb") as f:
                        f.write(stream)
                logging.info("Job %s completed: pages=%d stream=%d bytes", job.id, job.pages, len(stream))
                job.state = 9  # completed
                job.reason = "job-completed-successfully"
                job.completed = int(time.time())
            except Exception as exc:  # noqa: BLE001
                logging.exception("job %s failed", job.id)
                if usb_write_failed and self.args.backend == "usb":
                    try:
                        reset_usb_printer(self.args.vid, self.args.pid)
                        with self.lock:
                            self._usb_cache = (0.0, {})
                        logging.warning("USB printer reset after failed job %s", job.id)
                    except Exception:
                        logging.warning("USB reset after failed job %s failed too", job.id, exc_info=True)
                job.state = 8  # aborted
                job.reason = "job-aborted-by-system"
                job.error = str(exc)
                job.completed = int(time.time())
            finally:
                job.document = bytearray()
                self.printer_state = 3
                self.printer_state_reasons = "none"

    # --- IPP attribute serialization ---

    def printer_attrs_blob(self) -> bytes:
        b = bytearray()
        add = lambda tag, name, val: b.extend(enc_attr(tag, name, val))  # noqa: E731
        addm = lambda tag, name, vals: b.extend(enc_attr_multi(tag, name, vals))  # noqa: E731
        add(0x45, "printer-uri-supported", self.uri)
        add(0x44, "uri-security-supported", "none")
        add(0x44, "uri-authentication-supported", "none")
        add(0x42, "printer-name", self.name)
        add(0x41, "printer-location", self.location)
        add(0x41, "printer-info", "PeriPage A6 USB bridge")
        add(0x45, "printer-more-info", self.http_url)
        add(0x42, "printer-make-and-model", "PeriPage A6 (IPP bridge)")
        add(0x45, "printer-uuid", f"urn:uuid:{self.uuid}")
        add(0x23, "printer-state", self.printer_state)
        add(0x44, "printer-state-reasons", self.printer_state_reasons)
        add(0x41, "printer-state-message", "Ready" if self.printer_state == 3 else "Printing")
        add(0x22, "printer-is-accepting-jobs", True)
        with self.lock:
            active = sum(1 for j in self.jobs.values() if j.state in (3, 4, 5, 6, 7))
        add(0x21, "queued-job-count", active)
        addm(0x44, "ipp-versions-supported", ["1.1", "2.0"])
        addm(0x23, "operations-supported", [
            0x0002, 0x0004, 0x0005, 0x0006, 0x0008, 0x0009,
            0x000A, 0x000B, 0x0015, 0x003B, 0x003C,
        ])
        add(0x47, "charset-configured", "utf-8")
        addm(0x47, "charset-supported", ["utf-8", "us-ascii"])
        add(0x48, "natural-language-configured", "en")
        addm(0x48, "generated-natural-language-supported", ["en"])
        add(0x49, "document-format-default", "application/pdf")
        addm(0x49, "document-format-supported", [
            "application/pdf", "image/svg+xml", "image/pwg-raster", "image/jpeg",
            "image/png", "text/plain", "application/octet-stream",
        ])
        add(0x44, "pdl-override-supported", "attempted")
        addm(0x44, "compression-supported", ["none"])
        add(0x21, "printer-up-time", max(1, int(time.time()) - self.start_time))
        add(0x22, "multiple-document-jobs-supported", False)
        add(0x21, "multiple-operation-time-out", 60)
        addm(0x44, "job-creation-attributes-supported", [
            "copies", "media", "media-col", "orientation-requested",
            "print-quality", "print-color-mode", "printer-resolution",
            "sides", "job-name", "document-format",
        ])
        # media
        addm(0x44, "media-supported", [
            "roll_58x297mm", "roll_58x0mm", "roll_58x210mm", "roll_58x3276mm",
            "custom_min_58x20mm", "custom_max_58x3276mm",
        ])
        add(0x44, "media-default", "roll_58x297mm")
        addm(0x44, "media-ready", ["roll_58x297mm"])
        addm(0x44, "media-source-supported", ["main-roll", "auto"])
        media_size = [("x-dimension", 0x21, 5800), ("y-dimension", 0x21, 29700)]
        media_col = [
            ("media-size", 0x34, media_size),
            ("media-bottom-margin", 0x21, 0),
            ("media-left-margin", 0x21, 0),
            ("media-right-margin", 0x21, 0),
            ("media-top-margin", 0x21, 0),
            ("media-source", 0x44, "main-roll"),
        ]
        b.extend(enc_collection("media-col-default", media_col))
        b.extend(enc_collection("media-col-ready", media_col))
        b.extend(enc_collection("media-col-database", media_col))
        b.extend(enc_collection("media-size-supported", media_size))
        addm(0x44, "media-col-supported", [
            "media-bottom-margin", "media-left-margin", "media-right-margin",
            "media-top-margin", "media-size", "media-source",
        ])
        addm(0x21, "media-bottom-margin-supported", [0])
        addm(0x21, "media-left-margin-supported", [0])
        addm(0x21, "media-right-margin-supported", [0])
        addm(0x21, "media-top-margin-supported", [0])
        # color/quality/resolution
        add(0x22, "color-supported", False)
        add(0x44, "print-color-mode-default", "monochrome")
        addm(0x44, "print-color-mode-supported", ["monochrome"])
        add(0x44, "sides-default", "one-sided")
        addm(0x44, "sides-supported", ["one-sided"])
        add(0x23, "print-quality-default", 4)
        addm(0x23, "print-quality-supported", [3, 4, 5])
        add(0x23, "orientation-requested-default", 3)
        addm(0x23, "orientation-requested-supported", [3, 4, 5, 6])
        res = (203, 203, 3)
        add(0x32, "printer-resolution-default", res)
        b.extend(enc_attr(0x32, "printer-resolution-supported", res))
        b.extend(enc_attr(0x32, "pwg-raster-document-resolution-supported", res))
        addm(0x44, "pwg-raster-document-type-supported", ["sgray_8", "srgb_8"])
        addm(0x44, "pwg-raster-document-sheet-back", ["normal"])
        add(0x44, "output-bin-default", "main")
        addm(0x44, "output-bin-supported", ["main"])
        add(0x21, "document-password-supported", 0)
        add(0x44, "identify-actions-default", "none")
        addm(0x44, "identify-actions-supported", ["none"])
        add(0x22, "job-ids-supported", True)
        return bytes(b)

    def job_attrs_blob(self, job: Job) -> bytes:
        b = bytearray()
        add = lambda tag, name, val: b.extend(enc_attr(tag, name, val))  # noqa: E731
        add(0x21, "job-id", job.id)
        add(0x45, "job-uri", f"ipp://{self._advertise_host()}:{self.port}{job.uri}")
        add(0x23, "job-state", job.state)
        add(0x44, "job-state-reasons", job.reason)
        add(0x41, "job-state-message", job.error or job.reason)
        add(0x45, "job-printer-uri", self.uri)
        add(0x42, "job-name", job.name)
        add(0x42, "job-originating-user-name", job.user)
        add(0x21, "time-at-creation", job.created)
        if job.processing:
            add(0x21, "time-at-processing", job.processing)
        if job.completed:
            add(0x21, "time-at-completed", job.completed)
        add(0x21, "job-impressions-completed", job.pages)
        add(0x21, "job-media-sheets-completed", job.pages)
        add(0x49, "document-format", job.format)
        add(0x21, "job-k-octets", 0)
        return bytes(b)


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


# ---------------------------------------------------------------------------
# HTTP / IPP server
# ---------------------------------------------------------------------------

class IppHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PeriPageBridge/1.0"

    @property
    def state(self) -> PrinterState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):
        logging.info("http %s - " + fmt, self.address_string(), *args)

    def _read_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            out = bytearray()
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    continue
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    # consume trailers
                    while True:
                        trailer = self.rfile.readline()
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                out += self.rfile.read(size)
                self.rfile.read(2)  # CRLF
            return bytes(out)
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _send(self, status: int, body: bytes = b"", content_type: str = "application/ipp"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status: int, obj):
        body = json.dumps(obj).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _serve_webui(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui.html")
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            body = (b"<!doctype html><meta charset=utf-8><title>" + self.state.name.encode() +
                    b"</title><body style='font-family:sans-serif;background:#121417;color:#e8eaed;padding:2em'>"
                    b"<h1>PeriPage A6</h1><p>webui.html is missing next to peripage_bridge.py.</p>"
                    b"<p>IPP URI: <code>" + self.state.uri.encode() + b"</code></p></body>")
        self._send(200, body, "text/html; charset=utf-8")

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html", "/direct"):
            self._serve_webui()
        elif path == "/api/status":
            self._send_json(200, self.state.get_status())
        elif path == "/api/settings":
            self._send_json(200, self.state.get_settings())
        elif path == "/api/usb":
            self._send_json(200, self.state.usb_status(force=True))
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._send_json(404, {"error": "not found"})

    def _handle_api_post(self, path: str):
        try:
            body = self._read_body()
            if len(body) > 40 * 1024 * 1024:
                self._send_json(413, {"error": "request too large"})
                return
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except Exception:
                self._send_json(400, {"error": "invalid JSON body"})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "JSON object expected"})
                return
            if path == "/api/settings":
                updated = self.state.update_settings(payload)
                self._send_json(200, updated)
                return
            if path == "/api/test":
                job = self.state.submit_test_page()
                self._send_json(200, {"ok": True, "job": job.id})
                return
            if path == "/api/feed":
                try:
                    default_mm = self.state.get_settings().get("manual_feed_mm", 10.0)
                    mm = float(payload.get("mm", default_mm))
                except (TypeError, ValueError):
                    mm = 10.0
                mm = max(0.0, min(300.0, mm))
                job = self.state.submit_feed(mm)
                self._send_json(200, {"ok": True, "job": job.id})
                return
            if path == "/api/reset":
                self._send_json(200, self.state.reset_usb())
                return
            if path == "/api/print":
                name = str(payload.get("name") or "Direct print")[:120]
                copies = payload.get("copies", 1)
                try:
                    copies = max(1, min(20, int(copies)))
                except (TypeError, ValueError):
                    copies = 1
                mime = str(payload.get("mime") or "application/octet-stream").lower()[:100]
                data_b64 = payload.get("data")
                text = payload.get("text")
                if isinstance(text, str):
                    data = text.encode("utf-8")
                    mime = "text/plain"
                elif isinstance(data_b64, str):
                    if "," in data_b64 and data_b64.strip().startswith("data:"):
                        data_b64 = data_b64.split(",", 1)[1]
                    try:
                        data = base64.b64decode(data_b64, validate=False)
                    except Exception:
                        self._send_json(400, {"error": "invalid base64 data"})
                        return
                else:
                    self._send_json(400, {"error": "missing 'data' or 'text'"})
                    return
                if not data:
                    self._send_json(400, {"error": "empty document"})
                    return
                if len(data) > 25 * 1024 * 1024:
                    self._send_json(413, {"error": "document too large (max 25 MB)"})
                    return
                job = self.state.submit_document(name, data, mime, copies=copies, user="web")
                logging.info("Direct print job %s: %r mime=%s bytes=%d copies=%d",
                             job.id, name, mime, len(data), copies)
                self._send_json(200, {"ok": True, "job": job.id})
                return
            self._send_json(404, {"error": "unknown endpoint"})
        except Exception as exc:  # noqa: BLE001
            logging.exception("API error")
            self._send_json(500, {"error": str(exc)})

    def do_POST(self):
        if urlparse(self.path).path.startswith("/api/"):
            self._handle_api_post(urlparse(self.path).path)
            return
        try:
            body = self._read_body()
            version, op, req_id, attrs, doc = parse_ipp(body)
        except Exception as exc:
            logging.exception("bad IPP request")
            self._send(200, ipp_response((2, 0), 0x0400, 1, status_message=str(exc)))
            return
        amap: dict[str, object] = {}
        for a in attrs:
            if a.name not in amap:
                amap[a.name] = a.value
        logging.info("IPP op=0x%04x req=%d attrs=%r doc=%d", op, req_id, [k for k in amap], len(doc))
        try:
            resp = self.handle_ipp(version, op, req_id, attrs, amap, doc)
        except Exception as exc:  # noqa: BLE001
            logging.exception("IPP handler error")
            resp = ipp_response(version, 0x0500, req_id, status_message=str(exc))
        self._send(200, resp)

    def _find_job(self, amap) -> Job | None:
        jid = amap.get("job-id")
        if isinstance(jid, int):
            return self.state.jobs.get(jid)
        juri = amap.get("job-uri")
        if isinstance(juri, str):
            try:
                tail = int(urlparse(juri).path.rstrip("/").split("/")[-1])
                return self.state.jobs.get(tail)
            except Exception:
                pass
        return None

    def handle_ipp(self, version, op, req_id, attrs, amap, doc) -> bytes:
        st = self.state
        version = (2, 0)
        if op == 0x000B:  # Get-Printer-Attributes
            # filter requested-attributes (ignore filter: return all)
            return ipp_response(version, 0x0000, req_id, extra_groups=[(0x04, st.printer_attrs_blob())])

        if op == 0x0004:  # Validate-Job
            fmt = amap.get("document-format")
            if fmt and fmt not in ("application/pdf", "image/svg+xml",
                                   "image/pwg-raster", "image/urf", "image/jpeg",
                                   "image/png", "text/plain",
                                   "application/octet-stream"):
                return ipp_response(version, 0x040B, req_id, status_message="unsupported document-format")
            return ipp_response(version, 0x0000, req_id)

        if op == 0x0002:  # Print-Job
            logging.info("Print-Job attrs=%r doc=%d", {k: v for k, v in amap.items() if k in ("job-name", "document-format", "document-name")}, len(doc))
            fmt = str(amap.get("document-format") or "application/octet-stream")
            name = str(amap.get("job-name") or amap.get("document-name") or "Untitled")
            user = str(amap.get("requesting-user-name") or "anonymous")
            with st.lock:
                jid = st.next_job_id
                st.next_job_id += 1
                job = Job(jid, name, user)
            job.format = fmt
            job.document = bytearray(doc)
            logging.info("Print-Job id=%s format=%r bytes=%d", jid, fmt, len(doc))
            job.last_document = True
            st.jobs[jid] = job
            st.submit(job)
            return ipp_response(version, 0x0000, req_id,
                                extra_groups=[(0x02, st.job_attrs_blob(job))])

        if op == 0x0005:  # Create-Job
            name = str(amap.get("job-name") or "Untitled")
            user = str(amap.get("requesting-user-name") or "anonymous")
            with st.lock:
                jid = st.next_job_id
                st.next_job_id += 1
                job = Job(jid, name, user)
            job.format = str(amap.get("document-format") or "application/octet-stream")
            st.jobs[jid] = job
            st.jobs_order.append(jid)
            logging.info("Create-Job id=%s name=%r format=%r", jid, job.name, job.format)
            return ipp_response(version, 0x0000, req_id,
                                extra_groups=[(0x02, st.job_attrs_blob(job))])

        if op in (0x0006, 0x003B):  # Send-Document / Close-Job
            job = self._find_job(amap)
            if job is None:
                return ipp_response(version, 0x0406, req_id, status_message="job not found")
            if op == 0x0006:
                logging.info("Send-Document job=%s bytes=%d last=%r fmt=%r", job.id, len(doc), amap.get("last-document"), amap.get("document-format"))
                if doc:
                    job.document += doc
                if amap.get("document-format"):
                    job.format = str(amap["document-format"])
                last = amap.get("last-document")
                if last is True or last is None:
                    job.last_document = True
                if job.last_document:
                    st.submit(job)
            else:
                job.last_document = True
                st.submit(job)
            return ipp_response(version, 0x0000, req_id)

        if op == 0x0009:  # Get-Job-Attributes
            job = self._find_job(amap)
            if job is None:
                logging.info("Get-Job-Attributes job not found amap=%r", {k: v for k, v in amap.items() if "job" in k})
                return ipp_response(version, 0x0406, req_id, status_message="job not found")
            return ipp_response(version, 0x0000, req_id,
                                extra_groups=[(0x02, st.job_attrs_blob(job))])

        if op == 0x000A:  # Get-Jobs
            which = str(amap.get("which-jobs") or "not-completed")
            with st.lock:
                jobs = [st.jobs[j] for j in st.jobs_order if j in st.jobs]
            groups = []
            for job in jobs:
                if which == "not-completed" and job.state >= 9:
                    continue
                if which == "completed" and job.state < 9:
                    continue
                groups.append((0x02, st.job_attrs_blob(job)))
            return ipp_response(version, 0x0000, req_id, extra_groups=groups)

        if op == 0x0008:  # Cancel-Job
            job = self._find_job(amap)
            if job is None:
                return ipp_response(version, 0x0406, req_id, status_message="job not found")
            if job.state < 7:
                job.state = 7  # canceled
                job.reason = "job-canceled-by-user"
                job.completed = int(time.time())
            return ipp_response(version, 0x0000, req_id)

        if op == 0x0015:  # Get-Printer-Supported-Values
            return ipp_response(version, 0x0000, req_id,
                                extra_groups=[(0x04, st.printer_attrs_blob())])

        if op == 0x003C:  # Identify-Printer
            return ipp_response(version, 0x0000, req_id)

        return ipp_response(version, 0x0501, req_id, status_message="operation not supported")


class IppServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, state):
        super().__init__(addr, IppHandler)
        self.state = state


# ---------------------------------------------------------------------------
# Minimal mDNS responder (advertises _ipp._tcp for CUPS discovery)
# ---------------------------------------------------------------------------

def dns_encode_name(name: str) -> bytes:
    out = bytearray()
    for part in name.rstrip(".").split("."):
        b = part.encode("utf-8")
        out.append(len(b))
        out += b
    out.append(0)
    return bytes(out)


def dns_read_name(data: bytes, pos: int) -> tuple[str, int]:
    labels = []
    jumped = False
    orig = pos
    while pos < len(data):
        length = data[pos]
        if length == 0:
            pos += 1
            break
        if length & 0xC0 == 0xC0:
            ptr = ((length & 0x3F) << 8) | data[pos + 1]
            if not jumped:
                orig = pos + 2
            pos = ptr
            jumped = True
            continue
        pos += 1
        labels.append(data[pos:pos + length].decode("utf-8", "replace"))
        pos += length
    return ".".join(labels), (orig if jumped else pos)


class MdnsResponder:
    def __init__(self, state: PrinterState):
        self.state = state
        self.sock = None
        self.running = False
        self.thread = None
        self.hostname = "peripage-a6"
        self.instance = f"{state.name}._ipp._tcp.local"
        self.services = f"_ipp._tcp.local"
        self.addr = get_local_ip()

    def _txt(self) -> dict[str, str]:
        return {
            "txtvers": "1",
            "qtotal": "1",
            "rp": "ipp/print",
            "ty": "PeriPage A6",
            "note": "PeriPage A6 USB bridge",
            "product": "(PeriPage A6)",
            "adminurl": self.state.http_url,
            "pdl": "application/pdf,image/svg+xml,image/pwg-raster,image/jpeg,image/png,text/plain",
            "Color": "F",
            "Duplex": "F",
            "Copies": "T",
            "PaperMax": "legal-A4",
            "priority": "0",
            "TLS": "0",
            "UUID": self.state.uuid,
            "kind": "document",
        }

    def _txt_rdata(self) -> bytes:
        out = bytearray()
        for k, v in self._txt().items():
            out += bytes((len(k + "=" + v),)) + (k + "=" + v).encode()
        return bytes(out)

    def _record(self, name: str, rtype: int, rdata: bytes, ttl: int = 120) -> bytes:
        return dns_encode_name(name) + struct.pack(">HHIH", rtype, 1, ttl, len(rdata)) + rdata

    def _all_records(self) -> list[bytes]:
        recs = []
        # PTR _ipp._tcp.local -> instance
        recs.append(self._record(self.services, 12, dns_encode_name(self.instance)))
        # PTR _services._dns-sd._udp.local -> _ipp._tcp.local
        recs.append(self._record("_services._dns-sd._udp.local", 12, dns_encode_name(self.services)))
        # PTR _print._sub._ipp._tcp.local -> instance
        recs.append(self._record("_print._sub._ipp._tcp.local", 12, dns_encode_name(self.instance)))
        # SRV instance -> host:port
        srv = struct.pack(">HHH", 0, 0, self.state.port) + dns_encode_name(self.hostname + ".local")
        recs.append(self._record(self.instance, 33, srv))
        # TXT
        recs.append(self._record(self.instance, 16, self._txt_rdata()))
        # A
        recs.append(self._record(self.hostname + ".local", 1, socket.inet_aton(self.addr)))
        return recs

    def start(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except Exception:
            pass
        self.sock.bind(("", 5353))
        mreq = struct.pack("=4sl", socket.inet_aton("224.0.0.251"), socket.INADDR_ANY)
        try:
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except OSError:
            pass
        self.sock.settimeout(1.0)
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        # announce a few times
        threading.Thread(target=self._announce, daemon=True).start()

    def _announce(self):
        for delay in (0.2, 1.0, 2.0):
            time.sleep(delay)
            try:
                recs = self._all_records()
                resp = struct.pack(">HHHHHH", 0, 0x8400, 0, len(recs), 0, len(recs))
                # put PTR/SRV/TXT in answer, A in additional
                for r in recs:
                    resp += r
                self.sock.sendto(resp, ("224.0.0.251", 5353))
            except Exception:
                logging.debug("mDNS announce failed", exc_info=True)

    def _loop(self):
        while self.running:
            try:
                data, addr = self.sock.recvfrom(9000)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle(data, addr)
            except Exception:
                logging.debug("mDNS handle failed", exc_info=True)

    def _handle(self, data: bytes, addr):
        if len(data) < 12:
            return
        _id, flags, qdcount, ancount, nscount, arcount = struct.unpack(">HHHHHH", data[:12])
        if flags & 0x8000:
            return  # response
        pos = 12
        questions = []
        for _ in range(qdcount):
            name, pos = dns_read_name(data, pos)
            if pos + 4 > len(data):
                break
            qtype, qclass = struct.unpack(">HH", data[pos:pos + 4])
            pos += 4
            questions.append((name, qtype))
        if not questions:
            return
        recs = self._all_records()
        answers = []
        additional = []
        names = {
            self.services.lower(): (12, [b for b in recs if dns_encode_name(self.services) in b and b[len(dns_encode_name(self.services)):len(dns_encode_name(self.services))+2] == b"\x00\x0c"][0:1]),
            "_services._dns-sd._udp.local": (12, []),
            self.instance.lower(): (33, []),
            (self.hostname + ".local"): (1, []),
            "_print._sub._ipp._tcp.local": (12, []),
        }
        # Simple matching: answer PTR queries for known services, SRV/TXT for instance, A for host
        want_service_enum = False
        for qname, qtype in questions:
            qn = qname.rstrip(".").lower()
            if qn == "_services._dns-sd._udp.local":
                want_service_enum = True
            if qn == self.services.rstrip(".").lower() or qn == "_print._sub._ipp._tcp.local":
                answers.append(recs[0])
                answers.append(recs[1])
                answers.append(recs[2])
                additional.extend([recs[3], recs[4], recs[5]])
            elif qn == self.instance.rstrip(".").lower():
                answers.extend([recs[3], recs[4]])
                additional.append(recs[5])
            elif qn == (self.hostname + ".local").lower():
                answers.append(recs[5])
            elif qtype == 255:
                answers.extend(recs)
            if want_service_enum:
                answers.append(recs[1])
        # dedupe preserving order
        seen = set()
        uniq_a = []
        for r in answers:
            if r not in seen:
                seen.add(r)
                uniq_a.append(r)
        uniq_add = []
        seen = set()
        for r in additional:
            if r not in seen and r not in uniq_a:
                seen.add(r)
                uniq_add.append(r)
        if not uniq_a:
            return
        resp = struct.pack(">HHHHHH", 0, 0x8400, qdcount, len(uniq_a), 0, len(uniq_add))
        # echo questions
        response = bytearray(resp)
        pos = 12
        for _ in range(qdcount):
            name, pos = dns_read_name(data, pos)
            response += dns_encode_name(name) + data[pos:pos + 4]
            pos += 4
        for r in uniq_a + uniq_add:
            response += r
        send_to = ("224.0.0.251", 5353) if addr[0] != "127.0.0.1" else addr
        self.sock.sendto(bytes(response), send_to)
        # Also unicast to querier for reliability
        if send_to != addr:
            try:
                self.sock.sendto(bytes(response), addr)
            except Exception:
                pass

    def stop(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_info():
    if usb is None:
        print("pyusb not installed")
        return
    devs = list(usb.core.find(find_all=True, idVendor=USB_VID))
    if not devs:
        print("No PeriPage USB devices found (searching all printers)...")
        devs = []
        for d in usb.core.find(find_all=True):
            try:
                for cfg in d:
                    for intf in cfg:
                        if intf.bInterfaceClass == 7:
                            devs.append(d)
                            raise StopIteration
            except StopIteration:
                pass
            except Exception:
                pass
    if not devs:
        print("No USB printer devices found.")
        return
    for d in devs:
        try:
            print(f"Bus {d.bus} Device {d.address}: VID {d.idVendor:04x} PID {d.idProduct:04x} "
                  f"{usb.util.get_string(d, d.iManufacturer) or ''} "
                  f"{usb.util.get_string(d, d.iProduct) or ''}")
        except Exception as exc:
            print(f"Bus {d.bus} Device {d.address}: VID {d.idVendor:04x} PID {d.idProduct:04x} ({exc})")


def build_arg_parser(description: str = "PeriPage A6 IPP/mDNS network-to-USB bridge"):
    p = argparse.ArgumentParser(description=description)
    p.add_argument("--host", default="0.0.0.0", help="HTTP bind address (default 0.0.0.0)")
    p.add_argument("--port", type=int, default=8631, help="IPP HTTP port (default 8631)")
    p.add_argument("--name", default="PeriPage_A6", help="printer name")
    p.add_argument("--location", default="USB", help="printer location")
    p.add_argument("--backend", default="usb",
                   help="usb | lp:/dev/usb/lp0 | file:/path/out.bin")
    p.add_argument("--output", default="/tmp/peripage_out.bin",
                   help="output path when --backend file")
    p.add_argument("--vid", type=lambda s: int(s, 0), default=USB_VID)
    p.add_argument("--pid", type=lambda s: int(s, 0), default=USB_PID)
    p.add_argument("--config", default=None, metavar="FILE",
                   help=f"settings JSON (default {default_config_path()})")
    p.add_argument("--label", action="store_true", default=None,
                   help="send label-mode command after each page (session override)")
    p.add_argument("--feed", type=float, default=None,
                   help="paper feed after job in mm (session override)")
    p.add_argument("--density", type=int, choices=[0, 1, 2], default=None,
                   help="optional print density 0-2 (session override)")
    p.add_argument("--no-mdns", action="store_true", help="do not advertise via mDNS")
    p.add_argument("--dry-run", metavar="FILE", help="shortcut for --backend file:FILE, no USB needed")
    p.add_argument("--keep-stream", metavar="FILE", help="also save last protocol stream for debugging")
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument("--info", action="store_true", help="list USB printer devices and exit")
    p.add_argument("--ui", action="store_true", help="launch the PySide6 desktop UI")
    return p


def main():
    args = build_arg_parser().parse_args()

    if args.info:
        cmd_info()
        return
    if args.dry_run:
        args.backend = "file:" + args.dry_run

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if Image is None:
        print("Pillow is required: python3 -m pip install pillow", file=sys.stderr)
        sys.exit(2)
    if args.ui:
        from peripage_ui import run_ui
        run_ui(args)
        return

    state = PrinterState(args)
    server = IppServer((args.host, args.port), state)
    mdns = None
    if not args.no_mdns:
        mdns = MdnsResponder(state)
        try:
            mdns.start()
            logging.info("mDNS: advertising %s on %s:%s", state.name, mdns.addr, args.port)
        except Exception:
            logging.warning("mDNS advertisement unavailable", exc_info=True)
            mdns = None

    logging.info("IPP server listening on http://%s:%s/ipp/print", args.host, args.port)
    logging.info("Add to CUPS: lpadmin -p %s -E -v %s -m everywhere", state.name, state.uri)
    logging.info("Backend: %s", args.backend)
    logging.info("Settings file: %s", state.config_path)

    def shutdown(*_):
        logging.info("shutting down...")
        if mdns:
            mdns.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if mdns:
            mdns.stop()


if __name__ == "__main__":
    main()
