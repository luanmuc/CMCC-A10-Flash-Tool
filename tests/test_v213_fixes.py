# -*- coding: utf-8 -*-
"""v2.1.3 审计修复回归：不碰真实设备，只测失败语义和闸门。"""
import unittest
from types import SimpleNamespace
from unittest import mock

from mtkflash import app as app_mod
from mtkflash.core import FlashError, State
from mtkflash.transport import wait_http_ready


class WaitHttpReadyTest(unittest.TestCase):
    def test_both_endpoints_404_reports_last_error_not_unboundlocal(self):
        with mock.patch.object(
            app_mod, "http_request", return_value=(404, b"")
        ), mock.patch(
            "mtkflash.transport.http_request", return_value=(404, b"")
        ):
            with self.assertRaises(FlashError) as cm:
                wait_http_ready(timeout=0.01)
        self.assertIn("两个端点", str(cm.exception))


class InstallVerifyTest(unittest.TestCase):
    def make_app(self):
        a = object.__new__(app_mod.FlashApp)
        a.log = lambda s: None
        a.var_ssh_pass = mock.Mock()
        a.var_ssh_pass.get.return_value = "pw"
        a._wait_install_ssh = mock.Mock()
        a._install_ssh_host = lambda plan: "192.168.1.1"
        a._check_target_ubi = mock.Mock()
        a._install_boot_id_before = "old-boot"
        return a

    def test_no_password_does_not_wait_180_seconds(self):
        a = object.__new__(app_mod.FlashApp)
        a.var_ssh_pass = mock.Mock()
        a.var_ssh_pass.get.return_value = ""
        a._wait_install_ssh = mock.Mock(side_effect=AssertionError("不能等待 SSH"))
        plan = SimpleNamespace(system=object(), target_layout="ubootmod")
        result = a.install_verify(plan, lambda *a, **k: None)
        self.assertIn("未自动验证", result)

    def test_version_mismatch_fails(self):
        a = self.make_app()
        s = mock.Mock()
        info = SimpleNamespace(
            profile=SimpleNamespace(layout="ubootmod"),
            model="CMCC-A10",
            version="24.10.7",
            recovery=False,
            boot_id="new-boot",
        )
        a._wait_install_ssh.return_value = (s, info)
        plan = SimpleNamespace(
            system=SimpleNamespace(version="25.12.2"),
            target_layout="ubootmod",
            target_ubi_mib=0,
        )
        with self.assertRaises(FlashError) as cm:
            a.install_verify(plan, lambda *a, **k: None)
        self.assertIn("版本", str(cm.exception))
        s.close.assert_called_once()

    def test_same_boot_id_fails(self):
        a = self.make_app()
        s = mock.Mock()
        info = SimpleNamespace(
            profile=SimpleNamespace(layout="ubootmod"),
            model="CMCC-A10",
            version="25.12.2",
            recovery=False,
            boot_id="old-boot",
        )
        a._wait_install_ssh.return_value = (s, info)
        plan = SimpleNamespace(
            system=SimpleNamespace(version="25.12.2"),
            target_layout="ubootmod",
            target_ubi_mib=0,
        )
        with self.assertRaises(FlashError) as cm:
            a.install_verify(plan, lambda *a, **k: None)
        self.assertIn("boot_id", str(cm.exception))

    def test_recovery_shell_is_not_success(self):
        a = self.make_app()
        s = mock.Mock()
        info = SimpleNamespace(
            profile=SimpleNamespace(layout="ubootmod"),
            model="CMCC-A10",
            version="25.12.2",
            recovery=True,
            boot_id="new-boot",
        )
        a._wait_install_ssh.return_value = (s, info)
        plan = SimpleNamespace(
            system=SimpleNamespace(version="25.12.2"),
            target_layout="ubootmod",
            target_ubi_mib=0,
        )
        with self.assertRaises(FlashError) as cm:
            a.install_verify(plan, lambda *a, **k: None)
        self.assertIn("recovery", str(cm.exception))


class TargetUbiTest(unittest.TestCase):
    def test_missing_target_ubi_blocks_when_required(self):
        a = object.__new__(app_mod.FlashApp)
        a.log = lambda s: None
        plan = SimpleNamespace(target_ubi_mib=112)
        info = SimpleNamespace(ubi_size=0, profile=None)
        with self.assertRaises(FlashError) as cm:
            a._check_target_ubi(plan, info, require=True)
        self.assertIn("未读到", str(cm.exception))


class CloseGuardTest(unittest.TestCase):
    def test_main_window_refuses_close_while_busy(self):
        a = object.__new__(app_mod.FlashApp)
        a.sm = SimpleNamespace(busy=True)
        a.root = mock.Mock()
        with mock.patch.object(app_mod.messagebox, "showwarning") as warning:
            a.on_close()
        a.root.destroy.assert_not_called()
        warning.assert_called_once()



class FirmwareCloseTest(unittest.TestCase):
    def test_close_button_refuses_while_busy(self):
        from mtkflash import ui_firmware

        app = SimpleNamespace(sm=SimpleNamespace(busy=True), fw_win=mock.Mock())
        with mock.patch.object(ui_firmware.messagebox, "showwarning") as warning:
            ui_firmware.close(app)
        app.fw_win.destroy.assert_not_called()
        warning.assert_called_once()


class ModelGuardTest(unittest.TestCase):
    def test_model_read_failure_blocks(self):
        a = object.__new__(app_mod.FlashApp)
        a.log = lambda s: None
        s = mock.Mock()
        s.run.side_effect = FlashError("ssh read failed")
        with self.assertRaises(FlashError) as cm:
            a._ensure_cmcc_model(s, "④")
        self.assertIn("型号复核读取失败", str(cm.exception))

    def test_empty_model_blocks(self):
        a = object.__new__(app_mod.FlashApp)
        a.log = lambda s: None
        s = mock.Mock()
        s.run.return_value = (0, "", "")
        with self.assertRaises(FlashError) as cm:
            a._ensure_cmcc_model(s, "④")
        self.assertIn("读不到型号", str(cm.exception))


class FailsafeDecoratorTest(unittest.TestCase):
    def test_restore_runs_even_if_task_raises(self):
        class Host:
            def __init__(self):
                self.restored = []
            def _disable_failsafe_auto_reboot(self):
                return "1"
            def _restore_failsafe_auto_reboot(self, original):
                self.restored.append(original)
            @app_mod._failsafe_guard
            def task(self):
                raise RuntimeError("boom")

        h = Host()
        with self.assertRaises(RuntimeError):
            h.task()
        self.assertEqual(h.restored, ["1"])


class AutoFlashGateTest(unittest.TestCase):
    def test_stock_layout_cancels_auto_flash(self):
        a = object.__new__(app_mod.FlashApp)
        a.sm = SimpleNamespace(
            can=lambda action: True, state=State.UBOOT_READY,
        )
        a.var_model = mock.Mock()
        a.var_model.get.return_value = "CMCC-A10 128MB"
        a.var_confirm = mock.Mock()
        a.detected_layout = "stock"
        a.log = mock.Mock()
        a.run_worker = mock.Mock()
        a.start_flash(auto=True)
        a.run_worker.assert_not_called()
        self.assertTrue(any("取消" in str(c) for c in a.log.call_args_list))


class StockSshCapacityTest(unittest.TestCase):
    def test_mtd_total_does_not_lock_stock_capacity(self):
        a = object.__new__(app_mod.FlashApp)
        a.root = mock.Mock()
        a.root.after.side_effect = lambda delay, fn: fn()
        a.log = lambda s: None
        a.cb_model = mock.Mock()
        a.lbl_nand = mock.Mock()
        a.var_model = mock.Mock()
        a.detected_model = "cmcc_a10_256m"
        info = SimpleNamespace(
            profile=SimpleNamespace(layout="stock", ubi_size=64 * 1024 * 1024),
            nand_mb=128,
            nand_mb_source="mtd_total",
        )
        a._apply_ssh_capacity(info)
        self.assertIsNone(a.detected_model)
        a.var_model.set.assert_called_with("")


class FlashReadPreflightTest(unittest.TestCase):
    def test_missing_flash_read_blocks_before_upload(self):
        a = object.__new__(app_mod.FlashApp)
        a.root = mock.Mock()
        a.bar = mock.Mock()
        a.lbl_status = mock.Mock()
        a.log = lambda s: None
        a.check_cancel = lambda: None
        a.current_md5 = {}
        a.read_file = lambda p: b"ABCD"
        a.detected_layout = None
        a.sm = SimpleNamespace(state=State.INSTALLING)
        a._disable_failsafe_auto_reboot = lambda: "1"
        a._restore_failsafe_auto_reboot = lambda original: None
        a._read_web_layout = lambda: ("CMCC-A10", "ubootmod", 112 * 1024 * 1024)
        with mock.patch.object(app_mod, "read_flash_md5", return_value=(None, "no-endpoint")), \
             mock.patch.object(app_mod, "wait_http_ready", return_value="U-Boot"), \
             mock.patch.object(app_mod, "http_post_multipart") as upload:
            with self.assertRaises(FlashError) as cm:
                a.task_flash("b.bin", "f.bin", write_bl2=False)
        self.assertIn("/flash/read", str(cm.exception))
        upload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
