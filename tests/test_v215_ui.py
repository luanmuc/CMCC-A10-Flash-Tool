# -*- coding: utf-8 -*-
"""v2.1.5 全窗口回归：自适应尺寸 + 内容滚动。

不创建 Tk 窗口，避免回归套件依赖显示器；真正的 Tk 冒烟在
1366×768 下单独跑过（main/TFTP/repair/firmware/console 均可见底部按钮）。
"""
import inspect
import unittest

import mtkflash
from mtkflash import app as app_mod
from mtkflash import ui_firmware
from mtkflash.ui_window import fit_window


class _FakeWindow:
    def __init__(self, width, height):
        self.sw = width
        self.sh = height
        self.geometry_value = ""
        self.min_value = ()
        self.resizable_value = None

    def winfo_screenwidth(self):
        return self.sw

    def winfo_screenheight(self):
        return self.sh

    def geometry(self, value):
        self.geometry_value = value

    def minsize(self, w, h):
        self.min_value = (w, h)

    def resizable(self, w, h):
        self.resizable_value = (w, h)


class FitWindowTest(unittest.TestCase):
    def test_1366x768_fits(self):
        w = _FakeWindow(1366, 768)
        size = fit_window(w, preferred=(1000, 740), minimum=(900, 560))
        self.assertEqual(size, (1000, 648))
        self.assertEqual(w.min_value, (900, 560))
        self.assertEqual(w.resizable_value, (True, True))

    def test_1024x600_clamps_height(self):
        w = _FakeWindow(1024, 600)
        size = fit_window(w, preferred=(1000, 740), minimum=(900, 560))
        self.assertEqual(size, (944, 560))
        self.assertLessEqual(size[0], 1024)
        self.assertLessEqual(size[1], 600)

    def test_tiny_screen_does_not_force_window_offscreen(self):
        w = _FakeWindow(800, 600)
        size = fit_window(w, preferred=(1000, 740), minimum=(900, 560))
        self.assertEqual(size, (780, 560))
        self.assertLessEqual(size[0], 800)
        self.assertLessEqual(size[1], 600)


class AllWindowsWiredTest(unittest.TestCase):
    def test_main_tftp_repair_have_scroll_and_fit(self):
        for fn in (
            app_mod.FlashApp.__init__,
            app_mod.FlashApp.build_ui,
            app_mod.FlashApp.open_tftp_window,
            app_mod.FlashApp.open_repair,
        ):
            src = inspect.getsource(fn)
            if fn.__name__ == "__init__":
                self.assertIn("fit_window", src, fn.__qualname__)
                self.assertIn("make_scrollable", src, fn.__qualname__)
            if fn.__name__ == "build_ui":
                self.assertIn("bind_mousewheel", src, fn.__qualname__)
                self.assertIn("fit_labels", src, fn.__qualname__)
            if fn.__name__ in ("open_tftp_window", "open_repair"):
                self.assertIn("fit_window", src, fn.__qualname__)
                self.assertIn("make_scrollable", src, fn.__qualname__)
                self.assertIn("bind_mousewheel", src, fn.__qualname__)

    def test_firmware_has_scroll_and_fit(self):
        src = inspect.getsource(ui_firmware.open)
        self.assertIn("fit_window", src)
        self.assertIn("make_scrollable", src)
        self.assertIn("bind_mousewheel", src)
        self.assertIn('text="关闭"', src)

    def test_console_has_fit_and_scrolledtext(self):
        src = inspect.getsource(app_mod.FlashApp.open_console)
        self.assertIn("fit_window", src)
        self.assertIn("ScrolledText", src)
        self.assertIn("add_maximize_button", src)

    def test_version_is_215(self):
        self.assertEqual(mtkflash.__version__, "2.1.5")


if __name__ == "__main__":
    unittest.main()
