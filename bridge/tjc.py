"""Async TJC link: paced command writer, value cache, event parser, resync and baud switching."""
import asyncio
import logging
import time

import serial_asyncio

log = logging.getLogger("tjc")
EOL = b"\xff\xff\xff"
BOOT_BAUD = 115200  # Program.s sets this at every panel boot
FAST_BAUD = 921600  # switched at runtime, verified on the TJC4827X243_011C + ZNP-K1 ttyS1

RETURN_CODES = {0x00: "invalid instruction", 0x02: "invalid component", 0x03: "invalid page",
                0x04: "invalid picture", 0x05: "invalid font", 0x06: "invalid file operation",
                0x09: "invalid CRC", 0x11: "invalid baud", 0x12: "invalid waveform id/channel",
                0x1A: "invalid variable", 0x1B: "invalid operation", 0x1C: "assignment failed",
                0x1D: "EEPROM failed", 0x1E: "invalid parameter count", 0x1F: "IO failed",
                0x20: "invalid escape", 0x23: "name too long", 0x24: "serial buffer overflow"}
# fixed-length frames (including the 3-byte terminator)
FRAME_LEN = {0x65: 6, 0x66: 5, 0x67: 9, 0x68: 9, 0x71: 8, 0x86: 4, 0x87: 4, 0x88: 4, 0x89: 4,
             0xFD: 4, 0xFE: 4, 0x01: 4, **{c: 4 for c in RETURN_CODES}}

# The generated project uses the editor default encoding (gb2312): the panel's string
# parser consumes bytes >= 0x80 in pairs. UTF-8 characters of exactly 2 bytes
# (U+0080..U+07FF: accents, degree, guillemets, middle dot) survive; 3-byte ones
# would desynchronise the parser, so they are mapped to safe equivalents.
SAFE_MAP = {"…": "...", "›": "»", "‹": "«", "–": "-", "—": "-", "€": "EUR", "→": "»", "←": "«",
            "’": "'", "‘": "'", "“": '"', "”": '"', "•": "·", "✓": "v"}


def safe_text(s):
    out = []
    for ch in s:
        if ord(ch) < 0x80 or ord(ch) <= 0x7FF:
            out.append(ch)
        else:
            out.append(SAFE_MAP.get(ch, "?"))
    return "".join(out)


class TjcLink:
    def __init__(self, url, baud=BOOT_BAUD, on_event=None, fast_baud=FAST_BAUD):
        self.url, self.baud, self.fast_baud = url, baud, fast_baud
        self.on_event = on_event or (lambda kind, data: None)
        self.reader = self.writer = None
        self.cache = {}
        self.recent = []  # last commands, for error context
        self.errors = []  # timestamps of recent panel errors
        self._wlock = asyncio.Lock()
        self._raw_ready = asyncio.Event()
        self._raw_done = asyncio.Event()
        self._replies = asyncio.Queue()
        self._page_waiters = []
        self._reopening = False

    # ------------------------------------------------------------------ connection
    async def open(self):
        while True:
            try:
                self.reader, self.writer = await serial_asyncio.open_serial_connection(url=self.url,
                                                                                       baudrate=self.baud)
                break
            except Exception as e:  # noqa: BLE001 - serial.SerialException and OSError variants
                log.warning("cannot open %s (%s), retrying", self.url, e)
                await asyncio.sleep(2)
        asyncio.ensure_future(self._read_loop())
        await self.resync()

    async def _reopen(self):
        if self._reopening:
            return
        self._reopening = True
        try:
            try:
                if self.writer is not None:
                    self.writer.close()
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(1)
            self.baud = BOOT_BAUD
            while True:
                try:
                    self.reader, self.writer = await serial_asyncio.open_serial_connection(url=self.url,
                                                                                           baudrate=self.baud)
                    break
                except Exception as e:  # noqa: BLE001 - serial.SerialException and OSError variants
                    log.warning("cannot reopen %s (%s), retrying", self.url, e)
                    await asyncio.sleep(2)
            asyncio.ensure_future(self._read_loop())
            self.on_event("ready", None)  # let the app resync speed and redraw
        finally:
            self._reopening = False

    async def _flush_panel(self):
        """Terminate whatever half command the panel may hold (e.g. bytes sent at a wrong baud)."""
        await self._write(EOL)
        await asyncio.sleep(0.05)
        ser = getattr(self.writer.transport, "serial", None)
        if ser is not None and hasattr(ser, "reset_input_buffer"):
            try:
                ser.reset_input_buffer()
            except Exception:  # noqa: BLE001
                pass

    def _set_host_baud(self, baud):
        ser = getattr(self.writer.transport, "serial", None)
        if ser is not None and hasattr(ser, "baudrate"):
            try:
                ser.baudrate = baud
                ser.reset_input_buffer()
            except Exception as e:  # noqa: BLE001 - socket:// simulator has no real baud rate
                log.debug("baud change ignored: %s", e)
        self.baud = baud

    async def resync(self):
        """Find the panel's current baud, switch to the fast one, return current page id (or None)."""
        candidates = []
        for b in (self.baud, self.fast_baud, BOOT_BAUD):
            if b and b not in candidates:
                candidates.append(b)
        for b in candidates:
            self._set_host_baud(b)
            await self._flush_panel()
            dp = await self.barrier(0.5)
            if dp is not None:
                log.info("panel answering at %d baud (page %d)", b, dp)
                await self.cmd("bkcmd=2")  # report errors only
                await self.cmd("ref_star")  # never leave the screen frozen by an interrupted page build
                if self.fast_baud and b != self.fast_baud:
                    if await self.set_speed(self.fast_baud):
                        dp = await self.barrier(0.5)
                return dp
        log.warning("panel not answering; last commands: %s", self.recent)
        return None

    async def set_speed(self, baud):
        """Switch panel and host UART speed; revert if the panel stops answering."""
        old = self.baud
        await self._write(f"baud={baud}".encode() + EOL)
        await asyncio.sleep(0.1)
        self._set_host_baud(baud)
        await self._flush_panel()
        if await self.barrier(0.5) is not None:
            log.info("UART now %d baud", baud)
            return True
        log.warning("panel did not answer at %d baud, reverting to %d", baud, old)
        self._set_host_baud(old)
        await self._write(f"baud={old}".encode() + EOL)
        return False

    async def barrier(self, timeout=1.0):
        """sendme round-trip: returns once the panel has executed everything queued before it."""
        fut = asyncio.get_event_loop().create_future()
        self._page_waiters.append(fut)
        t0 = time.monotonic()
        try:
            await self._write(b"sendme" + EOL)
            dp = await asyncio.wait_for(fut, timeout)
            if time.monotonic() - t0 > 0.3:
                log.warning("panel slow: sendme took %.2fs", time.monotonic() - t0)
            return dp
        except asyncio.TimeoutError:
            return None
        finally:
            if fut in self._page_waiters:
                self._page_waiters.remove(fut)

    # ------------------------------------------------------------------ writing
    MIN_CMD_GAP = 0.0012  # the panel needs ~0.9 ms per command: don't flood its RX buffer at 921600

    async def _write(self, data):
        async with self._wlock:
            if self.writer is None:
                return
            try:
                self.writer.write(data)
                await self.writer.drain()
            except Exception as e:  # noqa: BLE001 - serial disconnect / OSError mid-write
                log.error("UART write error: %s", e)
                if not self._reopening:
                    asyncio.ensure_future(self._reopen())
                return
            await asyncio.sleep(max(len(data) * 10 / self.baud, self.MIN_CMD_GAP))

    async def cmd(self, s):
        self.recent.append(s)
        del self.recent[:-8]
        log.debug("> %s", s)
        await self._write(s.encode("utf-8") + EOL)

    async def set(self, obj, attr, value):
        """obj.attr=value, skipped if unchanged since the last page load."""
        key = (obj, attr)
        if self.cache.get(key) == value:
            return
        self.cache[key] = value
        if isinstance(value, str):
            # TJC string literals: \" for quotes, \r for line breaks (raw CR/LF bytes break the parser)
            v = safe_text(value).replace('"', '\\"').replace("\r\n", "\\r").replace("\n", "\\r")
            await self.cmd(f'{obj}.{attr}="{v}"')
        else:
            await self.cmd(f"{obj}.{attr}={int(value)}")

    async def vis(self, obj, on):
        key = (obj, "vis")
        if self.cache.get(key, True) == bool(on):
            return
        self.cache[key] = bool(on)
        await self.cmd(f"vis {obj},{int(bool(on))}")

    async def page(self, name):
        self.cache.clear()  # the panel restores design-time values on page change
        await self.cmd(f"page {name}")

    async def wave_add(self, comp_id, ch, values):
        """Bulk-load waveform data with addt (binary transfer)."""
        for i in range(0, len(values), 1024):
            part = bytes(max(0, min(255, int(v))) for v in values[i:i + 1024])
            ok = False
            dp = await self.barrier(1.0)  # page fully loaded before addt
            log.debug("addt %s,%s,%d: barrier -> %s", comp_id, ch, len(part), dp)
            if dp is not None:
                async with self._wlock:  # nothing else may reach the panel until the data is sent
                    self._raw_ready.clear()
                    self._raw_done.clear()
                    self.writer.write(f"addt {comp_id},{ch},{len(part)}".encode() + EOL)
                    await self.writer.drain()
                    try:
                        await asyncio.wait_for(self._raw_ready.wait(), 1.0)
                        ok = True
                        await asyncio.sleep(0.005)
                        self.writer.write(part)
                        await self.writer.drain()
                        # the panel drops commands that arrive before it reports 0xFD (transfer finished)
                        await asyncio.wait_for(self._raw_done.wait(), 1.0)
                    except asyncio.TimeoutError:
                        log.debug("addt: no 0xFE/0xFD within 1s (ok=%s)", ok)
            if not ok:
                log.warning("addt failed, falling back to add")
                for v in part:
                    await self.cmd(f"add {comp_id},{ch},{v}")

    async def get(self, expr, timeout=1.0):
        while not self._replies.empty():
            self._replies.get_nowait()
        await self.cmd(f"get {expr}")
        return await asyncio.wait_for(self._replies.get(), timeout)

    # ------------------------------------------------------------------ reading
    async def _read_loop(self):
        buf = b""
        while True:
            try:
                data = await self.reader.read(256)
            except Exception as e:  # noqa: BLE001 - serial errors after cable glitches
                log.error("UART read error: %s", e)
                data = b""
            if not data:
                log.error("UART closed: reopening")
                asyncio.ensure_future(self._reopen())
                return
            buf += data
            while buf:
                t = buf[0]
                n = FRAME_LEN.get(t)
                if n is None and t != 0x70:
                    # corrupted bytes (line noise, wrong baud): skip to the next byte that can start a
                    # frame instead of dropping everything up to the terminator, which may contain a
                    # valid reply (seen: "bf ff bf bf 66 03 ff ff ff" = noise + sendme answer)
                    j = next((k for k in range(1, len(buf)) if buf[k] in FRAME_LEN or buf[k] == 0x70), None)
                    if j is None:
                        if buf.endswith(EOL) or len(buf) > 512:
                            log.warning("garbage from panel: %s", buf[:16].hex(" "))
                            self._note_error()
                            buf = b""
                        break
                    log.warning("garbage from panel: %s", buf[:j][:16].hex(" "))
                    self._note_error()
                    buf = buf[j:]
                    continue
                if t == 0x70:
                    i = buf.find(EOL)
                    if i < 0:
                        if len(buf) > 512:  # garbage without terminator
                            buf = b""
                        break
                    frame, buf = buf[:i], buf[i + 3:]
                    self._replies.put_nowait(frame[1:].decode("utf-8", "replace"))
                    continue
                if len(buf) < n:
                    break
                frame, buf = buf[:n], buf[n:]
                if not frame.endswith(EOL):  # resync on the next byte
                    buf = frame[1:] + buf
                    continue
                self._dispatch(frame[:-3])

    def _note_error(self):
        now = time.monotonic()
        self.errors = [t for t in self.errors if now - t < 3] + [now]
        if len(self.errors) >= 3:
            self.errors = []
            self.on_event("desync", None)

    def _dispatch(self, f):
        t = f[0]
        if t == 0x65:
            self.on_event("touch", (f[1], f[2]))
        elif t == 0x66:
            for fut in self._page_waiters:
                if not fut.done():
                    fut.set_result(f[1])
            self._page_waiters.clear()
            self.on_event("page", f[1])
        elif t in (0x67, 0x68):
            self.on_event("xy", (int.from_bytes(f[1:3], "big"), int.from_bytes(f[3:5], "big"), f[5]))
        elif t == 0x71:
            self._replies.put_nowait(int.from_bytes(f[1:5], "little", signed=True))
        elif t == 0xFE:
            self._raw_ready.set()
        elif t == 0xFD:
            self._raw_done.set()
        elif t == 0x01:
            self.on_event("ok", None)
        elif t == 0x88:
            self.on_event("ready", None)
        elif t in (0x86, 0x87):
            self.on_event("sleep" if t == 0x86 else "wake", None)
        elif t in RETURN_CODES:
            log.error("panel error 0x%02x %s; recent: %s", t, RETURN_CODES[t], self.recent[-3:])
            if t == 0x24:
                self.on_event("overflow", None)
            self._note_error()
