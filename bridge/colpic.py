"""ColPic image encoder (TJC "ColPic" component, the format used for G-code thumbnails).

Original implementation written for this project from the format description:
  header (32 bytes): u8 3, pad, u32 width, u32 height, u32 98419516, u32 palette bytes, u32 rle bytes
  palette: RGB565 little-endian, up to 1024 entries, addressed as segment(5 bit) * 32 + index(5 bit)
  RLE: 0xE0|seg selects the palette segment; (n<<5)|idx for runs of 1..6; idx, n for runs up to 255
  transport: groups of 3 bytes -> 4 chars, chr(48 + 6-bit value), with '\\' replaced by '~'
"""
import base64
from itertools import groupby

from PIL import Image, ImageColor

MAGIC = 98419516
_B64_ALPHABET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_COLPIC_ALPHABET = bytes(126 if 48 + v == 92 else 48 + v for v in range(64))
_COLPIC_TRANS = bytes.maketrans(_B64_ALPHABET, _COLPIC_ALPHABET)


def _rgb565(r, g, b):
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def encode(img, width, height, background="#1E262C", colors=256):
    """PIL image -> ColPic text. The image is fitted into width x height (aspect kept)."""
    img = img.copy()
    img.thumbnail((width, height))
    rgba = img.convert("RGBA")
    bg = Image.new("RGBA", rgba.size, ImageColor.getrgb(background) + (255,))
    flat = Image.alpha_composite(bg, rgba).convert("RGB")
    q = flat.quantize(colors=colors, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    w, h = q.size
    raw_pal = q.getpalette()[:3 * colors]
    idx_bytes = q.tobytes()
    used = sorted(set(idx_bytes))
    remap = {old: new for new, old in enumerate(used)}
    palette = [_rgb565(*raw_pal[3 * i:3 * i + 3]) for i in used]

    rle = bytearray()
    seg = 0
    for val, grp in groupby(idx_bytes):
        idx = remap[val]
        s, t = idx >> 5, idx & 0x1F
        if s != seg:
            rle.append(0xE0 | s)
            seg = s
        run = len(bytes(grp))
        while run > 255:
            rle.append(t)
            rle.append(255)
            run -= 255
        if run <= 6:
            rle.append((run << 5) | t)
        else:
            rle.append(t)
            rle.append(run)

    pal_bytes = b"".join(c.to_bytes(2, "little") for c in palette)
    header = bytearray(32)
    header[0] = 3
    header[4:8] = w.to_bytes(4, "little")
    header[8:12] = h.to_bytes(4, "little")
    header[12:16] = MAGIC.to_bytes(4, "little")
    header[16:20] = len(pal_bytes).to_bytes(4, "little")
    header[20:24] = len(rle).to_bytes(4, "little")
    data = bytes(header) + pal_bytes + bytes(rle)
    pad = (3 - len(data) % 3) % 3
    if pad:
        data += b"\0" * pad

    return base64.b64encode(data).translate(_COLPIC_TRANS).decode("ascii")


def parse_thumbnail(img, width, height, background="#1E262C"):
    """Compatibility name used by the app."""
    return encode(img, width, height, background)
