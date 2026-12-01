# -*- coding: utf-8 -*-
"""v1.9 内置固件：清单、SHA256、布局兼容矩阵（不碰真实设备）。"""
import os
import tempfile
import unittest

from mtkflash import __version__
from mtkflash.core import FlashError
from mtkflash.firmware import DeviceProfile, check_compatibility, parse_firmware
from mtkflash.firmware_catalog import (
    BuiltinFirmware, load_catalog, resolve_builtin,
)


def device(layout, ubi_mib, nmbm, source="ssh"):
    return DeviceProfile(
        source=source, layout=layout, model="CMCC-A10",
        ubi_size=ubi_mib * 1024 * 1024, nmbm=nmbm,
    )


class BuiltinCatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = load_catalog()

    def test_release_and_entries(self):
        self.assertEqual(__version__, "2.1.5")
        self.assertEqual(self.cat.distribution, "ImmortalWrt")
        self.assertEqual(self.cat.release, "24.10.7 / 25.12.2")
        self.assertEqual(len(self.cat.images), 6)
        self.assertIn("immortalwrt-25.12.2-ubootmod-sysupgrade",
                      {entry.id for entry in self.cat.images})
        self.assertEqual(self.cat.errors, [])
        self.assertFalse(self.cat.layout_available("default"))
        self.assertTrue(self.cat.layout_available("stock"))
        self.assertTrue(self.cat.layout_available("ubootmod"))

    def test_no_default_image_is_pretended(self):
        self.assertEqual(self.cat.by_layout("default"), [])
        self.assertIn("没有 cmcc_a10 default", self.cat.layout_note("default"))

    def test_every_file_sha256_and_size(self):
        for entry in self.cat.images:
            with self.subTest(entry=entry.id):
                path = resolve_builtin(entry)
                self.assertTrue(os.path.isfile(path))
                self.assertEqual(os.path.getsize(path), entry.size)

    def test_recommended_per_layout(self):
        self.assertEqual(self.cat.recommended_for("stock").role, "ssh-sysupgrade")
        self.assertEqual(self.cat.recommended_for("ubootmod").role, "ssh-sysupgrade")
        self.assertIsNone(self.cat.recommended_for("default"))

    def test_bad_hash_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bad.bin")
            with open(path, "wb") as f:
                f.write(b"not the real firmware")
            entry = BuiltinFirmware(
                id="bad", label="bad", file="bad.bin", path=path,
                layout="stock", kind="unknown", role="unknown",
                version="24.10.7", release_date="2026-11-22",
                size=os.path.getsize(path),
                sha256="0" * 64, source_url="", note="", recommended=False,
            )
            with self.assertRaises(FlashError) as cm:
                resolve_builtin(entry)
            self.assertIn("SHA256", str(cm.exception))

    def test_bad_json_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "manifest.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("{not json")
            with self.assertRaises(FlashError):
                load_catalog(path)


class BuiltinCompatibilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = load_catalog()
        cls.images = {e.id: parse_firmware(e.path) for e in cls.cat.images}

    def test_stock_sysupgrade_on_stock_128_and_256(self):
        image = self.images["immortalwrt-24.10.7-stock-sysupgrade"]
        self.assertEqual(image.kind, "openwrt-sysupgrade")
        self.assertEqual(image.layout, "stock")
        for ubi in (64,):
            rep = check_compatibility(device("stock", ubi, True), image)
            self.assertEqual(rep.level, "green", rep)
            self.assertEqual(rep.route, "sysupgrade")

    def test_stock_sysupgrade_rejects_default_and_ubootmod(self):
        image = self.images["immortalwrt-24.10.7-stock-sysupgrade"]
        for layout, ubi, nmbm in (("default", 112, True),
                                  ("default", 114, True),
                                  ("ubootmod", 122, False)):
            rep = check_compatibility(device(layout, ubi, nmbm), image)
            self.assertEqual(rep.level, "red", (layout, rep))

    def test_ubootmod_sysupgrade_on_both_capacities(self):
        image = self.images["immortalwrt-24.10.7-ubootmod-sysupgrade"]
        self.assertEqual(image.kind, "openwrt-sysupgrade")
        self.assertEqual(image.layout, "ubootmod")
        for ubi in (122, 250):
            rep = check_compatibility(device("ubootmod", ubi, False), image)
            self.assertEqual(rep.level, "green", (ubi, rep))
            self.assertEqual(rep.route, "sysupgrade")

    def test_25_12_2_ubootmod_sysupgrade_is_green_on_both_capacities(self):
        image = self.images["immortalwrt-25.12.2-ubootmod-sysupgrade"]
        self.assertEqual(image.kind, "openwrt-sysupgrade")
        self.assertEqual(image.layout, "ubootmod")
        self.assertEqual(image.size, 16671365)
        for ubi in (122, 250):
            rep = check_compatibility(device("ubootmod", ubi, False), image)
            self.assertEqual(rep.level, "green", (ubi, rep))
            self.assertEqual(rep.route, "sysupgrade")

    def test_ubootmod_sysupgrade_rejects_stock_and_default(self):
        image = self.images["immortalwrt-24.10.7-ubootmod-sysupgrade"]
        for layout, ubi, nmbm in (("stock", 64, True),
                                  ("default", 112, True),
                                  ("default", 114, True)):
            rep = check_compatibility(device(layout, ubi, nmbm), image)
            self.assertEqual(rep.level, "red", (layout, rep))

    def test_stock_factory_is_web_ubi_not_ssh_sysupgrade(self):
        image = self.images["immortalwrt-24.10.7-stock-factory"]
        self.assertEqual(image.kind, "ubi")
        web = check_compatibility(device("stock", 64, True, "web"), image)
        self.assertEqual(web.route, "web")
        ssh = check_compatibility(device("stock", 64, True, "ssh"), image)
        self.assertEqual(ssh.route, "unknown")
        self.assertNotEqual(ssh.route, "tftp")

    def test_initramfs_is_tftp_only(self):
        for key in ("immortalwrt-24.10.7-stock-initramfs",
                    "immortalwrt-24.10.7-ubootmod-recovery"):
            image = self.images[key]
            layout = "stock" if "stock" in key else "ubootmod"
            ubi = 64 if layout == "stock" else 122
            rep = check_compatibility(device(layout, ubi, layout == "stock"), image)
            self.assertEqual(rep.level, "yellow", (key, rep))
            self.assertEqual(rep.route, "tftp")

    def test_default_layout_all_red(self):
        for image in self.images.values():
            rep = check_compatibility(device("default", 112, True), image)
            self.assertEqual(rep.level, "red", (image.path, rep))


if __name__ == "__main__":
    unittest.main()
