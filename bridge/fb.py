"""Zero-copy XWD framebuffer reader (Xvfb -fbdir) with Xlib fallback and dirty-tile diffing."""
import hashlib
import logging
import mmap
import os
import struct

from PIL import Image

log = logging.getLogger("fb")


def _xwd_to_rgb(buf, target_w, target_h):
    """Parse a big-endian XWD v7 buffer into a Pillow RGB image."""
    hdr_sz, version, _pixmap_fmt, _depth, w, h = struct.unpack_from(">6I", buf, 0)
    if version != 7:
        raise ValueError(f"unsupported XWD version {version}")
    bpp = struct.unpack_from(">I", buf, 44)[0]
    bpl = struct.unpack_from(">I", buf, 48)[0]
    r_mask, g_mask, b_mask = struct.unpack_from(">3I", buf, 56)
    ncolors = struct.unpack_from(">I", buf, 76)[0]

    offset = hdr_sz + ncolors * 12
    raw = bytes(buf[offset : offset + bpl * h])

    if bpp == 32:
        raw_mode = "BGRX" if b_mask == 0x0000FF else "RGBX"
        img = Image.frombytes("RGB", (w, h), raw, "raw", raw_mode, bpl, 1)
    elif bpp == 24:
        raw_mode = "BGR" if b_mask == 0x0000FF else "RGB"
        img = Image.frombytes("RGB", (w, h), raw, "raw", raw_mode, bpl, 1)
    else:
        raise ValueError(f"unsupported XWD bits_per_pixel={bpp}")

    if img.size != (target_w, target_h):
        img = img.resize((target_w, target_h), Image.BILINEAR)
    return img


class XwdFramebuffer:
    def __init__(self, fb_file, width, height, cols, rows, display_name=":99"):
        self.fb_file = fb_file
        self.width = width
        self.height = height
        self.cols = cols
        self.rows = rows
        self.display_name = display_name
        self._hashes = {}
        self._xlib_dpy = None
        self._xlib_root = None

    def invalidate(self):
        """Clear cached tile hashes so the next poll redraws every tile."""
        self._hashes.clear()

    def _read_xwd(self):
        with open(self.fb_file, "rb") as f:
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                return _xwd_to_rgb(mm, self.width, self.height)

    def _read_xlib(self):
        from Xlib import X, display

        if self._xlib_dpy is None:
            self._xlib_dpy = display.Display(self.display_name)
            self._xlib_root = self._xlib_dpy.screen().root
        geo = self._xlib_root.get_geometry()
        raw = self._xlib_root.get_image(0, 0, geo.width, geo.height, X.ZPixmap, 0xFFFFFFFF)
        img = Image.frombytes("RGB", (geo.width, geo.height), raw.data, "raw", "BGRX")
        if img.size != (self.width, self.height):
            img = img.resize((self.width, self.height), Image.BILINEAR)
        return img

    def read_frame(self):
        if self.fb_file and os.path.exists(self.fb_file):
            return self._read_xwd()
        return self._read_xlib()

    def dirty_tiles(self):
        """Return list of (tile_index, tile_pil_image) for tiles changed since last read."""
        img = self.read_frame()
        tw = self.width // self.cols
        th = self.height // self.rows
        dirty = []
        for r in range(self.rows):
            for c in range(self.cols):
                idx = r * self.cols + c
                x0 = c * tw
                y0 = r * th
                x1 = self.width if c == self.cols - 1 else x0 + tw
                y1 = self.height if r == self.rows - 1 else y0 + th
                tile = img.crop((x0, y0, x1, y1))
                digest = hashlib.blake2b(tile.tobytes(), digest_size=8).digest()
                if self._hashes.get(idx) != digest:
                    self._hashes[idx] = digest
                    dirty.append((idx, tile))
        return dirty
