"""Pure-stdlib synthetic PNG renderer for salted C6 vision checks (zero Pillow/PIL deps).

Generates crisp RGB PNG images (bar charts and status tables) with a compact 5x7
bitmap font so C6 multimodal tests can rotate values without static screenshot leakage.
"""
import base64
import struct
import zlib

# Compact 5x7 uppercase/digit bitmap glyphs (5 columns wide, 7 rows tall).
_FONT = {
    "A": ["01110", "10001", "10001", "11111", "10001", "10001", "10001"],
    "B": ["11110", "10001", "10001", "11110", "10001", "10001", "11110"],
    "C": ["01111", "10000", "10000", "10000", "10000", "10000", "01111"],
    "D": ["11110", "10001", "10001", "10001", "10001", "10001", "11110"],
    "E": ["11111", "10000", "10000", "11110", "10000", "10000", "11111"],
    "F": ["11111", "10000", "10000", "11110", "10000", "10000", "10000"],
    "G": ["01111", "10000", "10000", "10111", "10001", "10001", "01111"],
    "H": ["10001", "10001", "10001", "11111", "10001", "10001", "10001"],
    "I": ["11111", "00100", "00100", "00100", "00100", "00100", "11111"],
    "J": ["00111", "00010", "00010", "00010", "10010", "10010", "01100"],
    "K": ["10001", "10010", "10100", "11000", "10100", "10010", "10001"],
    "L": ["10000", "10000", "10000", "10000", "10000", "10000", "11111"],
    "M": ["10001", "11011", "10101", "10101", "10001", "10001", "10001"],
    "N": ["10001", "11001", "10101", "10011", "10001", "10001", "10001"],
    "O": ["01110", "10001", "10001", "10001", "10001", "10001", "01110"],
    "P": ["11110", "10001", "10001", "11110", "10000", "10000", "10000"],
    "Q": ["01110", "10001", "10001", "10001", "10101", "10010", "01101"],
    "R": ["11110", "10001", "10001", "11110", "10100", "10010", "10001"],
    "S": ["01111", "10000", "10000", "01110", "00001", "00001", "11110"],
    "T": ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
    "U": ["10001", "10001", "10001", "10001", "10001", "10001", "01110"],
    "V": ["10001", "10001", "10001", "10001", "10001", "01010", "00100"],
    "W": ["10001", "10001", "10001", "10101", "10101", "11011", "10001"],
    "X": ["10001", "10001", "01010", "00100", "01010", "10001", "10001"],
    "Y": ["10001", "10001", "01010", "00100", "00100", "00100", "00100"],
    "Z": ["11111", "00001", "00010", "00100", "01000", "10000", "11111"],
    "0": ["01110", "10011", "10101", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00001", "00110", "01000", "10000", "11111"],
    "3": ["11110", "00001", "00001", "01110", "00001", "00001", "11110"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
    "6": ["01110", "10000", "11110", "10001", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
    "-": ["00000", "00000", "00000", "11111", "00000", "00000", "00000"],
    ":": ["00000", "00100", "00100", "00000", "00100", "00100", "00000"],
    ".": ["00000", "00000", "00000", "00000", "00000", "01100", "01100"],
    " ": ["00000", "00000", "00000", "00000", "00000", "00000", "00000"],
}


def _chunk(ctype, data):
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)


def write_png_rgb(width, height, buf):
    """Encode an RGB bytearray of length width*height*3 as a valid PNG image."""
    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)  # filter type None
        start = y * stride
        raw.extend(buf[start:start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + _chunk(b"IEND", b"")


def _fill_rect(buf, w, h, x0, y0, x1, y1, color):
    r, g, b = color
    for y in range(max(0, y0), min(h, y1)):
        base = y * w * 3
        for x in range(max(0, x0), min(w, x1)):
            idx = base + x * 3
            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b


def _draw_text(buf, w, h, x, y, text, color=(15, 23, 42), scale=2):
    cx = x
    for ch in str(text).upper():
        glyph = _FONT.get(ch, _FONT[" "])
        for ry, row in enumerate(glyph):
            for rx, bit in enumerate(row):
                if bit == "1":
                    _fill_rect(buf, w, h, cx + rx * scale, y + ry * scale, cx + (rx + 1) * scale, y + (ry + 1) * scale, color)
        cx += 6 * scale


def render_bar_chart_png(bars, title="REVENUE"):
    """bars: list of (label, value). Returns (png_bytes, winner_label)."""
    w, h = 420, 260
    buf = bytearray([248, 250, 252] * (w * h))
    _draw_text(buf, w, h, 24, 16, title, (15, 23, 42), scale=2)
    max_v = max(v for _, v in bars) or 1
    colors = [(15, 118, 110), (30, 64, 175), (180, 83, 9), (109, 40, 217)]
    slot_w = (w - 60) // max(len(bars), 1)
    for i, (lbl, val) in enumerate(bars):
        bh = int((val / max_v) * 150)
        x0 = 36 + i * slot_w
        x1 = x0 + max(30, slot_w - 22)
        y1 = 212
        y0 = y1 - bh
        _fill_rect(buf, w, h, x0, y0, x1, y1, colors[i % len(colors)])
        _draw_text(buf, w, h, x0, y0 - 18, str(val), (15, 23, 42), scale=2)
        _draw_text(buf, w, h, x0, y1 + 10, lbl[:6], (51, 65, 85), scale=2)
    winner = max(bars, key=lambda kv: kv[1])[0]
    return write_png_rgb(w, h, buf), winner


def render_status_table_png(rows, title="LATENCY MS"):
    """rows: list of (name, value_str). Returns (png_bytes, rows)."""
    w, h = 420, 64 + 34 * len(rows)
    buf = bytearray([248, 250, 252] * (w * h))
    _draw_text(buf, w, h, 20, 16, title, (15, 23, 42), scale=2)
    for i, (name, val) in enumerate(rows):
        y = 52 + i * 34
        bg = (241, 245, 249) if i % 2 == 0 else (226, 232, 240)
        _fill_rect(buf, w, h, 16, y, w - 16, y + 28, bg)
        _draw_text(buf, w, h, 26, y + 7, name[:12], (15, 23, 42), scale=2)
        _draw_text(buf, w, h, 270, y + 7, str(val)[:10], (15, 118, 110), scale=2)
    return write_png_rgb(w, h, buf), rows


def png_data_url(png_bytes):
    return "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
