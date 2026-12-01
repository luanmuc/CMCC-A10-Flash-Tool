# -*- coding: utf-8 -*-
"""v2.0 整套安装：清单、方案解析、阻断规则（不碰真实设备）。"""
import os
import tempfile
import unittest

from mtkflash import __version__
from mtkflash.core import Action, State, StateMachine
from mtkflash.firmware import DeviceProfile
from mtkflash.install_catalog import load_install_catalog
from mtkflash.install_plan import build_install_plan, format_plan


def dev(layout, ubi_mib, nmbm, source="ssh", nand=None):
    return DeviceProfile(
        source=source, layout=layout, model="CMCC-A10",
        ubi_size=ubi_mib * 1024 * 1024, nmbm=nmbm, nand_mb=nand,
    )


class InstallCatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = load_install_catalog()

    def test_version_and_catalog(self):
        self.assertEqual(__version__, "2.1.5")
        self.assertEqual(self.cat.errors, [])
        self.assertEqual(set(self.cat.plans), {"A", "B", "C", "D"})
        self.assertIn("default-sp2-128m", self.cat.bootloaders)
        self.assertIn("ubootmod-2025-256m", self.cat.bootloaders)
        self.assertIn("ubootmod-first-128m", self.cat.bootloaders)
        self.assertEqual(
            [entry.id for entry in self.cat.system_entries(self.cat.plans["D"])],
            ["ubootmod-first-system", "ubootmod-25.12.2-system"],
        )

    def test_all_boot_files_exist(self):
        for boot in self.cat.bootloaders.values():
            with self.subTest(boot=boot.id):
                self.assertTrue(os.path.isfile(boot.fip_path))
                if boot.write_bl2:
                    self.assertTrue(os.path.isfile(boot.bl2_path))
                self.assertTrue(os.path.isfile(boot.bl2_ram_ddr3_path))
                self.assertTrue(os.path.isfile(boot.bl2_ram_ddr4_path))

    def test_a_has_only_sp2(self):
        self.assertEqual(self.cat.atf_options(self.cat.plans["A"], 128), ["SP2"])
        # 256M 没有支持 stock 的成品 FIP，A 不提供 256M 组合。
        self.assertEqual(self.cat.atf_options(self.cat.plans["A"], 256), [])

    def test_b_has_sp1_and_sp2(self):
        self.assertEqual(self.cat.atf_options(self.cat.plans["B"], 128), ["SP1", "SP2"])
        self.assertEqual(self.cat.atf_options(self.cat.plans["B"], 256), ["SP1", "SP2"])


class InstallPlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = load_install_catalog()


    def test_install_not_allowed_from_running_system(self):
        sm = StateMachine()
        sm.state = State.SSH_READY
        self.assertFalse(sm.can(Action.INSTALL))
        sm.state = State.UBOOT_READY
        self.assertTrue(sm.can(Action.INSTALL))

    def test_a_layout_from_default_is_valid(self):
        p = build_install_plan(
            dev("default", 112, True, nand=128), "layout", "A", "SP2",
            capacity=128, catalog=self.cat,
        )
        self.assertTrue(p.executable, p.blockers)
        self.assertEqual(p.source_layout, "default")
        self.assertEqual(p.target_layout, "stock")
        self.assertEqual(p.system.firmware_id, "immortalwrt-24.10.7-stock-factory")
        self.assertEqual(p.env_updates, {"mtd_layout": "stock"})
        self.assertIn("write_boot", [s.key for s in p.steps])
        self.assertNotIn("bl2", p.blockers)


    def test_a_stock_on_256_is_blocked(self):
        # 作者 256M default FIP 是固定 230M，没有 multi-layout；不能假装能切 stock。
        p = build_install_plan(
            dev("default", 230, True, nand=256), "layout", "A", "SP2",
            capacity=256, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertTrue(any("没有 256M" in x for x in p.blockers))

    def test_a_full_from_stock_is_valid(self):
        p = build_install_plan(
            dev("stock", 64, True, source="web", nand=128), "full", "A", "SP2",
            capacity=128, catalog=self.cat,
        )
        self.assertTrue(p.executable, p.blockers)
        self.assertEqual(p.capacity, 128)

    def test_a_full_cross_layout_is_blocked(self):
        p = build_install_plan(
            dev("default", 112, True, source="web", nand=128), "full", "A", "SP2",
            capacity=128, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertTrue(any("布局转换" in x for x in p.blockers))

    def test_boot_only_cross_layout_is_blocked(self):
        p = build_install_plan(
            dev("default", 112, True, nand=128), "boot_only", "A", "SP2",
            capacity=128, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertTrue(any("只换引导不能跨布局" in x for x in p.blockers))

    def test_a_sp1_is_not_fake(self):
        p = build_install_plan(
            dev("stock", 64, True, nand=128), "full", "A", "SP1",
            capacity=128, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertTrue(any("没有 128M / SP1" in x for x in p.blockers))

    def test_b_without_default_system_is_blocked(self):
        p = build_install_plan(
            dev("default", 112, True, nand=128), "full", "B", "SP2",
            capacity=128, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertTrue(any("自编 default" in x for x in p.blockers))

    def test_c_on_non_ubootmod_is_blocked(self):
        p = build_install_plan(
            dev("stock", 64, True, nand=128), "full", "C", "2025",
            capacity=128, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertTrue(any("ubootmod BL2" in x for x in p.blockers))


    def test_c_boot_only_with_unknown_ubi_needs_explicit_capacity(self):
        # ubootmod 网页 /sysinfo 是 -(ubi)，读不到固定大小；C 只写 FIP，
        # 必须允许手选容量，但要有明确警告。
        p = build_install_plan(
            dev("ubootmod", 0, False, source="web", nand=None), "boot_only", "C", "2025",
            capacity=128, catalog=self.cat,
        )
        self.assertTrue(p.executable, p.blockers)
        self.assertTrue(any("读不到 ubootmod 的 ubi" in x for x in p.warnings))
        self.assertFalse(p.boot.write_bl2)

    def test_c_on_ubootmod_is_valid(self):
        p = build_install_plan(
            dev("ubootmod", 250, False, nand=256), "full", "C", "2025",
            capacity=256, catalog=self.cat,
        )
        self.assertTrue(p.executable, p.blockers)
        self.assertEqual(p.system.transport, "ssh")
        self.assertFalse(p.boot.write_bl2)


    def test_d_first_install_unknown_device_is_valid(self):
        p = build_install_plan(
            None, "first", "D", "2025", capacity=128, catalog=self.cat,
        )
        self.assertTrue(p.executable, p.blockers)
        self.assertTrue(p.first_install)
        self.assertEqual(p.target_layout, "ubootmod")
        self.assertEqual(p.source_layout, "unknown")
        self.assertTrue(p.boot.write_bl2)
        self.assertEqual(p.boot.bl2, "immortalwrt-24.10.7-mediatek-filogic-cmcc_a10-ubootmod-preloader.bin")
        self.assertEqual(p.boot.fip, "fip-cmcc_a10-128m-ubootmod.bin")
        self.assertIsNotNone(p.recovery_image)
        self.assertEqual(p.recovery_image.firmware_id, "immortalwrt-24.10.7-ubootmod-recovery")
        self.assertEqual(p.ssh_host, "192.168.1.1")
        keys = [s.key for s in p.steps]
        self.assertEqual(
            keys,
            ["preflight", "backup", "boot", "write_boot", "env", "reboot",
             "recovery", "erase_ubi", "system", "verify"],
        )

    def test_d_first_install_from_stock_and_256_is_valid(self):
        # D 不依赖当前布局；按手选容量走 256M 首刷，不拿当前 64M ubi 反推。
        p = build_install_plan(
            dev("stock", 64, True, source="web", nand=256), "first", "D", "2025",
            capacity=256, catalog=self.cat,
        )
        self.assertTrue(p.executable, p.blockers)
        self.assertEqual(p.capacity, 256)
        self.assertEqual(p.boot.id, "ubootmod-first-256m")
        self.assertEqual(p.target_ubi_mib, 250)

    def test_d_can_select_25_12_2_system(self):
        p = build_install_plan(
            None, "first", "D", "2025", capacity=128, catalog=self.cat,
            system_id="ubootmod-25.12.2-system",
        )
        self.assertTrue(p.executable, p.blockers)
        self.assertEqual(p.system.firmware_id,
                         "immortalwrt-25.12.2-ubootmod-sysupgrade")
        self.assertEqual(p.system.version, "25.12.2")
        # D 的 recovery 仍然固定 24.10.7；最终系统才换 25.12.2。
        self.assertEqual(p.recovery_image.firmware_id,
                         "immortalwrt-24.10.7-ubootmod-recovery")
        self.assertEqual(p.steps[-2].key, "system")
        self.assertEqual(p.steps[-1].key, "verify")

    def test_d_rejects_unknown_system_id(self):
        p = build_install_plan(
            None, "first", "D", "2025", capacity=128, catalog=self.cat,
            system_id="not-in-d-list",
        )
        self.assertFalse(p.executable)
        self.assertTrue(any("没有系统条目" in x for x in p.blockers))

    def test_d_requires_capacity_and_first_mode(self):
        p = build_install_plan(
            None, "first", "D", "2025", capacity=None, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertTrue(any("NAND 容量未确认" in x for x in p.blockers))
        with self.assertRaises(Exception):
            build_install_plan(None, "full", "D", "2025", capacity=128, catalog=self.cat)

    def test_d_plan_format_mentions_recovery_and_bl2(self):
        p = build_install_plan(
            dev("unknown", 0, None, source="web"), "first", "D", "2025",
            capacity=128, catalog=self.cat,
        )
        text = format_plan(p)
        self.assertIn("首刷恢复", text)
        self.assertIn("ubootmod-preloader", text)
        erase = [s for s in p.steps if s.key == "erase_ubi"]
        self.assertEqual(len(erase), 1)
        self.assertIn("清空 UBI", erase[0].title)

    def test_capacity_mismatch_with_default_ubi_is_blocked(self):
        p = build_install_plan(
            dev("default", 112, True, nand=256), "full", "B", "SP2",
            capacity=256, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertTrue(any("ubi 对应 128M" in x for x in p.blockers))

    def test_unknown_capacity_is_blocked(self):
        p = build_install_plan(
            dev("stock", 64, True, nand=None), "full", "A", "SP2",
            capacity=None, catalog=self.cat,
        )
        self.assertFalse(p.executable)
        self.assertTrue(any("NAND 容量未确认" in x for x in p.blockers))


    def test_b_with_custom_default_system_can_run(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "my-default-factory.bin")
            with open(path, "wb") as f:
                f.write(b"UBI#" + b"0" * 128)
            p = build_install_plan(
                dev("default", 112, True, nand=128), "full", "B", "SP2",
                capacity=128, custom_system_path=path, catalog=self.cat,
            )
        self.assertTrue(p.executable, p.blockers)
        self.assertFalse(p.system.official)
        self.assertEqual(p.system.layout, "default")



    def test_b_256_fixed_fip_manual_capacity_is_warned_not_faked(self):
        # 256M 固定 mtdparts FIP 的 /sysinfo 没有 ubi；网页读不到容量时只能手选。
        p = build_install_plan(
            dev("default", 0, True, nand=None), "boot_only", "B", "SP2",
            capacity=256, catalog=self.cat,
        )
        self.assertTrue(p.executable, p.blockers)
        self.assertEqual(p.capacity, 256)
        self.assertEqual(p.target_ubi_mib, 230)
        self.assertTrue(any("读不到 default 的 ubi 大小" in x for x in p.warnings))

    def test_format_plan_contains_blockers(self):
        p = build_install_plan(
            dev("stock", 64, True, nand=128), "full", "B", "SP2",
            capacity=128, catalog=self.cat,
        )
        text = format_plan(p)
        self.assertIn("结论：红", text)
        self.assertIn("自编 default", text)


class InstallRunnerDispatchTest(unittest.TestCase):
    def test_d_dispatch_includes_recovery_and_erase(self):
        from mtkflash.install_runner import InstallRunner

        cat = load_install_catalog()
        plan = build_install_plan(None, "first", "D", "2025", capacity=128, catalog=cat)
        calls = []

        class Host:
            def __getattr__(self, name):
                if name.startswith("install_"):
                    def run(*args):
                        calls.append(name)
                        return name
                    return run
                raise AttributeError(name)

        runner = InstallRunner(Host(), plan)
        for step in plan.steps:
            runner._dispatch(step)
        self.assertIn("install_recovery", calls)
        self.assertIn("install_erase_ubi", calls)
        self.assertEqual(calls[-1], "install_verify")


if __name__ == "__main__":
    unittest.main()

class InstallHostRulesTest(unittest.TestCase):
    def test_a_default_to_stock_checks_source_then_target(self):
        from types import SimpleNamespace
        from mtkflash.app import FlashApp
        from mtkflash.core import FlashError

        host = SimpleNamespace(_install_actual_capacity=lambda info: 128)
        plan = SimpleNamespace(source_layout="default", target_layout="stock", capacity=128)
        old = SimpleNamespace(layout="default")
        FlashApp._check_install_actual(host, plan, old, plan.source_layout)
        with self.assertRaises(FlashError):
            FlashApp._check_install_actual(host, plan, old, plan.target_layout)
        stock = SimpleNamespace(layout="stock")
        FlashApp._check_install_actual(host, plan, stock, plan.target_layout)

    def test_a_source_capacity_mismatch_blocks(self):
        from types import SimpleNamespace
        from mtkflash.app import FlashApp
        from mtkflash.core import FlashError

        host = SimpleNamespace(_install_actual_capacity=lambda info: 256)
        plan = SimpleNamespace(source_layout="stock", target_layout="stock", capacity=128)
        info = SimpleNamespace(layout="stock")
        with self.assertRaises(FlashError):
            FlashApp._check_install_actual(host, plan, info, plan.source_layout)
