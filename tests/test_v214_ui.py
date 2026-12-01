# -*- coding: utf-8 -*-
"""v2.1.4 UI 回归：D 窗口默认尺寸不能超出小屏。"""
import unittest

from mtkflash.ui_install import _window_size


class WindowSizeTest(unittest.TestCase):
    def test_default_does_not_exceed_small_screen(self):
        for screen_w, screen_h in ((1366, 768), (1024, 600), (1920, 1080)):
            with self.subTest(screen=f"{screen_w}x{screen_h}"):
                width, height = _window_size(screen_w, screen_h)
                self.assertLessEqual(width, screen_w)
                self.assertLessEqual(height, screen_h)
                self.assertGreaterEqual(width, 780)
                self.assertGreaterEqual(height, 560)

    def test_old_fixed_height_is_gone(self):
        _width, height = _window_size(1366, 768)
        self.assertLess(height, 940)
        self.assertEqual(height, 648)

    def test_no_screen_info_uses_safe_fallback(self):
        width, height = _window_size(None, "")
        self.assertEqual((width, height), (1000, 648))


if __name__ == "__main__":
    unittest.main()
