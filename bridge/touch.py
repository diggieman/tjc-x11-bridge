"""Inject raw TJC UART touch coordinates into an X11 display via XTEST."""
import logging

log = logging.getLogger("touch")


class X11Touch:
    def __init__(self, display_name, width, height, rotate=0):
        self.display_name = display_name
        self.width = width
        self.height = height
        self.rotate = rotate % 360
        self._dpy = None
        self._pressed = False

    def _ensure_display(self):
        if self._dpy is None:
            from Xlib import display

            self._dpy = display.Display(self.display_name)
        return self._dpy

    def _map_xy(self, x, y):
        if self.rotate == 90:
            x, y = self.width - 1 - y, x
        elif self.rotate == 180:
            x, y = self.width - 1 - x, self.height - 1 - y
        elif self.rotate == 270:
            x, y = y, self.height - 1 - x
        x = max(0, min(self.width - 1, int(x)))
        y = max(0, min(self.height - 1, int(y)))
        return x, y

    def handle(self, x, y, state):
        """state: 1 = touch press/down, 0 = touch release/up (TJC 0x67/0x68)."""
        from Xlib import X
        from Xlib.ext import xtest

        dpy = self._ensure_display()
        mx, my = self._map_xy(x, y)
        xtest.fake_input(dpy, X.MotionNotify, x=mx, y=my)
        if state == 1 and not self._pressed:
            self._pressed = True
            xtest.fake_input(dpy, X.ButtonPress, 1)
            log.debug("press (%d, %d)", mx, my)
        elif state == 0 and self._pressed:
            self._pressed = False
            xtest.fake_input(dpy, X.ButtonRelease, 1)
            log.debug("release (%d, %d)", mx, my)
        dpy.sync()
