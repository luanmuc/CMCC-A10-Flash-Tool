# -*- coding: utf-8 -*-
"""v1.8 审计回归：不碰真实串口/路由器，只测协议边界与失败语义。"""
import os
import tempfile
import unittest
from unittest import mock

from mtkflash import app as app_mod
from mtkflash import backup as backup_mod
from mtkflash import envcheck
from mtkflash.core import Action, FlashError, State, StateMachine
from mtkflash.firmware import DeviceProfile, FirmwareInfo, check_compatibility
from mtkflash.images import pick_images
from mtkflash.transport import SerialLink


class FipPacketTest(unittest.TestCase):
    def test_exact_multiple_does_not_send_empty_packet(self):
        class Dummy(SerialLink):
            def __init__(self):
                self.calls = []
                self.cancel_check = None
                self.p = type("P", (), {"timeout": 0})()

            def echo(self, data, timeout=3.0):
                pass

            def bl2_send_fip_packet(self, idx, packet):
                self.calls.append((idx, len(packet)))
                self.assert_nonempty(packet)
                return True

            def assert_nonempty(self, packet):
                if len(packet) == 0:
                    raise AssertionError("sent empty final packet")

            def progress(self, text, percent=None):
                pass

        d = Dummy()
        d.bl2_send_fip(b"x" * 128)
        self.assertEqual(d.calls, [(0, 128)])

        d = Dummy()
        d.bl2_send_fip(b"x" * 129)
        self.assertEqual(sum(n for _, n in d.calls), 129)
        self.assertTrue(all(n > 0 for _, n in d.calls))

    def test_retry_is_bounded(self):
        class Dummy(SerialLink):
            def __init__(self):
                self.cancel_check = None
                self.p = type("P", (), {"timeout": 0})()

            def echo(self, data, timeout=3.0):
                pass

            def bl2_send_fip_packet(self, idx, packet):
                return False

            def progress(self, text, percent=None):
                pass

        d = Dummy()
        with self.assertRaises(FlashError):
            d.bl2_send_fip(b"x" * 128)


class BackupTraversalTest(unittest.TestCase):
    def test_index_file_cannot_escape(self):
        with tempfile.TemporaryDirectory() as td:
            outside = os.path.join(os.path.dirname(td), "outside.bin")
            with open(outside, "wb") as f:
                f.write(b"x")
            idx_path = os.path.join(td, "x-index.json")
            entry = {"file": "../" + os.path.basename(outside)}
            with self.assertRaises(FlashError):
                backup_mod.resolve_entry_file(idx_path, entry)
            os.unlink(outside)

    def test_normal_file_ok(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "a.bin")
            with open(path, "wb") as f:
                f.write(b"x")
            entry = {"file": "a.bin"}
            self.assertEqual(backup_mod.resolve_entry_file(
                os.path.join(td, "x-index.json"), entry), os.path.realpath(path))


class Bl2GoTest(unittest.TestCase):
    def test_go_sends_0x04(self):
        from mtkflash.transport import SerialLink
        d = SerialLink.__new__(SerialLink)
        d.calls = []
        d.cancel_check = None
        d.p = type("P", (), {"timeout": 0})()
        d.progress = lambda *a, **k: None
        d._check_cancel = lambda: None
        d.echo = lambda data, timeout=3.0: d.calls.append(data)
        d.bl2_go()
        self.assertEqual(d.calls, [b"\x04"])


class BootAttemptTest(unittest.TestCase):
    def test_boot_attempt_calls_go_after_fip(self):
        a = app_mod.FlashApp.__new__(app_mod.FlashApp)
        a.check_cancel = lambda: None
        a.last_text = ""
        a.read_file = lambda p: b"BL2"
        calls = []

        class FakeLink:
            def __init__(self, ser, progress, cancel_check=None):
                self.last_text = ""
            def brom_handshake(self): calls.append("hs")
            def brom_get_chip_info(self): calls.append("chip"); return 0x7981
            def brom_set_baud(self, baud): calls.append(("baud", baud))
            def brom_send_da(self, data): calls.append("da")
            def brom_jump64(self): calls.append("jump")
            def wait_for_text(self, needle, timeout=30):
                calls.append(("wait", needle)); return True
            def bl2_handshake(self): calls.append("bl2hs")
            def bl2_version(self): calls.append("ver"); return 0x10
            def bl2_set_baud(self, baud): calls.append(("bl2baud", baud))
            def bl2_send_fip(self, fip): calls.append("fip")
            def bl2_go(self): calls.append("go")

        class Ser:
            baudrate = 115200

        with mock.patch.object(app_mod, "SerialLink", FakeLink):
            a._boot_attempt(Ser(), "b.bin", b"FIP", lambda *x, **k: None, "DDR4")
        self.assertIn("go", calls)
        self.assertLess(calls.index("fip"), calls.index("go"))


class ManifestTest(unittest.TestCase):
    def test_missing_entry_raises_flash_error(self):
        with self.assertRaises(FlashError):
            pick_images({}, "default", "cmcc_a10", "ddr4")


class CompatibilityTest(unittest.TestCase):
    def test_missing_ubi_size_is_yellow_not_green(self):
        dev = DeviceProfile(source="ssh", layout="default", model="CMCC A10",
                            ubi_size=0, nmbm=True)
        img = FirmwareInfo(path="x.bin", size=1000, kind="openwrt-sysupgrade",
                           layout="default", device="cmcc,a10")
        rep = check_compatibility(dev, img)
        self.assertEqual(rep.level, "yellow")
        self.assertTrue(any("ubi" in x.lower() for x in rep.reasons))


class EnvDecodeTest(unittest.TestCase):
    def test_gbk_output_is_not_mojibake(self):
        raw = "适配器 以太网: 192.168.1.2".encode("gbk")
        text = envcheck._decode_console(raw)
        self.assertIn("以太网", text)


class StateTest(unittest.TestCase):
    def test_sysupgrade_failure_returns_idle(self):
        sm = StateMachine()
        sm.state = State.SSH_READY
        sm.begin(Action.FW_SYSUPGRADE)
        self.assertEqual(sm.state, State.FW_SYSUPGRADING)
        sm.end(Action.FW_SYSUPGRADE, False, "no reconnect")
        self.assertEqual(sm.state, State.IDLE)


class HttpTaskTest(unittest.TestCase):
    def setUp(self):
        self._p1 = mock.patch.object(app_mod, "read_web_env", return_value=None)
        self._p2 = mock.patch.object(app_mod, "read_flash_md5", return_value=("0" * 32, "ok"))
        self._p1.start()
        self._p2.start()
        self.addCleanup(self._p1.stop)
        self.addCleanup(self._p2.stop)

    def make_app(self):
        a = object.__new__(app_mod.FlashApp)
        a.root = mock.Mock()
        a.bar = mock.Mock()
        a.lbl_status = mock.Mock()
        a.log = lambda s: None
        a.check_cancel = lambda: None
        a.current_md5 = {}
        a.read_file = lambda p: b"ABCD"
        a.detected_layout = None
        a.sm = type("SM", (), {"state": State.UBOOT_READY})()
        a.var_model = type("V", (), {"get": lambda self: "CMCC-A10 128MB"})()
        return a

    def test_result_failed_is_not_success(self):
        a = self.make_app()
        def req(url, *args, **kwargs):
            if url.endswith("/sysinfo"):
                return 200, b"{}"
            if url.endswith("/result"):
                return 200, b"failed code -19"
            if url.endswith("/last-error"):
                return 200, b'{"code":-19,"error":"write failed"}'
            return 200, b"ok"
        with mock.patch.object(app_mod, "Progress", lambda *a, **k: (lambda *x, **y: None)), \
             mock.patch.object(app_mod, "wait_http_ready", return_value="v"), \
             mock.patch.object(app_mod, "http_post_form", return_value=(200, b"ok")), \
             mock.patch.object(app_mod, "http_post_multipart", return_value=(200, b"4 cb08ca4a7bb5f9683c19133a84872ca7")), \
             mock.patch.object(app_mod, "http_request", side_effect=req), \
             mock.patch.object(
                 app_mod, "post_result",
                 side_effect=lambda **kw: req("http://192.168.1.1/result"),
             ):
            with self.assertRaises(FlashError) as cm:
                a.task_flash("b.bin", "f.bin", write_bl2=False)
            self.assertIn("failed", str(cm.exception))

    def test_result_disconnect_without_error_is_unconfirmed(self):
        a = self.make_app()
        def req(url, *args, **kwargs):
            if url.endswith("/sysinfo"):
                return 200, b"{}"
            if url.endswith("/result"):
                raise FlashError("connection closed")
            if url.endswith("/last-error"):
                return 200, b'{"code":0,"error":""}'
            return 200, b"ok"
        with mock.patch.object(app_mod, "Progress", lambda *a, **k: (lambda *x, **y: None)), \
             mock.patch.object(app_mod, "wait_http_ready", return_value="v"), \
             mock.patch.object(app_mod, "http_post_form", return_value=(200, b"ok")), \
             mock.patch.object(app_mod, "http_post_multipart", return_value=(200, b"4 cb08ca4a7bb5f9683c19133a84872ca7")), \
             mock.patch.object(app_mod, "http_request", side_effect=req), \
             mock.patch.object(
                 app_mod, "post_result",
                 side_effect=lambda **kw: req("http://192.168.1.1/result"),
             ):
            with self.assertRaises(FlashError) as cm:
                a.task_flash("b.bin", "f.bin", write_bl2=False)
            self.assertIn("未确认", str(cm.exception))


    def test_firmware_result_failed_is_not_success(self):
        a = self.make_app()
        def req(url, *args, **kwargs):
            if url.endswith("/sysinfo"):
                return 200, b"{}"
            if url.endswith("/result"):
                return 200, b"failed code -19"
            if url.endswith("/last-error"):
                return 200, b'{"code":-19,"error":"ubi write failed"}'
            return 200, b"ok"
        with mock.patch.object(app_mod, "Progress", lambda *a, **k: (lambda *x, **y: None)), \
             mock.patch.object(app_mod, "wait_http_ready", return_value="v"), \
             mock.patch.object(app_mod, "http_post_form", return_value=(200, b"ok")), \
             mock.patch.object(app_mod, "http_post_multipart", return_value=(200, b"4 cb08ca4a7bb5f9683c19133a84872ca7")), \
             mock.patch.object(app_mod, "http_request", side_effect=req), \
             mock.patch.object(
                 app_mod, "post_result",
                 side_effect=lambda **kw: req("http://192.168.1.1/result"),
             ):
            with self.assertRaises(FlashError) as cm:
                a.task_firmware_upload("f.bin")
            self.assertIn("failed", str(cm.exception))

    def test_firmware_result_disconnect_without_error_is_unconfirmed(self):
        a = self.make_app()
        def req(url, *args, **kwargs):
            if url.endswith("/sysinfo"):
                return 200, b"{}"
            if url.endswith("/result"):
                raise FlashError("connection closed")
            if url.endswith("/last-error"):
                return 200, b'{"code":0,"error":""}'
            return 200, b"ok"
        with mock.patch.object(app_mod, "Progress", lambda *a, **k: (lambda *x, **y: None)), \
             mock.patch.object(app_mod, "wait_http_ready", return_value="v"), \
             mock.patch.object(app_mod, "http_post_form", return_value=(200, b"ok")), \
             mock.patch.object(app_mod, "http_post_multipart", return_value=(200, b"4 cb08ca4a7bb5f9683c19133a84872ca7")), \
             mock.patch.object(app_mod, "http_request", side_effect=req), \
             mock.patch.object(
                 app_mod, "post_result",
                 side_effect=lambda **kw: req("http://192.168.1.1/result"),
             ):
            with self.assertRaises(FlashError) as cm:
                a.task_firmware_upload("f.bin")
            self.assertIn("未确认", str(cm.exception))

    def test_env_set_failure_blocks_multi_part_write(self):
        a = self.make_app()
        with mock.patch.object(app_mod, "Progress", lambda *a, **k: (lambda *x, **y: None)), \
             mock.patch.object(app_mod, "wait_http_ready", return_value="v"), \
             mock.patch.object(app_mod, "http_post_form", return_value=(500, b"save failed")), \
             mock.patch.object(app_mod, "http_request", return_value=(200, b"{}")), \
             mock.patch.object(app_mod, "http_post_multipart") as upload:
            with self.assertRaises(FlashError) as cm:
                a.task_flash("b.bin", "f.bin", write_bl2=True)
            self.assertIn("自动重启", str(cm.exception))
            upload.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class LastErrorFallbackTest(unittest.TestCase):
    def setUp(self):
        self._p1 = mock.patch.object(app_mod, "read_web_env", return_value=None)
        self._p2 = mock.patch.object(app_mod, "read_flash_md5", return_value=("0" * 32, "ok"))
        self._p1.start()
        self._p2.start()
        self.addCleanup(self._p1.stop)
        self.addCleanup(self._p2.stop)

    def test_last_error_read_failure_is_unconfirmed_not_failed(self):
        a = object.__new__(app_mod.FlashApp)
        a.root = mock.Mock()
        a.bar = mock.Mock()
        a.lbl_status = mock.Mock()
        a.log = lambda s: None
        a.check_cancel = lambda: None
        a.current_md5 = {}
        a.read_file = lambda p: b"ABCD"
        a.detected_layout = None
        a.sm = type("SM", (), {"state": State.UBOOT_READY})()
        a.var_model = type("V", (), {"get": lambda self: "CMCC-A10 128MB"})()

        def req(url, *args, **kwargs):
            if url.endswith("/sysinfo"):
                return 200, b"{}"
            if url.endswith("/result"):
                raise app_mod.FlashError("connection closed")
            if url.endswith("/last-error"):
                raise app_mod.FlashError("last-error unavailable")
            return 200, b"ok"

        with mock.patch.object(app_mod, "Progress", lambda *a, **k: (lambda *x, **y: None)), \
             mock.patch.object(app_mod, "wait_http_ready", return_value="v"), \
             mock.patch.object(app_mod, "http_post_form", return_value=(200, b"ok")), \
             mock.patch.object(app_mod, "http_post_multipart", return_value=(200, b"4 cb08ca4a7bb5f9683c19133a84872ca7")), \
             mock.patch.object(app_mod, "http_request", side_effect=req), \
             mock.patch.object(
                 app_mod, "post_result",
                 side_effect=lambda **kw: req("http://192.168.1.1/result"),
             ):
            with self.assertRaises(app_mod.FlashError) as cm:
                a.task_flash("b.bin", "f.bin", write_bl2=False)
            self.assertIn("未确认", str(cm.exception))
            self.assertNotIn("写入失败", str(cm.exception))


class CapacityRuleTest(unittest.TestCase):
    def make_app(self):
        a = object.__new__(app_mod.FlashApp)
        a.root = mock.Mock()
        a.root.after.side_effect = lambda delay, fn: fn()
        a.log = lambda s: None
        a.cb_model = mock.Mock()
        a.lbl_nand = mock.Mock()
        a.var_model = mock.Mock()
        a.detected_model = "cmcc_a10"
        return a

    def test_stock_capacity_is_not_guessed_and_clears_selection(self):
        a = self.make_app()
        a._apply_web_capacity("stock", 64 * 1024 * 1024, "test")
        self.assertIsNone(a.detected_model)
        a.var_model.set.assert_called_with("")
        a.lbl_nand.config.assert_called()

    def test_default_128_capacity_is_locked_to_128(self):
        a = self.make_app()
        a._apply_web_capacity("default", 112 * 1024 * 1024, "test")
        self.assertEqual(a.detected_model, "cmcc_a10")
        a.var_model.set.assert_called_with("CMCC-A10 128MB")


class CapacityPriorityTest(unittest.TestCase):
    def make_app(self):
        a = object.__new__(app_mod.FlashApp)
        a.root = mock.Mock()
        a.root.after.side_effect = lambda delay, fn: fn()
        a.log = lambda s: None
        a.cb_model = mock.Mock()
        a.lbl_nand = mock.Mock()
        a.var_model = mock.Mock()
        a.detected_model = None
        return a

    def test_physical_256_but_default_128_layout_uses_128(self):
        from types import SimpleNamespace
        a = self.make_app()
        info = SimpleNamespace(
            profile=SimpleNamespace(layout="default", ubi_size=112 * 1024 * 1024),
            nand_mb=256,
        )
        a._apply_ssh_capacity(info)
        self.assertEqual(a.detected_model, "cmcc_a10")

    def test_unknown_layout_does_not_guess_from_ubi(self):
        a = self.make_app()
        a._apply_web_capacity("unknown", 112 * 1024 * 1024, "test")
        self.assertIsNone(a.detected_model)
        a.var_model.set.assert_called_with("")


class NoFakeTftpRouteTest(unittest.TestCase):
    def test_factory_from_ssh_is_not_tftp(self):
        dev = DeviceProfile(source="ssh", layout="default", model="CMCC-A10",
                            ubi_size=112 * 1024 * 1024, nmbm=True)
        img = FirmwareInfo(path="factory.bin", size=1000, kind="openwrt-factory",
                           layout="default", device="cmcc,a10")
        rep = check_compatibility(dev, img)
        self.assertNotEqual(rep.route, "tftp")


class EnsureMtdTest(unittest.TestCase):
    def test_missing_mtd_blocks_write(self):
        from mtkflash.transport import ensure_parts_writable
        class S:
            def run(self, cmd, timeout=60):
                return 1, "", "not found"
        with self.assertRaises(FlashError) as cm:
            ensure_parts_writable(S(), [{"name": "fip", "dev": "mtd3"}])
        self.assertIn("mtd", str(cm.exception))
