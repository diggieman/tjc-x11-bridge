#!/usr/bin/env python3
"""Generate a test XWD v7 framebuffer (no X11 required) for tjc-x11-bridge.

Usage:
  ./venv/bin/python test_fb.py --out /tmp/test.xwd
  ./venv/bin/python test_fb.py --out /tmp/test.xwd --animate --interval 1.0
"""
import argparse
import os
import struct
import time

from PIL import Image, ImageDraw

COLORS = [
    (220, 60, 60),
    (60, 200, 90),
    (60, 140, 235),
    (240, 190, 40),
]


def draw_frame(width, height, cols, rows, tick=None):
    img = Image.new("RGB", (width, height), (25, 35, 45))
    d = ImageDraw.Draw(img)
    tw = width // cols
    th = height // rows

    for r in range(rows):
        for c in range(cols):
            idx = r * cols + c
            x0 = c * tw
            y0 = r * th
            x1 = (width - 1) if c == cols - 1 else (x0 + tw - 1)
            y1 = (height - 1) if r == rows - 1 else (y0 + th - 1)
            accent = COLORS[idx % len(COLORS)]
            d.rectangle([x0 + 2, y0 + 2, x1 - 2, y1 - 2], outline=(0, 200, 255), width=2)
            d.rectangle([x0 + 6, y0 + 6, x1 - 6, y0 + 16], fill=accent)
            d.text((x0 + (tw // 2) - 10, y0 + (th // 2) - 6), f"cp{idx}", fill=(255, 255, 255))

    if tick is not None:
        clock = time.strftime("%H:%M:%S")
        d.rectangle([10, height - 34, 110, height - 10], fill=(15, 20, 26), outline=(0, 200, 255))
        d.text((24, height - 28), clock, fill=(255, 255, 255))
        bar_w = 60
        pos = (tick * 24) % max(1, width - bar_w - 16)
        d.rectangle([8 + pos, height - 24, 8 + pos + bar_w, height - 18], fill=(255, 160, 0))

    return img


def write_xwd(path, img):
    w, h = img.size
    hdr = bytearray(100)
    struct.pack_into(">6I", hdr, 0, 100, 7, 2, 24, w, h)  # XWD v7, ZPixmap, depth 24
    struct.pack_into(">I", hdr, 44, 32)                   # bits_per_pixel = 32
    struct.pack_into(">I", hdr, 48, w * 4)                # bytes_per_line
    struct.pack_into(">3I", hdr, 56, 0xFF0000, 0x00FF00, 0x0000FF)  # BGRX
    struct.pack_into(">I", hdr, 76, 0)                    # ncolors = 0

    tmp = f"{path}.tmp"
    with open(tmp, "wb") as f:
        f.write(hdr)
        f.write(img.tobytes("raw", "BGRX"))
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description="Write a test XWD v7 framebuffer file (no X11 required).")
    ap.add_argument("--out", default="/tmp/test.xwd")
    ap.add_argument("--width", type=int, default=480)
    ap.add_argument("--height", type=int, default=240)
    ap.add_argument("--cols", type=int, default=4)
    ap.add_argument("--rows", type=int, default=2)
    ap.add_argument("--animate", action="store_true", help="Continuously update clock and moving bar")
    ap.add_argument("--interval", type=float, default=1.0, help="Seconds between frames when animating")
    args = ap.parse_args()

    out_dir = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(out_dir, exist_ok=True)

    if not args.animate:
        img = draw_frame(args.width, args.height, args.cols, args.rows)
        write_xwd(args.out, img)
        print(f"Wrote {args.out} ({args.width}x{args.height}, {args.cols}x{args.rows} tiles)")
        return

    tick = 0
    print(f"Animating {args.out} every {args.interval}s (Ctrl+C to stop)")
    try:
        while True:
            img = draw_frame(args.width, args.height, args.cols, args.rows, tick=tick)
            write_xwd(args.out, img)
            tick += 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
