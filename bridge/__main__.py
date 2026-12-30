"""python -m bridge --config config.yaml"""
import argparse
import asyncio
import logging
import os
import socket
import time

import yaml

from bridge import colpic
from bridge.fb import XwdFramebuffer
from bridge.tjc import TjcLink
from bridge.touch import X11Touch

log = logging.getLogger("bridge")
CHUNK = 1024


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "offline"


def encode_adaptive(tile_img, w, h, max_chars, initial_colors=64):
    """Encode a tile to ColPic, stepping down palette size until it fits buffsize."""
    candidates = []
    for c in (initial_colors, 32, 16, 8):
        if c <= initial_colors and c not in candidates:
            candidates.append(c)
    encoded = None
    for colors in candidates:
        encoded = colpic.encode(tile_img, w, h, background="#000000", colors=colors)
        if len(encoded) <= max_chars:
            return encoded, colors
    return encoded, candidates[-1]


class TjcX11Bridge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.prefix = cfg.get("tile_prefix", "cp")
        self.buffsize = int(cfg.get("buffsize", 16000))
        self.max_chars = int(self.buffsize * 0.9)
        self.colors = int(cfg.get("colors", 32))
        self.barrier_every = max(1, int(cfg.get("barrier_every", 2)))
        self.poll_period = 1.0 / max(0.5, float(cfg.get("poll_hz", 6)))
        self.dim_seconds = float(cfg.get("dim_seconds", 120))
        self.sleep_seconds = float(cfg.get("sleep_seconds", 300))
        self.dim_level = int(cfg.get("dim_level", 15))
        self.bright_level = int(cfg.get("bright_level", 100))

        bar = cfg.get("bottom_bar") or {}
        self.touch_max_y = bar.get("touch_max_y")
        if self.touch_max_y is not None:
            self.touch_max_y = int(self.touch_max_y)
        self.clock_obj = bar.get("clock_obj") or ""
        self.info_obj = bar.get("info_obj") or ""
        self.slider_obj = bar.get("slider_obj") or ""

        self.tjc = TjcLink(
            cfg["uart"],
            baud=int(cfg.get("baud", 115200)),
            fast_baud=int(cfg.get("fast_baud", 921600)),
            on_event=self.on_panel_event,
        )
        self.fb = XwdFramebuffer(
            cfg.get("fb_file"),
            int(cfg["width"]),
            int(cfg["height"]),
            int(cfg["cols"]),
            int(cfg["rows"]),
            display_name=cfg.get("display", ":99"),
        )
        self.touch = X11Touch(
            cfg.get("display", ":99"),
            int(cfg["width"]),
            int(cfg["height"]),
            rotate=int(cfg.get("rotate", 0)),
        )
        self._last_touch = time.monotonic()
        self._dim_state = "bright"  # bright | dim | sleep
        self._lock = asyncio.Lock()
        self._resyncing = False

    def on_panel_event(self, kind, data):
        if kind == "xy":
            x, y, state = data
            self._last_touch = time.monotonic()
            if self._dim_state != "bright":
                if state == 1:
                    self._dim_state = "bright"
                    asyncio.ensure_future(self.tjc.cmd(f"dim={self.bright_level}"))
                    if self.slider_obj:
                        asyncio.ensure_future(self.tjc.set(self.slider_obj, "val", self.bright_level))
                return  # swallow the wake tap
            if self.touch_max_y is not None and y >= self.touch_max_y:
                # Keep bottom-bar touches on the panel, but release any active X11 drag
                if state == 0 and self.touch._pressed:
                    try:
                        self.touch.handle(x, self.touch_max_y - 1, 0)
                    except Exception:  # noqa: BLE001
                        log.exception("touch release failed")
                return
            try:
                self.touch.handle(x, y, state)
            except Exception:  # noqa: BLE001
                log.exception("touch injection failed")
        elif kind == "overflow":
            if self.barrier_every > 1:
                self.barrier_every = 1
                log.warning("serial buffer overflow (0x24): lowering barrier_every to 1")
        elif kind in ("ready", "desync"):
            log.warning("panel %s: resync", kind)
            asyncio.ensure_future(self.resync())

    async def _init_panel(self):
        await self.tjc.cmd("sendxy=1")
        level = self.bright_level if self._dim_state == "bright" else self.dim_level
        await self.tjc.cmd(f"dim={level}")
        await self.tjc.page("page0")
        if self.clock_obj:
            await self.tjc.set(self.clock_obj, "txt", time.strftime("%H:%M"))
        if self.info_obj:
            await self.tjc.set(self.info_obj, "txt", local_ip())
        if self.slider_obj:
            await self.tjc.set(self.slider_obj, "val", level)
        self.fb.invalidate()

    async def resync(self):
        if self._resyncing:
            return
        self._resyncing = True
        try:
            async with self._lock:
                await asyncio.sleep(0.3)
                await self.tjc.resync()
                await self._init_panel()
        finally:
            self._resyncing = False

    async def _stream_tile(self, idx, encoded, used_colors):
        obj = f"{self.prefix}{idx}"
        log.debug("tile %s: %d chars (%d colors)", obj, len(encoded), used_colors)
        await self.tjc.cmd(f"{obj}.close()")
        total = len(encoded)
        for chunk_idx, i in enumerate(range(0, total, CHUNK), start=1):
            await self.tjc.cmd(f'{obj}.write("{encoded[i:i + CHUNK]}")')
            is_last = (i + CHUNK) >= total
            if is_last or (chunk_idx % self.barrier_every == 0):
                if await self.tjc.barrier(2.0) is None:
                    log.warning("tile %s: panel not answering, aborting frame", obj)
                    return False
        return True

    async def poll_loop(self):
        loop = asyncio.get_event_loop()
        while True:
            t0 = time.monotonic()
            if not self._resyncing and self._dim_state != "sleep":
                try:
                    dirty = self.fb.dirty_tiles()
                except Exception as e:  # noqa: BLE001
                    log.warning("framebuffer read failed: %s", e)
                    dirty = []
                if dirty:
                    # Pre-encode all dirty tiles before freezing the screen with ref_stop
                    prepared = []
                    for idx, tile in dirty:
                        w, h = tile.size
                        encoded, used_colors = await loop.run_in_executor(
                            None, encode_adaptive, tile, w, h, self.max_chars, self.colors
                        )
                        if not encoded:
                            continue
                        if len(encoded) > self.max_chars:
                            log.warning(
                                "tile %s%d exceeds buffer (%d > %d chars), skipping",
                                self.prefix,
                                idx,
                                len(encoded),
                                self.max_chars,
                            )
                            continue
                        prepared.append((idx, encoded, used_colors))
                    if prepared:
                        aborted = False
                        async with self._lock:
                            await self.tjc.cmd("ref_stop")
                            try:
                                for idx, encoded, used_colors in prepared:
                                    if not await self._stream_tile(idx, encoded, used_colors):
                                        aborted = True
                                        break
                            finally:
                                await self.tjc.cmd("ref_star")
                        if aborted:
                            self.fb.invalidate()
                            await self.resync()
            elapsed = time.monotonic() - t0
            await asyncio.sleep(max(0.02, self.poll_period - elapsed))

    async def idle_loop(self):
        while True:
            await asyncio.sleep(1.0)
            try:
                idle = time.monotonic() - self._last_touch
                if self.sleep_seconds > 0 and idle >= self.sleep_seconds and self._dim_state != "sleep":
                    self._dim_state = "sleep"
                    await self.tjc.cmd("dim=0")
                elif self.dim_seconds > 0 and idle >= self.dim_seconds and self._dim_state == "bright":
                    self._dim_state = "dim"
                    await self.tjc.cmd(f"dim={self.dim_level}")
            except Exception:  # noqa: BLE001 - keep loop alive on transient errors
                log.exception("idle_loop error")

    async def clock_loop(self):
        if not self.clock_obj:
            return
        while True:
            await asyncio.sleep(15.0)
            if self._lock.locked() or self._resyncing:
                continue
            try:
                await self.tjc.set(self.clock_obj, "txt", time.strftime("%H:%M"))
            except Exception:  # noqa: BLE001 - keep loop alive on transient errors
                log.exception("clock_loop error")

    async def heartbeat_loop(self):
        while True:
            await asyncio.sleep(5.0)
            if self._lock.locked() or self._resyncing:
                continue
            try:
                dp = await self.tjc.barrier(1.0)
                if dp is None:
                    log.warning("panel silent on heartbeat: resync")
                    await self.resync()
                elif dp != 0:
                    log.warning("panel on page %s, expected 0: resync", dp)
                    await self.resync()
            except Exception:  # noqa: BLE001 - keep loop alive on transient errors
                log.exception("heartbeat_loop error")

    async def run(self):
        await self.tjc.open()
        async with self._lock:
            await self._init_panel()
        await asyncio.gather(
            self.poll_loop(),
            self.idle_loop(),
            self.clock_loop(),
            self.heartbeat_loop(),
        )


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description="Stream an X11 framebuffer (Xvfb) to a TJC UART display.")
    ap.add_argument("--config", default=os.path.join(root, "config.yaml"))
    ap.add_argument("--uart")
    ap.add_argument("--display")
    ap.add_argument("--fb", help="Override fb_file path (e.g. /tmp/test.xwd)")
    ap.add_argument("-v", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.v else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    with open(args.config, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    if args.uart:
        cfg["uart"] = args.uart
    if args.display:
        cfg["display"] = args.display
    if args.fb:
        cfg["fb_file"] = args.fb

    asyncio.run(TjcX11Bridge(cfg).run())


if __name__ == "__main__":
    main()
