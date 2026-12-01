# -*- coding: utf-8 -*-
"""v2.1.1 审计修复回归：布局门槛、D 容量、RAM 哈希、回读解析。"""
import hashlib
import json
import unittest
from unittest import mock

from mtkflash.app import layout_gate
from mtkflash.firmware import KIND_LABELS, DeviceProfile
from mtkflash.install_catalog import load_install_catalog, sha256_file
from mtkflash.install_plan import build_install_plan
from mtkflash.transport import read_flash_md5, read_web_env


def dev(layout, ubi_mib, nmbm=False, source="ssh", nand=None):
    return DeviceProfile(
        source=source, layout=layout, model="CMCC-A10",
        ubi_size=ubi_mib * 1024 * 1024, nmbm=nmbm, nand_mb=nand,
    )


class LayoutGateTest(unittest.TestCase):
    def test_ubootmod_blocks_known_non_ubootmod_layouts(self):
        for layout in ("default", "stock", "expand"):
            with self.subTest(layout=layout):
                self.assertEqual(layout_gate("ubootmod", layout), "block")

    def test_ubootmod_unknown_requires_confirmation(self):
        for layout in ("", "unknown", None):
            with self.subTest(layout=layout):
                self.assertEqual(layout_gate("ubootmod", layout), "confirm")

    def test_ubootmod_on_ubootmod_allows(self):
        self.assertEqual(layout_gate("ubootmod", "ubootmod"), "allow")

    def test_default_unknown_allows_and_known_mismatch_confirms(self):
        self.assertEqual(layout_gate("default", ""), "allow")
        self.assertEqual(layout_gate("default", "unknown"), "allow")
        self.assertEqual(layout_gate("default", "ubootmod"), "confirm")


class FirstInstallCapacityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = load_install_catalog()

    def test_d_does_not_infer_capacity_from_known_device(self):
        p = build_install_plan(
            dev("ubootmod", 122, nand=128), "first", "D", "2025",
            capacity=None, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertEqual(p.capacity, 0)
        self.assertTrue(any("手选" in x for x in p.blockers))

    def test_d_manual_capacity_mismatch_blocks(self):
        p = build_install_plan(
            dev("ubootmod", 122, nand=128), "first", "D", "2025",
            capacity=256, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertEqual(p.capacity, 256)
        self.assertTrue(any("更像 128M" in x for x in p.blockers))


class CatalogAssetsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = load_install_catalog()

    def test_ram_bl2_hashes_are_present_and_match(self):
        for boot in self.cat.bootloaders.values():
            with self.subTest(boot=boot.id):
                self.assertRegex(boot.bl2_ram_ddr3_sha256, r"^[0-9a-f]{64}$")
                self.assertRegex(boot.bl2_ram_ddr4_sha256, r"^[0-9a-f]{64}$")
                self.assertEqual(
                    sha256_file(boot.bl2_ram_ddr3_path), boot.bl2_ram_ddr3_sha256
                )
                self.assertEqual(
                    sha256_file(boot.bl2_ram_ddr4_path), boot.bl2_ram_ddr4_sha256
                )

    def test_all_system_kinds_have_labels(self):
        for system in self.cat.systems.values():
            fw = self.cat.firmware_by_id(system.firmware_id)
            with self.subTest(system=system.id):
                if fw is None:
                    self.assertFalse(system.available)
                    continue
                self.assertIn(fw.kind, KIND_LABELS)


class FlashReadbackTest(unittest.TestCase):
    def test_read_flash_md5_assembles_chunks(self):
        blob = bytes((i * 7) % 251 for i in range(300000))
        calls = []

        def fake_post(url, fields, timeout=20):
            calls.append(dict(fields))
            index = int(fields["chunk"])
            start = index * 256 * 1024
            piece = blob[start:start + 256 * 1024]
            return 200, json.dumps({
                "ok": True, "start": "0x0", "end": hex(len(blob)),
                "size": len(piece), "data": piece.hex(),
            }).encode()

        with mock.patch("mtkflash.transport.http_post_form", side_effect=fake_post):
            got, status = read_flash_md5("bl2", len(blob))
        self.assertEqual(status, "ok")
        self.assertEqual(got, hashlib.md5(blob).hexdigest())
        self.assertEqual([c["chunk"] for c in calls], ["0", "1"])
        self.assertTrue(all(c["target"] == "bl2" for c in calls))

    def test_read_flash_md5_reports_missing_endpoint(self):
        with mock.patch("mtkflash.transport.http_post_form", return_value=(404, b"not found")):
            got, status = read_flash_md5("fip", 1024)
        self.assertIsNone(got)
        self.assertEqual(status, "no-endpoint")

    def test_read_web_env_parses_value(self):
        body = b"bootdelay=2\nmtd_layout=ubootmod\nmtd_layout_label=ubootmod\n"
        with mock.patch("mtkflash.transport.http_request", return_value=(200, body)):
            self.assertEqual(read_web_env("mtd_layout"), "ubootmod")
            self.assertEqual(read_web_env("mtd_layout_label"), "ubootmod")
            self.assertIsNone(read_web_env("not_there"))


if __name__ == "__main__":
    unittest.main()
