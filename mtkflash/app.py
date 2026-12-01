# -*- coding: utf-8 -*-
"""界面层：Tk 界面 + 用例编排；所有状态变化都走 core.StateMachine。"""
import ipaddress
import json
import os
import queue
import re
import shlex
import shutil
import socket
import sys
import threading
import tempfile
import time
import traceback
from datetime import datetime
from functools import wraps

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # pragma: no cover
    serial = None
    list_ports = None

def _failsafe_guard(fn):
    """临时关闭 U-Boot 自动重启，并在函数结束/失败后恢复原值。

    写入 BL2/FIP 或网页写系统时，U-Boot 的自动重启会让 /result 连接提前断开；
    但把它永久改成 0 是未声明的持久化副作用。这个装饰器保证无论成功、失败
    还是异常，都尝试把原值写回去。
    """
    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        # _disable 已经读取原值后再写 0；如果写 0 的 HTTP 响应丢失，
        # 不能因为异常就把设备永久留在 failsafe_auto_reboot=0。
        self._failsafe_restored = False
        self._failsafe_original = None
        try:
            original = self._disable_failsafe_auto_reboot()
        except Exception:
            self._restore_failsafe_auto_reboot(
                getattr(self, "_failsafe_original", None)
            )
            raise
        self._failsafe_original = original
        try:
            return fn(self, *args, **kwargs)
        finally:
            self._restore_failsafe_auto_reboot(original)
    return wrapper

from .core import (
    APP_TITLE, BASE_DIR, IMAGE_DIR, PROFILES, FlashError,
    Action, State, StateMachine,
)
from .transport import (
    SerialLink, SshSession, http_request, http_post_empty, http_post_multipart,
    http_post_form, post_result, read_flash_md5, read_web_env,
    parse_mtd_table, find_part, part_label, wait_http_ready, wait_http_down,
    detect_nand_from_mtd_list, select_part,
    mtd_part_writable, ensure_parts_writable, unlock_mtd_write,
)
from .envcheck import (
    collect_env_report, is_admin, list_windows_ipv4, apply_dhcp, elevate_fix_dhcp,
)
from .images import load_manifest, pick_images as pick_image_files, read_image, md5_data
from .firmware import (
    check_compatibility, profile_from_parts, layout_from_text,
    layout_from_parts, ubi_size_from_mtdparts, parse_firmware,
)
from .firmware_catalog import resolve_builtin
from .inspect import inspect_ssh, inspect_web
from . import ui_firmware
from . import ui_install
from .ui_window import (
    add_maximize_button, bind_mousewheel, fit_labels, fit_window, make_scrollable,
    toggle_maximize,
)
from .install_plan import format_plan
from .install_runner import InstallRunner
from .tftp import TftpServer
from . import backup as backup_mod


class _DdrMismatch(FlashError):
    """仅用于 ① 的 DDR 尝试失败：可以提示用户重新上电后换另一种 RAM BL2。"""


def _version_matches(expected, actual):
    """版本匹配必须看数字边界，不能被 24.10.7 vs 24.10.70 之类误判。"""
    expected = str(expected or "").strip()
    actual = str(actual or "").strip()
    if not expected or not actual:
        return False
    return bool(re.search(r"(?<!\d)" + re.escape(expected) + r"(?!\d)", actual))


def layout_gate(variant, detected):
    """②/④ 写 FIP 前的布局门槛。

    ubootmod FIP 只写 FIP、不写 BL2：
      - 已确认是 ubootmod：允许；
      - 已确认是 default/stock：硬拒绝，避免新 FIP+旧 BL2；
      - 布局未知：要求用户明确确认，不能静默放行。
    default 变体：布局未知放行；已知布局不同则要求确认（default 也支持 stock）。
    """
    variant = str(variant or "")
    detected = str(detected or "")
    if variant == "ubootmod":
        if detected == "ubootmod":
            return "allow"
        if detected in ("default", "stock", "expand"):
            return "block"
        return "confirm"
    if not detected or detected == "unknown":
        return "allow"
    if detected == variant:
        return "allow"
    return "confirm"


class Progress:
    def __init__(self, root, log, bar=None, label=None):
        self.root = root
        self.log = log
        self.bar = bar
        self.label = label

    def __call__(self, text, percent=None):
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log(f"[{stamp}] {text}\n")
        if percent is not None and self.bar is not None:
            pct = max(0, min(100, percent))
            self.root.after(0, lambda: self.bar.configure(value=pct))
            if self.label is not None:
                self.root.after(0, lambda: self.label.config(text=f"{text}  ({pct}%)"))

class FlashApp:
    def __init__(self, root):
        self.root = root
        self.root.title(APP_TITLE)
        fit_window(self.root, preferred=(1000, 740), minimum=(900, 560))
        self.root.bind("<F11>", lambda _event: toggle_maximize(self.root))
        self.main_footer = ttk.Frame(self.root)
        self.main_footer.pack(side="bottom", fill="x")
        ttk.Separator(self.root, orient="horizontal").pack(side="bottom", fill="x")
        self.main_scroll_host = ttk.Frame(self.root)
        self.main_scroll_host.pack(fill="both", expand=True)
        self.main_canvas, self.main_body = make_scrollable(self.main_scroll_host)

        self.log_queue = queue.Queue()
        self.worker = None
        self._worker_action = None
        self._pending_auto_flash = False
        self.cancel_flag = threading.Event()
        self.manifest = load_manifest()
        self.detected_model = None
        self.detected_layout = None
        self.last_text = ""
        self.ssh_parts = None
        self.fw_device = None
        self.fw_image = None
        self.fw_report = None
        self.fw_path = ""
        self.fw_builtin = None
        self.fw_builtin_catalog = None
        self.fw_builtin_var = tk.StringVar()
        self.sm = StateMachine()

        self.var_port = tk.StringVar()
        # 容量不预填 128：没有布局/ubi/丝印证据时，128 只是一个猜测。
        # 自动执行也默认关闭，必须由用户明确勾选，避免串口探测失败时按默认值写。
        self.var_model = tk.StringVar(value="")
        self.var_variant = tk.StringVar(value=PROFILES["default"]["label"])
        self.var_ddr = tk.StringVar(value="DDR3-BGA（CMCC-A10 默认）")
        self.var_auto = tk.BooleanVar(value=False)
        self.var_confirm = tk.BooleanVar(value=False)
        self.var_ssh_host = tk.StringVar(value="192.168.10.1")
        self.var_ssh_port = tk.StringVar(value="22")
        self.var_ssh_user = tk.StringVar(value="root")
        self.var_ssh_pass = tk.StringVar()
        self.var_webdirect = tk.BooleanVar(value=False)
        self.var_ssh_fip = tk.StringVar()
        self.var_ssh_bl2 = tk.StringVar()
        self.var_full_backup = tk.BooleanVar(value=False)
        self.var_ssh_restore = tk.StringVar()
        self.var_ssh_restore_file = tk.StringVar()
        self.var_restore_ubi = tk.BooleanVar(value=False)
        self.backup_dir = os.path.join(BASE_DIR, "backup")
        self.console_win = None
        self.repair_win = None
        self.tftp_win = None
        self.tftp_server = None
        self.repair_adapters = []
        self.fw_win = None
        self.fw_confirm = tk.BooleanVar(value=False)
        self.fw_keep_config = tk.BooleanVar(value=False)

        # 整套安装 / 布局转换
        self.install_win = None
        self.install_plan = None
        self.install_source_state = None
        self.install_step_cb = None
        self.install_confirm = tk.BooleanVar(value=False)
        self.install_erase = tk.BooleanVar(value=False)
        self.install_skip_serial = tk.BooleanVar(value=False)
        self.install_mode = tk.StringVar(value="full")
        self.install_plan_id = tk.StringVar(value="A")
        self.install_system_id = tk.StringVar(value="")
        self.install_system_choice = tk.StringVar(value="")
        self.install_atf = tk.StringVar()
        # D 首刷容量必须由用户重选，不能把 256 当成默认值。
        self.install_capacity = tk.StringVar(value="")
        self.install_custom_system = ""
        self._install_abort_safe = False

        self.build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.refresh_actions()
        self.refresh_ports()
        self.root.after(100, self.drain_log)

    # ---------- UI ----------
    def on_close(self):
        """主窗口关闭是进程级退出，不能在写入中直接销毁 Tk/daemon 线程。"""
        if self.sm.busy:
            messagebox.showwarning(
                "正在执行，不能关闭",
                "当前有操作在后台执行（串口/网页/SSH/写入/sysupgrade）。\n"
                "此时关闭主窗口会终止后台线程，可能停在 BL2/FIP/UBI 的半写状态。\n\n"
                "请等操作结束；可中止的阶段请先点“中止”。",
            )
            return
        self.root.destroy()

    def build_ui(self):
        pad = {"padx": 8, "pady": 4}
        wrap_labels = []

        # 顶部说明
        head = ttk.Frame(self.main_body)
        head.pack(fill="x", **pad)
        top_note = ttk.Label(
            head,
            text="① 串口把 U-Boot 载入内存（不改闪存） → ② 网页接口写入引导；③/④ 从 OpenWrt 内操作。只升级系统用“只升级系统”，引导+布局+系统整套用“整套安装 / 布局转换”",
            font=("Microsoft YaHei UI", 11, "bold"),
            wraplength=880,
        )
        top_note.pack(anchor="w")
        wrap_labels.append(top_note)
        wire_note = ttk.Label(
            head,
            text="接线：USB-TTL 的 GND→GND、TX→RX、RX→TX，电平 3.3V；刷机时不要接电源以外的线。",
            foreground="#666",
            wraplength=880,
        )
        wire_note.pack(anchor="w")
        wrap_labels.append(wire_note)

        # 按钮单独一行：长说明换行时不会把按钮挤到窗口外。
        btnbar = ttk.Frame(head)
        btnbar.pack(fill="x", pady=(5, 0))
        self.btn_install = ttk.Button(
            btnbar, text="整套安装 / 布局转换", command=self.open_install_window, state="disabled"
        )
        self.btn_install.pack(side="left", padx=(0, 6))
        self.btn_firmware = ttk.Button(
            btnbar, text="只升级系统", command=self.open_firmware_window, state="disabled"
        )
        self.btn_firmware.pack(side="left", padx=(0, 6))
        self.btn_tftp = ttk.Button(btnbar, text="TFTP 恢复", command=self.open_tftp_window)
        self.btn_tftp.pack(side="left", padx=(0, 6))
        self.btn_repair = ttk.Button(btnbar, text="本机修复", command=self.open_repair)
        self.btn_repair.pack(side="left", padx=(0, 6))
        self.btn_env = ttk.Button(btnbar, text="环境自检", command=self.start_env_check)
        self.btn_env.pack(side="left")

        # 设备/固件选择
        box = ttk.LabelFrame(self.main_body, text="1. 设备与固件")
        box.pack(fill="x", **pad)
        row = ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=4)

        ttk.Label(row, text="型号：").grid(row=0, column=0, sticky="w")
        self.cb_model = ttk.Combobox(row, textvariable=self.var_model, width=20, state="readonly",
                     values=["CMCC-A10 128MB", "CMCC-A10 256MB"])
        self.cb_model.grid(row=0, column=1, sticky="w", padx=4)

        ttk.Label(row, text="固件类型：").grid(row=0, column=2, sticky="w", padx=(16, 0))
        self.cb_variant = ttk.Combobox(
            row, textvariable=self.var_variant, width=46, state="readonly",
            values=[v["label"] for v in PROFILES.values()],
        )
        self.cb_variant.grid(row=0, column=3, sticky="w", padx=4)
        self.cb_variant.bind("<<ComboboxSelected>>", lambda e: self.update_note())

        ttk.Label(row, text="DDR：" ).grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Combobox(row, textvariable=self.var_ddr, width=20, state="readonly",
                     values=["DDR3-BGA（CMCC-A10 默认）", "DDR4"]).grid(row=1, column=1, sticky="w", padx=4, pady=(6, 0))

        self.lbl_note = ttk.Label(box, text="", foreground="#0a6", wraplength=880, justify="left")
        self.lbl_note.pack(anchor="w", padx=8, pady=(0, 4))
        wrap_labels.append(self.lbl_note)
        self.lbl_nand = ttk.Label(
            box, text="NAND 容量：未检测（执行 ① 后自动识别，识别不到再手选）",
            foreground="#666", wraplength=880, justify="left",
        )
        self.lbl_nand.pack(anchor="w", padx=8, pady=(0, 4))
        wrap_labels.append(self.lbl_nand)
        self.update_note()

        # 串口
        portbox = ttk.LabelFrame(self.main_body, text="2. 串口")
        portbox.pack(fill="x", **pad)
        prow = ttk.Frame(portbox)
        prow.pack(fill="x", padx=6, pady=6)
        ttk.Label(prow, text="端口：").pack(side="left")
        self.cb_port = ttk.Combobox(prow, textvariable=self.var_port, width=28, state="readonly")
        self.cb_port.pack(side="left", padx=4)
        ttk.Button(prow, text="刷新", command=self.refresh_ports).pack(side="left", padx=4)
        self.btn_console = ttk.Button(prow, text="串口终端", command=self.open_console)
        self.btn_console.pack(side="left", padx=4)
        ttk.Label(prow, text="波特率 115200（自动升速）", foreground="#666").pack(side="left", padx=12)

        # 操作
        actbox = ttk.LabelFrame(self.main_body, text="3. 执行（串口 / 网页）")
        actbox.pack(fill="x", **pad)
        arow = ttk.Frame(actbox)
        arow.pack(fill="x", padx=6, pady=6)

        self.btn_boot = ttk.Button(arow, text="① 串口载入 U-Boot", command=self.start_boot)
        self.btn_boot.pack(side="left")
        self.btn_flash = ttk.Button(arow, text="② 写入闪存并重启", command=self.start_flash, state="disabled")
        self.btn_flash.pack(side="left", padx=8)
        self.btn_web = ttk.Button(arow, text="打开网页救援页", command=self.open_web)
        self.btn_web.pack(side="left", padx=8)
        self.btn_abort = ttk.Button(arow, text="中止", command=self.abort, state="disabled")
        self.btn_abort.pack(side="left", padx=8)

        arow2 = ttk.Frame(actbox)
        arow2.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Checkbutton(arow2, text="① 成功后自动执行 ② 写入闪存", variable=self.var_auto).pack(side="left")
        ttk.Checkbutton(
            arow2,
            text="我已备份原机固件，并知晓刷 bootloader 可能导致变砖",
            variable=self.var_confirm,
        ).pack(side="left", padx=20)

        arow3 = ttk.Frame(actbox)
        arow3.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Checkbutton(
            arow3, text="U-Boot 网页救援页已在运行（跳过串口）", variable=self.var_webdirect,
        ).pack(side="left")
        self.btn_webprobe = ttk.Button(arow3, text="检测网页救援页", command=self.start_web_probe)
        self.btn_webprobe.pack(side="left", padx=8)
        # SSH 直刷
        sshbox = ttk.LabelFrame(self.main_body, text="4. 系统内直刷（设备已启动 OpenWrt，SSH，可不用串口）")
        sshbox.pack(fill="x", **pad)
        srow = ttk.Frame(sshbox)
        srow.pack(fill="x", padx=6, pady=4)
        ttk.Label(srow, text="地址：").pack(side="left")
        ttk.Entry(srow, textvariable=self.var_ssh_host, width=18).pack(side="left")
        ttk.Label(srow, text="端口：").pack(side="left", padx=(10, 0))
        ttk.Entry(srow, textvariable=self.var_ssh_port, width=6).pack(side="left")
        ttk.Label(srow, text="用户：").pack(side="left", padx=(10, 0))
        ttk.Entry(srow, textvariable=self.var_ssh_user, width=10).pack(side="left")
        ttk.Label(srow, text="密码：").pack(side="left", padx=(10, 0))
        ttk.Entry(srow, textvariable=self.var_ssh_pass, width=16, show="*").pack(side="left")

        srow2 = ttk.Frame(sshbox)
        srow2.pack(fill="x", padx=6, pady=(0, 6))
        self.btn_ssh_probe = ttk.Button(srow2, text="③ 检测系统与分区", command=self.start_ssh_probe)
        self.btn_ssh_probe.pack(side="left")
        self.btn_ssh_flash = ttk.Button(
            srow2, text="④ 从系统内写入并重启", command=self.start_ssh_flash, state="disabled"
        )
        self.btn_ssh_flash.pack(side="left", padx=8)
        self.btn_ssh_unlock = ttk.Button(
            srow2, text="解锁 MTD 只读（mtd-rw）", command=self.start_unlock_mtd, state="disabled"
        )
        self.btn_ssh_unlock.pack(side="left", padx=8)
        srow2b = ttk.Frame(sshbox)
        srow2b.pack(fill="x", padx=6, pady=(0, 6))
        self.lbl_ssh = ttk.Label(
            srow2b, text="先点③：读型号/容量/分区表；BL2/FIP 只读时先点解锁",
            foreground="#666", wraplength=820, justify="left",
        )
        self.lbl_ssh.pack(side="left")
        wrap_labels.append(self.lbl_ssh)

        srow3 = ttk.Frame(sshbox)
        srow3.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Label(srow3, text="FIP 分区：").pack(side="left")
        self.cb_ssh_fip = ttk.Combobox(srow3, textvariable=self.var_ssh_fip, width=30, state="readonly")
        self.cb_ssh_fip.pack(side="left")
        ttk.Label(srow3, text="BL2 分区：").pack(side="left", padx=(10, 0))
        self.cb_ssh_bl2 = ttk.Combobox(srow3, textvariable=self.var_ssh_bl2, width=30, state="readonly")
        self.cb_ssh_bl2.pack(side="left")

        srow3b = ttk.Frame(sshbox)
        srow3b.pack(fill="x", padx=6, pady=(0, 6))
        self.btn_ssh_backup = ttk.Button(
            srow3b, text="备份当前 BL2/FIP", command=self.start_ssh_backup, state="disabled"
        )
        self.btn_ssh_backup.pack(side="left")
        ttk.Checkbutton(
            srow3b, text="完整备份（含 Factory/ubi，慢）", variable=self.var_full_backup
        ).pack(side="left", padx=8)

        srow4 = ttk.Frame(sshbox)
        srow4.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Label(srow4, text="恢复分区：").pack(side="left")
        self.cb_ssh_restore = ttk.Combobox(
            srow4, textvariable=self.var_ssh_restore, width=30, state="readonly"
        )
        self.cb_ssh_restore.pack(side="left")
        ttk.Button(srow4, text="选择备份文件", command=self.choose_restore_file).pack(side="left", padx=8)
        self.lbl_restore_file = ttk.Label(srow4, text="未选择文件", foreground="#666")
        self.lbl_restore_file.pack(side="left")
        self.btn_ssh_restore = ttk.Button(
            srow4, text="恢复该分区", command=self.start_ssh_restore, state="disabled"
        )
        self.btn_ssh_restore.pack(side="left", padx=8)

        srow5 = ttk.Frame(sshbox)
        srow5.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Checkbutton(
            srow5, text="批量恢复包含 ubi（危险，当前系统可能正跑在它上面）",
            variable=self.var_restore_ubi,
        ).pack(side="left")
        self.btn_ssh_restore_all = ttk.Button(
            srow5, text="批量恢复（选 index.json）", command=self.start_ssh_restore_all, state="disabled"
        )
        self.btn_ssh_restore_all.pack(side="left", padx=8)

        # 进度
        prog = ttk.Frame(self.main_body)
        prog.pack(fill="x", **pad)
        self.bar = ttk.Progressbar(prog, maximum=100)
        self.bar.pack(fill="x")
        self.lbl_status = ttk.Label(prog, text="就绪")
        self.lbl_status.pack(anchor="w", pady=(2, 0))
        self.lbl_stage = ttk.Label(prog, text="", foreground="#666")
        self.lbl_stage.pack(anchor="w")

        # 日志
        logbox = ttk.LabelFrame(self.main_body, text="日志")
        logbox.pack(fill="both", expand=True, **pad)
        self.txt = ScrolledText(logbox, height=18, font=("Consolas", 9))
        self.txt.pack(fill="both", expand=True, padx=6, pady=6)
        self.txt.configure(state="disabled")

        # 底部路径/最大化放在滚动区外，始终可见。
        foot = ttk.Frame(self.main_footer)
        foot.pack(fill="x", padx=8, pady=4)
        ttk.Label(foot, text="固件目录：", foreground="#666").pack(side="left")
        ttk.Label(foot, text=IMAGE_DIR, foreground="#666").pack(side="left")
        ttk.Button(foot, text="打开目录", command=lambda: self.open_path(IMAGE_DIR)).pack(side="right")
        ttk.Button(foot, text="最大化/还原", command=lambda: toggle_maximize(self.root)).pack(side="right", padx=6)

        bind_mousewheel(self.main_canvas, self.main_body)
        fit_labels(self.main_canvas, wrap_labels)

    def update_note(self):
        label = self.var_variant.get()
        for key, v in PROFILES.items():
            if v["label"] == label:
                self.lbl_note.config(text=f"{key}：{v['note']}")
                return

    def refresh_ports(self):
        ports = []
        if list_ports:
            ports = [p.device for p in list_ports.comports()]
        self.cb_port["values"] = ports
        if ports and not self.var_port.get():
            self.var_port.set(ports[0])
        if not ports:
            self.var_port.set("")

    def start_env_check(self):
        if not self.sm.can(Action.ENV_CHECK):
            messagebox.showwarning("当前状态不能执行", "等当前操作结束再自检")
            return
        self.run_worker(self.task_env_check, action=Action.ENV_CHECK)

    def task_env_check(self):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        progress("检查本机环境……", 10)
        lines, issues, hints = collect_env_report()
        self.log("\n=== 环境自检 ===\n")
        for level, text in lines:
            self.log(f"[{level}] {text}\n")
        for h in hints:
            self.log(f"[建议] {h}\n")
        progress(f"自检完成：{len(issues)} 个需要注意的问题", 100)
        summary = "\n".join(f"• {t}" for t in issues) if issues else "没发现明显问题。"
        self.root.after(0, lambda: messagebox.showinfo(
            "环境自检",
            summary + "\n\n详细内容和修复命令见日志。",
        ))
        need_net = any(("网段" in t) or ("ping 不通" in t) or ("虚拟网卡" in t) for t in issues)
        need_com = any("串口" in t for t in issues)
        if need_net or need_com:
            self.root.after(120, lambda: self.ask_open_env_tools(need_net, need_com))

    def ask_open_env_tools(self, need_net, need_com):
        if need_net:
            if messagebox.askyesno(
                "打开网络设置",
                "要打开“网络连接”窗口（ncpa.cpl）看网卡和 IPv4 吗？\n"
                "把接路由器的网卡设为“自动获得 IP 地址”即可。",
            ):
                try:
                    os.startfile("ncpa.cpl")  # type: ignore[attr-defined]
                except Exception as e:
                    messagebox.showerror("打不开", str(e))
        if need_com:
            if messagebox.askyesno("打开设备管理器", "要打开设备管理器看串口/驱动吗？"):
                try:
                    os.startfile("devmgmt.msc")  # type: ignore[attr-defined]
                except Exception as e:
                    messagebox.showerror("打不开", str(e))

    # ---------- TFTP 恢复服务 ----------
    def _guess_tftp_ip(self):
        candidates = []
        if os.name == "nt":
            for a in list_windows_ipv4():
                ip = a.get("ip") or ""
                if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                    candidates.append(ip)
        if not candidates:
            try:
                ip = socket.gethostbyname(socket.gethostname())
                if ip and not ip.startswith("127."):
                    candidates.append(ip)
            except Exception:
                pass
        # 优先接路由器网段的地址；U-Boot 自己是 192.168.1.1
        for ip in candidates:
            if ip.startswith("192.168.1.") and ip != "192.168.1.1":
                return ip
        return candidates[0] if candidates else "192.168.1.2"

    def open_tftp_window(self):
        if self.tftp_win is not None:
            self.tftp_win.lift()
            return
        win = tk.Toplevel(self.root)
        win.title("TFTP 恢复服务")
        fit_window(win, preferred=(820, 620), minimum=(700, 480))
        self.tftp_win = win

        action = ttk.Frame(win, padding=(10, 8))
        action.pack(side="bottom", fill="x")
        ttk.Separator(win, orient="horizontal").pack(side="bottom", fill="x")
        ttk.Button(action, text="关闭", command=lambda: close_tftp_window()).pack(side="right")
        add_maximize_button(action, win, side="right", padx=8)

        scroll_host = ttk.Frame(win)
        scroll_host.pack(fill="both", expand=True)
        canvas, frm = make_scrollable(scroll_host)
        self.tftp_scroll_canvas = canvas
        wrap_labels = []
        ttk.Label(
            frm,
            text="给 U-Boot 的 tftpboot 提供文件（只读，不自动写 flash）",
            font=("Microsoft YaHei UI", 10, "bold"),
            wraplength=720, justify="left",
        ).pack(anchor="w")
        tftp_note = ttk.Label(
            frm,
            text="U-Boot 必须先起来，并且和电脑在同一网段。写入仍走 U-Boot 控制台或网页救援页；"
                 "本服务只负责把文件送到路由器内存。",
            foreground="#666", wraplength=680, justify="left",
        )
        tftp_note.pack(anchor="w", pady=(0, 6))
        wrap_labels.append(tftp_note)

        row = ttk.Frame(frm); row.pack(fill="x", pady=3)
        ttk.Label(row, text="本机 IP：").pack(side="left")
        self.var_tftp_ip = tk.StringVar(value=self._guess_tftp_ip())
        ttk.Entry(row, textvariable=self.var_tftp_ip, width=18).pack(side="left")
        ttk.Label(row, text="端口：").pack(side="left", padx=(12, 0))
        self.var_tftp_port = tk.StringVar(value="69")
        self.var_tftp_part = tk.StringVar(value="fip")
        ttk.Entry(row, textvariable=self.var_tftp_port, width=7).pack(side="left")
        ttk.Label(row, text="（U-Boot 默认 69，需要放行防火墙入站 UDP）",
                  foreground="#666").pack(side="left", padx=6)

        row2 = ttk.Frame(frm); row2.pack(fill="x", pady=3)
        ttk.Label(row2, text="共享目录：").pack(side="left")
        self.var_tftp_root = tk.StringVar(value=IMAGE_DIR)
        ttk.Entry(row2, textvariable=self.var_tftp_root, width=45, state="readonly").pack(side="left")
        ttk.Button(row2, text="选择目录", command=self.choose_tftp_root).pack(side="left", padx=6)
        ttk.Button(row2, text="刷新文件", command=self.refresh_tftp_files).pack(side="left")

        row3 = ttk.Frame(frm); row3.pack(fill="x", pady=3)
        ttk.Label(row3, text="文件：").pack(side="left")
        self.cb_tftp_file = ttk.Combobox(row3, width=62, state="readonly")
        self.cb_tftp_file.pack(side="left")
        self.cb_tftp_file.bind("<<ComboboxSelected>>", lambda e: self.guess_tftp_part())

        row3b = ttk.Frame(frm); row3b.pack(fill="x", pady=3)
        ttk.Label(row3b, text="写入目标分区：").pack(side="left")
        self.cb_tftp_part = ttk.Combobox(
            row3b, textvariable=self.var_tftp_part, width=18,
            values=["bl2", "fip", "u-boot-env", "Factory", "ubi"],
        )
        self.cb_tftp_part.pack(side="left")
        ttk.Label(
            row3b, text="只用于生成命令；写 ubi 不要用这条，走网页固件上传",
            foreground="#c00",
        ).pack(side="left", padx=6)

        row4 = ttk.Frame(frm); row4.pack(fill="x", pady=8)
        self.btn_tftp_toggle = ttk.Button(row4, text="启动 TFTP 服务", command=self.toggle_tftp)
        self.btn_tftp_toggle.pack(side="left")
        ttk.Button(row4, text="复制 U-Boot 命令", command=self.copy_tftp_cmd).pack(side="left", padx=8)
        self.btn_tftp_boot = ttk.Button(row4, text="复制启动命令（initramfs）", command=lambda: self.copy_tftp_cmd(boot=True))
        self.btn_tftp_boot.pack(side="left")
        ttk.Button(row4, text="复制写入命令", command=self.copy_tftp_write_cmd).pack(side="left", padx=8)

        self.lbl_tftp = ttk.Label(
            frm, text="服务未启动", foreground="#666", wraplength=680, justify="left"
        )
        self.lbl_tftp.pack(anchor="w", pady=4)
        wrap_labels.append(self.lbl_tftp)

        ttk.Separator(frm).pack(fill="x", pady=8)
        cmd_help = ttk.Label(
            frm,
            text="U-Boot 里大致这样用（先确认你的 printenv/mtd list）：\n"
                 "  setenv ipaddr 192.168.1.1\n"
                 "  setenv netmask 255.255.255.0\n"
                 "  setenv serverip <本机IP>\n"
                 "  tftpboot 0x46000000 <文件名>\n"
                 "  bootm 0x46000000        # 仅 initramfs/recovery.itb\n"
                 "  mtd write <分区名> 0x46000000 0 <size>   # 写 BL2/FIP 前先确认分区名和大小",
            foreground="#666", justify="left", wraplength=680,
        )
        cmd_help.pack(anchor="w")
        wrap_labels.append(cmd_help)

        def close_tftp_window():
            self.stop_tftp()
            self.tftp_win = None
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", close_tftp_window)
        bind_mousewheel(canvas, frm)
        fit_labels(canvas, wrap_labels)
        self.refresh_tftp_files()

    def choose_tftp_root(self):
        path = filedialog.askdirectory(title="选择 TFTP 共享目录", initialdir=self.var_tftp_root.get() or IMAGE_DIR)
        if path:
            self.var_tftp_root.set(path)
            self.refresh_tftp_files()

    def refresh_tftp_files(self):
        if not hasattr(self, "cb_tftp_file"):
            return
        root = self.var_tftp_root.get()
        files = []
        try:
            for name in sorted(os.listdir(root)):
                if os.path.isfile(os.path.join(root, name)) and name.lower().endswith(
                    (".bin", ".itb", ".img", ".trx", ".tar", ".fip")
                ):
                    files.append(name)
        except Exception:
            pass
        self.cb_tftp_file["values"] = files
        if files:
            self.cb_tftp_file.current(0)
            self.guess_tftp_part()

    def toggle_tftp(self):
        if self.tftp_server is not None and self.tftp_server.running:
            self.stop_tftp()
            return
        try:
            port = int(self.var_tftp_port.get().strip() or "69")
        except ValueError:
            messagebox.showerror("端口不对", "端口要填数字，U-Boot 默认 69")
            return
        root = self.var_tftp_root.get()
        if not os.path.isdir(root):
            messagebox.showerror("目录不存在", root)
            return
        bind_ip = self.var_tftp_ip.get().strip() or "0.0.0.0"
        try:
            ipaddress.IPv4Address(bind_ip)
        except ValueError:
            messagebox.showerror("TFTP 绑定 IP 不合法", bind_ip)
            return
        try:
            # 绑定到界面上的本机 IP，确保 U-Boot 收到的响应源地址就是 serverip；
            # 绑 0.0.0.0 时多网卡机器可能从错误网卡回包，U-Boot 会丢弃。
            self.tftp_server = TftpServer(root, bind_ip, port, log=self.log)
            self.tftp_server.start()
        except Exception as e:
            self.tftp_server = None
            messagebox.showerror(
                "TFTP 启动失败",
                f"{e}\n\n常见原因：69 端口被占用、需要管理员权限、防火墙拦截。\n"
                "可换一个端口，但 U-Boot 的 tftpboot 默认只连 69。",
            )
            return
        self.btn_tftp_toggle.config(text="停止 TFTP 服务")
        self.lbl_tftp.config(text=f"服务运行中：{self.tftp_server.host}:{self.tftp_server.port}，目录 {root}",
                            foreground="#0a6")

    def stop_tftp(self):
        if self.tftp_server is not None:
            self.tftp_server.stop()
            self.tftp_server = None
        if hasattr(self, "btn_tftp_toggle"):
            self.btn_tftp_toggle.config(text="启动 TFTP 服务")
        if hasattr(self, "lbl_tftp"):
            self.lbl_tftp.config(text="服务未启动", foreground="#666")

    def _tftp_ip(self):
        ip = self.var_tftp_ip.get().strip() or "192.168.1.2"
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            messagebox.showerror("TFTP 服务器 IP 不合法", f"{ip}\n请填本机在 192.168.1.x 网段的 IPv4 地址。")
            return None
        return ip

    def copy_tftp_cmd(self, boot=False):
        ip = self._tftp_ip()
        if not ip:
            return
        name = self.cb_tftp_file.get().strip() if hasattr(self, "cb_tftp_file") else ""
        if not name:
            messagebox.showwarning("没有文件", "先选一个文件")
            return
        if re.search(r'[\s;"/\\]', name) or ".." in name:
            messagebox.showerror("文件名不适合 U-Boot 命令", f"{name}\n只能用当前目录下的简单文件名，不含空格、分号、引号、斜杠。")
            return
        lines = [
            "setenv ipaddr 192.168.1.1",
            "setenv netmask 255.255.255.0",
            f"setenv serverip {ip}",
            f"tftpboot 0x46000000 {name}",
        ]
        if boot:
            lines.append("bootm 0x46000000")
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(lines))
        self.lbl_tftp.config(text="命令已复制到剪贴板；写入 flash 前先核对分区名和镜像大小。",
                            foreground="#0a6")

    def guess_tftp_part(self):
        name = self.cb_tftp_file.get().lower() if hasattr(self, "cb_tftp_file") else ""
        if "bl2" in name:
            self.var_tftp_part.set("bl2")
        elif "fip" in name:
            self.var_tftp_part.set("fip")

    def copy_tftp_write_cmd(self):
        ip = self._tftp_ip()
        if not ip:
            return
        name = self.cb_tftp_file.get().strip() if hasattr(self, "cb_tftp_file") else ""
        part = self.var_tftp_part.get().strip() if hasattr(self, "var_tftp_part") else ""
        if not name:
            messagebox.showwarning("没有文件", "先选一个文件")
            return
        if not part:
            messagebox.showwarning("没有目标分区", "先填目标分区，例如 fip / bl2")
            return
        if re.search(r'[\s;"/\\]', part) or ".." in part:
            messagebox.showerror("分区名不合法", f"{part}\nU-Boot 命令里只允许简单分区名。")
            return
        if re.search(r'[\s;"/\\]', name) or ".." in name:
            messagebox.showerror("文件名不适合 U-Boot 命令", f"{name}\n只能用当前目录下的简单文件名，不含空格、分号、引号、斜杠。")
            return
        path = os.path.join(self.var_tftp_root.get(), name)
        try:
            size = os.path.getsize(path)
        except OSError:
            messagebox.showerror("文件不存在", path)
            return
        if part.lower() == "ubi":
            if not messagebox.askokcancel("写 ubi 很危险", "这条命令会擦掉 ubi。真的要复制？"):
                return
        lines = [
            "setenv ipaddr 192.168.1.1",
            "setenv netmask 255.255.255.0",
            f"setenv serverip {ip}",
            f"tftpboot 0x46000000 {name}",
            f"mtd erase {part}",
            f"mtd write {part} 0x46000000 0 0x{size:x}",
        ]
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(lines))
        self.lbl_tftp.config(
            text=f"写入命令已复制：{part} ← {name}（{size} 字节）。先确认分区名、大小和加载地址。",
            foreground="#0a6",
        )

    def open_repair(self):
        if self.repair_win is not None:
            self.repair_win.lift()
            return
        win = tk.Toplevel(self.root)
        win.title("本机修复（网卡 / 驱动 / 防火墙）")
        fit_window(win, preferred=(700, 540), minimum=(620, 420))
        self.repair_win = win

        action = ttk.Frame(win, padding=(10, 8))
        action.pack(side="bottom", fill="x")
        ttk.Separator(win, orient="horizontal").pack(side="bottom", fill="x")
        ttk.Button(action, text="关闭", command=lambda: close_repair_window()).pack(side="right")
        add_maximize_button(action, win, side="right", padx=8)

        scroll_host = ttk.Frame(win)
        scroll_host.pack(fill="both", expand=True)
        canvas, frm = make_scrollable(scroll_host)
        self.repair_scroll_canvas = canvas
        wrap_labels = []

        ttk.Label(frm, text="把接路由器的网卡设为自动获取 IP（DHCP）",
                  font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        repair_note = ttk.Label(
            frm,
            text="改的是 IPv4 和 DNS。需要管理员权限，会弹 UAC；不确定哪块网卡就先看下面的 IP。",
            foreground="#666", wraplength=620, justify="left",
        )
        repair_note.pack(anchor="w", pady=(0, 4))
        wrap_labels.append(repair_note)

        row = ttk.Frame(frm)
        row.pack(fill="x", pady=4)
        self.cb_repair_adapter = ttk.Combobox(row, width=58, state="readonly")
        self.cb_repair_adapter.pack(side="left")
        ttk.Button(row, text="刷新", command=self.refresh_repair_adapters).pack(side="left", padx=6)

        btnrow = ttk.Frame(frm)
        btnrow.pack(fill="x", pady=6)
        ttk.Button(btnrow, text="设为自动获取 IP", command=self.do_set_dhcp).pack(side="left")
        ttk.Button(btnrow, text="打开网络连接", command=lambda: self._start("ncpa.cpl")).pack(side="left", padx=6)
        ttk.Button(btnrow, text="设备管理器", command=lambda: self._start("devmgmt.msc")).pack(side="left")
        ttk.Button(btnrow, text="防火墙设置", command=lambda: self._start("firewall.cpl")).pack(side="left", padx=6)

        self.lbl_repair = ttk.Label(frm, text="", foreground="#666", wraplength=620, justify="left")
        self.lbl_repair.pack(anchor="w", pady=(6, 0))
        wrap_labels.append(self.lbl_repair)

        ttk.Separator(frm).pack(fill="x", pady=8)
        repair_help = ttk.Label(
            frm,
            text="串口没出现：装 CH340 / CP210x 驱动后在设备管理器→端口里看 COMx。\n"
                 "浏览器打不开 192.168.1.1：先关系统代理/VPN；工具自身的请求已绕过代理。\n"
                 "防火墙一般只挡入站；仍不通可临时关闭或给 Python 放行。",
            foreground="#666",
            justify="left", wraplength=620,
        )
        repair_help.pack(anchor="w")
        wrap_labels.append(repair_help)

        def close_repair_window():
            self.repair_win = None
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", close_repair_window)
        bind_mousewheel(canvas, frm)
        fit_labels(canvas, wrap_labels)
        self.refresh_repair_adapters()

    def refresh_repair_adapters(self):
        if not hasattr(self, "cb_repair_adapter"):
            return
        self.repair_adapters = list_windows_ipv4() if os.name == "nt" else []
        values = [
            f"{a['alias'] or a['desc'] or '?'}  —  {a['ip']}"
            + (f"  网关 {a['gw']}" if a.get("gw") else "")
            for a in self.repair_adapters
        ]
        self.cb_repair_adapter["values"] = values
        if values:
            prefer = None
            for i, a in enumerate(self.repair_adapters):
                # 默认选正在路由器网段的那块；原来选“非路由器网段”的网卡，
                # 很容易把 WiFi/VPN 改成 DHCP，反而改错对象。
                if a["ip"].startswith("192.168.1.") or a["ip"].startswith("192.168.10."):
                    prefer = i
                    break
            self.cb_repair_adapter.current(prefer if prefer is not None else 0)
        if hasattr(self, "lbl_repair"):
            self.lbl_repair.config(
                text=("当前管理员权限：有" if is_admin() else "当前管理员权限：没有（会自动弹 UAC）")
                if os.name == "nt" else "非 Windows，网卡修改不可用"
            )

    def _start(self, target):
        try:
            os.startfile(target)  # type: ignore[attr-defined]
        except Exception as e:
            messagebox.showerror("打不开", f"{target}\n{e}")

    def do_set_dhcp(self):
        if os.name != "nt":
            messagebox.showerror("不支持", "只有 Windows 能改网卡设置")
            return
        idx = self.cb_repair_adapter.current()
        if idx < 0 or idx >= len(self.repair_adapters):
            messagebox.showwarning("先选网卡", "下拉框里选一块网卡")
            return
        adapter = self.repair_adapters[idx]
        alias = adapter["alias"] or adapter["desc"]
        if not alias:
            messagebox.showerror("没有网卡名", "读不到网卡名称，请到“网络连接”里手动改")
            return
        ok = messagebox.askokcancel(
            "确认修改网卡",
            f"网卡：{alias}\n当前 IP：{adapter['ip']}\n\n"
            "将把 IPv4 和 DNS 都改成自动获取（DHCP）。\n"
            "如果这块网卡原来用静态 IP，改完会断网，需要你手动改回。继续？",
        )
        if not ok:
            return
        if is_admin():
            good, msg = apply_dhcp(alias)
            messagebox.showinfo("修改完成" if good else "修改可能失败", msg[-1200:])
            self.refresh_repair_adapters()
        else:
            if elevate_fix_dhcp(alias):
                messagebox.showinfo(
                    "已请求管理员权限",
                    "在弹出的 UAC 窗口点“是”，修复完成后会另弹一个结果窗口。\n"
                    "完成后点“刷新”看新 IP。",
                )
            else:
                messagebox.showerror(
                    "无法提权",
                    "请右键 启动.bat → 以管理员身份运行，再来点“设为自动获取 IP”。",
                )

    def open_path(self, path):
        try:
            if sys.platform.startswith("win"):
                os.startfile(path)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                os.system(f'open "{path}"')
            else:
                os.system(f'xdg-open "{path}"')
        except Exception:
            pass

    def open_web(self):
        import webbrowser
        webbrowser.open("http://192.168.1.1/")

    # ---------- 串口终端 ----------
    def open_console(self):
        if self.worker and self.worker.is_alive():
            messagebox.showwarning("串口忙", "①/②/③/④ 正在执行，等它结束再开终端")
            return
        if self.console_win is not None:
            self.console_win.lift()
            return
        port = self.var_port.get()
        if not port:
            messagebox.showerror("没有串口", "先选 COM 口（插好 USB-TTL 后点刷新）")
            return
        if serial is None:
            messagebox.showerror("缺少 pyserial", "pip install pyserial")
            return
        try:
            ser = serial.Serial(port, 115200, timeout=0.2, write_timeout=5)
        except Exception as e:
            messagebox.showerror("打不开串口", f"{port}：{e}\n（可能被别的程序占用）")
            return

        win = tk.Toplevel(self.root)
        win.title(f"串口终端 - {port} @115200")
        fit_window(win, preferred=(900, 620), minimum=(760, 420))
        text = ScrolledText(win, font=("Consolas", 9))
        text.pack(fill="both", expand=True, padx=6, pady=6)
        text.configure(state="disabled")
        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=6, pady=(0, 6))
        entry = ttk.Entry(bar)
        entry.pack(side="left", fill="x", expand=True)
        q = queue.Queue()
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    data = ser.read(4096)
                except Exception:
                    break
                if data:
                    q.put(data)
                else:
                    time.sleep(0.02)

        threading.Thread(target=reader, daemon=True).start()

        def poll():
            try:
                while True:
                    data = q.get_nowait()
                    text.configure(state="normal")
                    text.insert("end", data.decode("utf-8", "replace"))
                    text.see("end")
                    text.configure(state="disabled")
            except queue.Empty:
                pass
            if win.winfo_exists():
                win.after(60, poll)

        win.after(60, poll)

        def send_bytes(payload):
            try:
                ser.write(payload)
            except Exception as e:
                messagebox.showerror("发送失败", str(e), parent=win)

        def send_line(_=None):
            send_bytes((entry.get() + "\r").encode("utf-8", "replace"))
            entry.delete(0, "end")

        entry.bind("<Return>", send_line)
        ttk.Button(bar, text="发送", command=send_line).pack(side="left", padx=4)
        ttk.Button(bar, text="回车", command=lambda: send_bytes(b"\r")).pack(side="left", padx=4)
        ttk.Button(bar, text="Ctrl+C", command=lambda: send_bytes(b"\x03")).pack(side="left", padx=4)
        ttk.Button(bar, text="清屏", command=lambda: (text.configure(state="normal"),
                                                     text.delete("1.0", "end"),
                                                     text.configure(state="disabled"))).pack(side="left", padx=4)

        def close():
            stop.set()
            try:
                ser.close()
            except Exception:
                pass
            self.console_win = None
            win.destroy()

        ttk.Button(bar, text="关闭", command=close).pack(side="left", padx=4)
        add_maximize_button(bar, win, side="right", padx=4)
        win.protocol("WM_DELETE_WINDOW", close)
        self.console_win = win
        text.configure(state="normal")
        text.insert("end", f"# 已打开 {port} @115200，Ctrl+C 可打断 U-Boot 自动启动\n")
        text.configure(state="disabled")

    # ---------- 网页救援页直连 ----------
    def start_web_probe(self):
        if not self.sm.can(Action.WEB_PROBE):
            messagebox.showwarning("当前状态不能执行", "等当前操作结束再探测")
            return
        self.run_worker(self.task_web_probe, action=Action.WEB_PROBE)

    def task_web_probe(self):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        progress("探测 192.168.1.1 的 U-Boot 网页服务……", 10)
        try:
            info = inspect_web()
        except FlashError as e:
            raise FlashError(
                "192.168.1.1 没有响应。\n"
                "请确认：网线接路由器 LAN 口、电脑网卡自动获取 IP、U-Boot 已经起来。\n"
                "如果 U-Boot 还没起，用 ① 串口载入。\n"
                f"原始错误：{e}"
            )
        self.fw_device = info.profile
        self.detected_layout = info.layout
        self._apply_web_capacity(info.layout, info.ubi_size, "网页探测")
        progress(f"U-Boot 在线：{info.version}", 70)
        self.root.after(0, lambda: self.var_webdirect.set(True))
        progress("网页救援页可用，② 和“固件安装 / 升级”已解锁", 100)
        self.root.after(0, lambda: messagebox.showinfo(
            "网页救援页在线",
            f"U-Boot 版本：{info.version}\n型号：{info.model or '未读到'}\n"
            f"布局：{info.layout}\nubi：{info.ubi_size // 1024 // 1024} MiB\n\n"
            "现在可以点 ② 写 BL2/FIP，或点“固件安装 / 升级”刷系统。",
        ))

    # ---------- 网页刷系统固件 ----------
    def _read_last_error(self):
        """读 U-Boot /last-error，返回 (code, message)。

        U-Boot 无论成功失败都返回 JSON，例如 {"code":0,"error":""}；
        不能只看 body 是否为空，否则空错误也会被当成失败。
        """
        try:
            code, body = http_request("http://192.168.1.1/last-error", timeout=10)
        except FlashError as e:
            self.log(f"/last-error 读取失败：{e}（不能据此判定写入失败）\n")
            return None, ""
        if code != 200:
            self.log(f"/last-error HTTP {code}（不能据此判定写入失败）\n")
            return None, ""
        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            self.log("/last-error 不是 JSON（不能据此判定写入失败）\n")
            return None, ""
        if not isinstance(data, dict):
            self.log("/last-error 不是 JSON 对象（不能据此判定写入失败）\n")
            return None, ""
        try:
            err_code = int(data.get("code") or 0)
        except (TypeError, ValueError):
            err_code = None
        return err_code, str(data.get("error") or "").strip()

    def _read_web_layout(self):
        """读 /sysinfo，返回 (model, layout, ubi_size)。写系统/引导前必须再核对。"""
        try:
            code, body = http_request("http://192.168.1.1/sysinfo", timeout=10)
        except FlashError as e:
            raise FlashError(f"读取 /sysinfo 失败，无法确认布局：{e}") from e
        if code != 200:
            raise FlashError(f"读取 /sysinfo 失败：HTTP {code}")
        try:
            info = json.loads(body.decode("utf-8", "replace"))
        except ValueError as e:
            raise FlashError(f"/sysinfo 不是 JSON：{e}；不要在没有布局信息时写固件") from e
        if not isinstance(info, dict):
            raise FlashError("/sysinfo 不是 JSON 对象")
        board = info.get("board") if isinstance(info.get("board"), dict) else {}
        storage = info.get("storage") if isinstance(info.get("storage"), dict) else {}
        mtd = storage.get("mtd_layout") if isinstance(storage.get("mtd_layout"), dict) else {}
        model = str(board.get("model") or "")
        current_parts = str(mtd.get("current_parts") or "")
        layout_text = str(mtd.get("current") or info.get("build_variant") or "")
        layout = layout_from_text(layout_text)
        ubi_size = ubi_size_from_mtdparts(current_parts)
        if layout == "unknown" and ubi_size:
            layout = layout_from_parts([{"name": "ubi", "size": ubi_size}])
        if layout == "unknown" and "spi-nand" in current_parts.lower() and "nmbm" not in current_parts.lower():
            layout = "ubootmod"
        return model, layout, ubi_size

    def _set_web_env_checked(self, name, value):
        code, body = http_post_form(
            "http://192.168.1.1/env/set",
            {"name": name, "value": str(value)}, timeout=10,
        )
        text = body.decode("utf-8", "replace").strip()
        if code != 200 or text.lower() != "ok":
            label = "自动重启变量 failsafe_auto_reboot" if name == "failsafe_auto_reboot" else name
            raise FlashError(f"设置 {label}={value} 失败：HTTP {code} {text[:200]}")
        return text

    def _disable_failsafe_auto_reboot(self):
        """读取原值并临时设为 0；读不到原值时返回 None，由恢复逻辑兜底。"""
        original = read_web_env("failsafe_auto_reboot")
        self._failsafe_original = original
        self._set_web_env_checked("failsafe_auto_reboot", "0")
        self.log(
            f"已临时关闭 U-Boot 升级后自动重启（原值 {original!r}）；"
            "写入结束后会恢复。\n"
        )
        return original

    def _restore_failsafe_auto_reboot(self, original):
        if getattr(self, "_failsafe_restored", False):
            return
        value = original if original not in (None, "") else "1"
        try:
            self._set_web_env_checked("failsafe_auto_reboot", value)
            self._failsafe_restored = True
            self.log(f"已恢复 U-Boot 升级后自动重启为 {value!r}。\n")
        except Exception as e:
            # 恢复失败不应掩盖真正的写入错误；但必须留下明确日志。
            self.log(f"警告：恢复 failsafe_auto_reboot 失败：{e}\n")

    def _verify_selected_builtin(self, path):
        """执行前再校验内置固件 SHA256，防止窗口分析后文件被替换。"""
        entry = getattr(self, "fw_builtin", None)
        if entry is None:
            return
        if os.path.abspath(path) != os.path.abspath(entry.path):
            return
        resolve_builtin(entry)
        self.log(f"内置固件复检通过：{os.path.basename(path)} SHA256 未变。\n")

    @_failsafe_guard
    def task_firmware_upload(self, path):
        self._verify_selected_builtin(path)
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        progress("等待 U-Boot 网页服务……", 5)
        version = wait_http_ready(timeout=20, cancel_check=self.check_cancel)
        progress(f"U-Boot 版本：{version}", 10)
        # 固件写入 ubi 前再核对一次当前 U-Boot 的型号/布局。固件窗口分析后
        # 设备可能被换过/重新刷过，不能拿旧 DeviceProfile 直接写。
        model, current_layout, _ = self._read_web_layout()
        progress(f"设备型号：{model or '未读到'}，U-Boot 布局：{current_layout}", 11)
        if model and "cmcc" not in model.lower() and "mt7981" not in model.lower():
            raise FlashError(f"设备型号不匹配（读到 {model}），已停止")
        fw_device = getattr(self, "fw_device", None)
        expected_layout = fw_device.layout if fw_device else "unknown"
        if (expected_layout not in ("", "unknown")
                and current_layout != "unknown"
                and current_layout != expected_layout):
            raise FlashError(
                f"U-Boot 布局已变化：分析时是 {expected_layout}，现在是 {current_layout}。\n"
                "不要按旧固件结论写入；重新检测环境/重新分析固件后再来。"
            )
        # 装饰器已临时关闭 U-Boot 自动重启，并在函数结束/失败后恢复原值。
        progress("已临时关闭升级后自动重启", 12)
        data = self.read_file(path)
        progress(f"上传固件（{len(data)} 字节）……", 15)
        self.check_cancel()
        try:
            code, body = http_post_multipart(
                "http://192.168.1.1/upload", "firmware", os.path.basename(path), data,
                timeout=600,
            )
        except FlashError:
            # 上传阶段连接断开：U-Boot 只把数据放在 RAM，尚未写 flash；
            # 等它重新提供网页后再重传是安全的。写入阶段绝不重传。
            progress("上传连接中断，等待设备重新连上……", 15)
            wait_http_ready(timeout=90, cancel_check=self.check_cancel)
            code, body = http_post_multipart(
                "http://192.168.1.1/upload", "firmware", os.path.basename(path), data,
                timeout=600,
            )
        text = body.decode("utf-8", "replace").strip()
        if code != 200 or not re.match(r"^\d+\s+[0-9a-f]{32}", text):
            raise FlashError(f"固件上传失败：HTTP {code} {text[:300]}")
        parts = text.split()
        size_remote = int(parts[0])
        md5_remote = parts[1]
        md5_local = md5_data(data)
        if size_remote != len(data) or md5_remote.lower() != md5_local:
            raise FlashError(f"固件校验不一致：设备 {size_remote}/{md5_remote}，本地 {len(data)}/{md5_local}")

        progress("固件已上传，开始写入 ubi……", 55)
        self.check_cancel()
        try:
            code, body = post_result(timeout=900)
        except FlashError as e:
            # 连接断开不等于失败，更不等于成功。先看设备是否还在网页，
            # 再读 /last-error；无法证明成功时必须明确报“未确认”。
            progress("写入连接中断，检查设备状态……", 55)
            try:
                wait_http_ready(timeout=180, cancel_check=self.check_cancel)
            except FlashError as e2:
                raise FlashError(
                    "固件写入结果未确认：连接断开后设备没有重新提供网页。\n"
                    "可能是写成功正在重启，也可能是写失败/卡住；先看串口，不要立刻重复刷。\n"
                    f"原错误：{e}; {e2}"
                )
            err_code, err_msg = self._read_last_error()
            if err_code or err_msg:
                raise FlashError(f"固件写入失败：{err_msg or ('错误码 ' + str(err_code))}")
            raise FlashError(
                "固件写入结果未确认：没有收到 /result 的 success 响应。\n"
                "设备仍在 U-Boot 网页，说明它没有按预期重启；先看串口日志或 /last-error，\n"
                "确认写入是否完成，不要直接重复刷。"
            )

        text = body.decode("utf-8", "replace").strip()
        if code != 200:
            raise FlashError(f"固件写入失败：HTTP {code} {text[:300]}")
        if not text.startswith("success"):
            raise FlashError(f"固件写入失败：{text[:300]}")
        progress("固件写入完成", 95)
        # 重启前恢复，确保原值在网页还在时写回；如果恢复失败就不要重启，
        # 否则会永久留下 failsafe_auto_reboot=0。
        self._restore_failsafe_auto_reboot(getattr(self, "_failsafe_original", None))
        if not getattr(self, "_failsafe_restored", False):
            raise FlashError(
                "固件已写入，但恢复 failsafe_auto_reboot 失败；不要重启。\n"
                "请在 U-Boot 网页/串口确认并手动恢复该变量后再重启。"
            )
        reboot_sent = True
        try:
            http_post_empty("http://192.168.1.1/reboot", timeout=10)
        except Exception as e:
            reboot_sent = False
            self.log(f"重启请求未确认：{e}\n请手动断电/重启设备。\n")
        if reboot_sent:
            # 不能只因为 /reboot HTTP 请求没抛异常就宣称“已重启”。
            try:
                wait_http_down(timeout=20, cancel_check=self.check_cancel)
            except FlashError as e:
                raise FlashError(
                    "固件已写入，但 /reboot 后旧 U-Boot 网页一直没有断开；"
                    "不能确认设备真的重启。\n"
                    "先看串口/电源，不要重复刷。\n"
                    f"等待断开错误：{e}"
                ) from e
        progress("已重启" if reboot_sent else "写入完成，但重启请求未确认；请手动重启设备", 100)
        return "ok" if reboot_sent else "reboot-unconfirmed"

    # ---------- 整套安装 / 布局转换 ----------
    def open_install_window(self):
        ui_install.open(self)

    def install_step_event(self, step, status, detail=""):
        # 只有不直接写 flash 的步骤允许中止；write_boot/env/erase_ubi/system
        # 以及重启步骤保持禁用，避免停在半写或重启中间。
        self._install_abort_safe = step.key in {
            "preflight", "backup", "boot", "recovery", "verify",
        }
        cb = getattr(self, "install_step_cb", None)
        if cb:
            try:
                self.root.after(0, lambda: cb(step, status, detail))
                self.root.after(0, self.refresh_actions)
            except tk.TclError:
                # 窗口已销毁时后台步骤不能因此中断；记录仍由 runner 写盘。
                pass

    def start_install(self, plan):
        if self.sm.busy:
            messagebox.showwarning("正在执行", "上一个操作还没结束")
            return
        if not self.sm.can(Action.INSTALL):
            messagebox.showwarning("当前状态不能执行", "整套安装只能从空闲或 U-Boot 网页开始；先重新检测。")
            return
        if not plan or not plan.executable:
            messagebox.showerror("方案不能执行", "当前方案有阻断项，先看“兼容性结论”。")
            return
        if not self.install_confirm.get():
            messagebox.showwarning(
                "请先确认",
                "请勾选“我已备份 BL2/FIP/系统，并接受刷错布局会导致无法启动”。",
            )
            return
        if plan.mode in ("layout", "first") and not self.install_erase.get():
            messagebox.showwarning(
                "需要单独确认",
                "布局转换/首刷会重建 ubi，系统区和配置都会清空。请勾选“首刷/布局转换”确认框。",
            )
            return
        if (plan.system and plan.system.transport == "ssh"
                and not self.var_ssh_pass.get() and not plan.first_install):
            messagebox.showwarning(
                "缺少 SSH 密码",
                "这个方案的系统层要 SSH sysupgrade；主界面“系统内直刷”的 root 密码为空。\n"
                "先填密码，或改成“只换引导”后手动刷系统。",
            )
            return
        detail = format_plan(plan)
        ok = messagebox.askokcancel(
            "确认整套安装",
            detail + "\n\n写入过程中绝对不能断电。继续？",
        )
        if not ok:
            return
        self.install_plan = plan
        self.install_source_state = self.sm.state
        ui_install.set_busy(self, True)
        self.log("\n=== 整套安装 ===\n" + detail + "\n")
        self.run_worker(self.task_install, plan, action=Action.INSTALL)

    def task_install(self, plan):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        self._install_boot_id_before = ""
        runner = InstallRunner(self, plan, progress)
        runner.run()

    def _install_md5s(self, paths):
        self.current_md5 = getattr(self, "current_md5", {}) or {}
        for path in paths:
            if not path:
                continue
            with open(path, "rb") as f:
                self.current_md5[path] = md5_data(f.read())

    def _install_actual_capacity(self, info):
        layout = info.layout
        ubi = (info.profile.ubi_size if info.profile else 0) or 0
        if layout in ("default", "ubootmod"):
            if ubi >= 180 * 1024 * 1024:
                return 256
            if ubi >= 100 * 1024 * 1024:
                return 128
            if self.detected_model:
                # default 的 256M 固定 mtdparts FIP 和 ubootmod 的 -(ubi)
                # 都可能读不到 ubi；串口自动识别到的物理容量可作为第二证据，
                # 防止 128/256 FIP 选错。有 ubi 时仍以 ubi 为准。
                t = str(self.detected_model).lower()
                if "256" in t:
                    return 256
                if "128" in t:
                    return 128
            return None
        nand = info.profile.nand_mb if info.profile else None
        if nand in (128, 256):
            return nand
        if self.detected_model:
            return 256 if "256" in self.detected_model else 128
        return None

    def _check_install_actual(self, plan, info, expected_layout):
        """用刚读到的真实布局核对预期阶段。

        写引导阶段的预期是“来源布局”（A 方案写 multi-layout FIP 时网页仍显示
        default，写完后才设 mtd_layout=stock）；重启后的预期才是目标布局。
        不能拿目标布局去卡写引导，否则 A 的 default→stock 会被自己拦住。
        """
        actual = info.layout
        if actual != expected_layout:
            raise FlashError(
                f"方案预期当前布局是 {expected_layout}，但设备实际是 {actual}。\n"
                "请关闭整套安装窗口，重新检测后再算方案。"
            )
        actual_cap = self._install_actual_capacity(info)
        if actual_cap and actual_cap != plan.capacity:
            raise FlashError(
                f"设备实际是 {actual_cap}M，但方案选择 {plan.capacity}M；容量不一致，停止。"
            )

    def _check_target_ubi(self, plan, info, require=False):
        """目标布局的 ubi 大小必须和计划一致；FIP/容量错时在写系统前停下。"""
        if not plan.target_ubi_mib:
            return
        actual = 0
        if info is not None:
            actual = getattr(info, "ubi_size", 0) or 0
            if not actual and getattr(info, "profile", None) is not None:
                actual = getattr(info.profile, "ubi_size", 0) or 0
        if not actual:
            if require:
                raise FlashError(
                    "目标 ubi 大小未读到，无法证明容量/FIP 变体正确；已停止。\n"
                    "请先在 recovery/系统里读 /proc/mtd 或确认 NAND 丝印，再重试。"
                )
            self.log("目标 ubi 大小未读到；只能继续按布局/容量结论执行。\n")
            return
        expected = plan.target_ubi_mib * 1024 * 1024
        if abs(actual - expected) > 1024 * 1024:
            raise FlashError(
                f"目标 ubi 大小不对：实际 {actual // 1024 // 1024} MiB，"
                f"计划 {plan.target_ubi_mib} MiB。\n"
                "可能 FIP 变体/容量选错，或布局环境没生效；先不要写系统。"
            )

    def install_preflight(self, plan, progress):
        source = self.install_source_state or self.sm.state
        progress("预检：核对启动方式、型号、容量和当前布局……", 2)
        if source is State.SSH_READY:
            raise FlashError(
                "整套安装必须从 U-Boot 网页救援页或空闲串口开始，不能从正在运行的 SSH 救援系统里直接开始。\n"
                "只升级系统请用主界面的“只升级系统”。"
            )
        if source is State.IDLE and not self.var_port.get() and not self.install_skip_serial.get():
            raise FlashError("没有串口：整套安装需要串口载入 BL2，或先让 U-Boot 网页在线。")
        if self.install_skip_serial.get() and source not in (State.IDLE, State.UBOOT_READY):
            raise FlashError("勾了“跳过串口”，但当前状态不能走网页直连。")
        if plan.system and plan.system.transport == "ssh" and not self.var_ssh_pass.get():
            if not plan.first_install:
                raise FlashError("系统层需要 SSH 密码；先填主界面“系统内直刷”的 root 密码。")
        if source is State.UBOOT_READY or self.install_skip_serial.get():
            info = inspect_web()
            self.fw_device = info.profile
            self.detected_layout = info.layout
            self.log(
                f"预检：网页 U-Boot {info.version}，型号 {info.model or '未读到'}，"
                f"当前布局 {info.layout}，ubi {info.ubi_size // 1024 // 1024} MiB\n"
            )
            if info.model and "cmcc" not in info.model.lower() and "mt7981" not in info.model.lower():
                raise FlashError(f"设备型号不匹配（读到 {info.model}），已停止。")
            if info.layout == "unknown" and not plan.first_install:
                raise FlashError("当前布局未知；先在主界面点“检测网页救援页”，确认后再来。")
            if not plan.first_install:
                self._check_install_actual(plan, info, plan.source_layout)
        elif plan.first_install:
            self.log(
                "D 首刷预检：当前布局未知/空白也可以；将走串口 BROM 载入 RAM BL2+FIP，"
                "再写 BL2+FIP。\n"
            )
        progress("预检通过", 8)
        return "启动方式、型号、容量预检通过"

    def install_backup(self, plan, progress):
        if not self.install_confirm.get():
            raise FlashError("没有确认“已备份”，停止。")
        if plan.mode in ("layout", "first") and not self.install_erase.get():
            raise FlashError("首刷/布局转换没有单独确认，停止。")
        progress("备份闸门：已确认人工备份/风险确认", 10)
        return "已确认你已人工备份；工具未自动备份，布局转换/首刷风险已确认"

    def install_boot(self, plan, progress):
        source = self.install_source_state or self.sm.state
        if source is State.UBOOT_READY or self.install_skip_serial.get():
            progress("U-Boot 网页已在线，跳过串口载入", 20)
            self.task_boot_web(auto=False)
            return "跳过串口，确认网页 U-Boot 在线"
        if not self.var_port.get():
            raise FlashError("没有串口，无法载入 BL2。")
        boot = plan.boot
        if not boot:
            raise FlashError("方案没有可用引导。")
        self._install_md5s([
            boot.bl2_ram_ddr3_path, boot.bl2_ram_ddr4_path,
            boot.bl2_path if boot.write_bl2 else "", boot.fip_path,
        ])
        selected_ddr = "DDR4" if "DDR4" in self.var_ddr.get() else "DDR3-BGA"
        alt_label = "DDR3-BGA" if selected_ddr == "DDR4" else "DDR4"
        alt_ram = boot.bl2_ram_ddr4_path if selected_ddr == "DDR3-BGA" else boot.bl2_ram_ddr3_path
        progress(f"串口载入：{selected_ddr}，失败自动试 {alt_label}", 12)
        self.task_boot(
            boot.bl2_ram_ddr3_path if selected_ddr == "DDR3-BGA" else boot.bl2_ram_ddr4_path,
            boot.bl2_path if boot.write_bl2 else None,
            boot.fip_path, boot.write_bl2,
            self.var_port.get(), False, selected_ddr, alt_ram, alt_label,
        )
        info = inspect_web()
        self.fw_device = info.profile
        self.detected_layout = info.layout
        if not plan.first_install:
            self._check_install_actual(plan, info, plan.source_layout)
        else:
            self.log(f"D 首刷：RAM U-Boot 已就绪，当前 flash 布局 {info.layout}（不要求匹配）。\n")
        return f"串口载入完成，U-Boot 网页就绪（{info.version}）"

    def install_write_boot(self, plan, progress):
        boot = plan.boot
        if not boot:
            raise FlashError("方案没有可用引导。")
        info = inspect_web()
        self.fw_device = info.profile
        self.detected_layout = info.layout
        if not plan.first_install:
            self._check_install_actual(plan, info, plan.source_layout)
        self._install_md5s([
            boot.bl2_path if boot.write_bl2 else "", boot.fip_path,
        ])
        # task_flash 用 detected_layout 复核“写之前布局没变”；这里放当前布局，
        # 不是目标布局。D 首刷允许任意来源布局，清空 detected_layout 跳过这层
        # 旧布局比对，但仍会核对型号和镜像 MD5。
        self.detected_layout = None if plan.first_install else self.fw_device.layout
        progress("写引导：BL2/FIP 写入，暂不重启", 25)
        self.task_flash(
            boot.bl2_path if boot.write_bl2 else None,
            boot.fip_path, boot.write_bl2, reboot=False,
        )
        return "BL2/FIP 写入并回读确认" if boot.write_bl2 else "FIP 写入并回读确认（BL2 保留）"

    def install_set_env(self, plan, progress):
        if not plan.env_updates:
            return "不需要设置布局环境"
        checked = []
        for name, value in plan.env_updates.items():
            progress(f"设置 U-Boot 环境：{name}={value}", 45)
            code, body = http_post_form(
                "http://192.168.1.1/env/set",
                {"name": name, "value": str(value)}, timeout=10,
            )
            text = body.decode("utf-8", "replace").strip()
            if code != 200 or text.lower() != "ok":
                raise FlashError(
                    f"设置 {name}={value} 失败：HTTP {code} {text[:200]}\n"
                    "FIP 已写入但布局环境未设置；不要直接重启，先用串口/网页核对。"
                )
            checked.append((name, str(value)))
            if name == "mtd_layout":
                # 作者新代码用 mtd_layout，旧版用 mtd_layout_label；两个都写，
                # 避免刷完新 FIP 后旧变量还把布局拉回去。
                code2, body2 = http_post_form(
                    "http://192.168.1.1/env/set",
                    {"name": "mtd_layout_label", "value": str(value)}, timeout=10,
                )
                text2 = body2.decode("utf-8", "replace").strip()
                if code2 != 200 or text2.lower() != "ok":
                    raise FlashError(
                        f"设置 mtd_layout_label={value} 失败：HTTP {code2} {text2[:200]}\n"
                        "FIP 已写入但旧布局变量未同步；不要直接重启。"
                    )
                checked.append(("mtd_layout_label", str(value)))
        # /env/set 返回 ok 只证明 env_set + env_save 的调用成功；再读 /env/list
        # 确认变量真的在当前环境里。空 NAND/无 UBI env 时这里能提前暴露
        # “看似保存、实际没持久化”的情况。
        progress("回读 U-Boot 环境变量确认……", 50)
        for name, value in checked:
            got = read_web_env(name)
            if got is not None and got.strip() == value:
                continue
            # A/B/C 可能刷到旧版 U-Boot：它只认 mtd_layout_label，不保存
            # mtd_layout。非 D 首刷允许用另一个变量回读确认；D 的新 FIP
            # 必须两个都真正保存，避免把“旧变量还在”当成成功。
            sibling = "mtd_layout_label" if name == "mtd_layout" else "mtd_layout"
            sibling_value = read_web_env(sibling) if not plan.first_install else None
            if sibling_value is not None and sibling_value.strip() == value:
                self.log(
                    f"回读：当前 U-Boot 没有保存 {name}，但 {sibling}={value} 已确认；"
                    "按旧版变量继续。\n"
                )
                continue
            raise FlashError(
                f"设置 {name}={value} 后回读不一致：读到 {got!r}\n"
                "FIP 已写入但布局环境未确认；不要直接重启，先用串口/网页核对。"
            )
        return "布局环境设置并回读确认：" + ", ".join(f"{k}={v}" for k, v in plan.env_updates.items())

    def install_reboot(self, plan, progress):
        progress("重启设备，等待新引导上线……", 55)
        reboot_error = ""
        try:
            code, _ = http_post_empty("http://192.168.1.1/reboot", timeout=10)
            if code != 200:
                reboot_error = f"HTTP {code}"
                self.log(f"/reboot 返回 HTTP {code}；仍以网页是否断开为准。\n")
        except Exception as e:
            # /reboot 常常在设备复位瞬间断开连接，这本身不能判失败；
            # 真正的判据是下面“旧网页是否真的断开”。
            reboot_error = str(e)
            self.log(f"/reboot 没收到响应（可能设备已立刻重启）：{e}\n")
        # C 的系统层是 SSH；U-Boot 可能很快把系统拉起来，网页会消失。
        # D 首刷必须先回到 U-Boot 网页，才能上传 initramfs；不能按 SSH 提前跳过网页等待。
        wait_web = plan.first_install or not (plan.system and plan.system.transport == "ssh")
        # 不论哪种方案都先确认旧网页真的断开：C 也要确认 /reboot 真的执行，
        # 否则会把“旧 U-Boot 还在”当成“新引导已上线”。
        progress("确认旧 U-Boot 网页已断开……", 57)
        try:
            wait_http_down(timeout=20, cancel_check=self.check_cancel)
        except FlashError as e:
            raise FlashError(
                "重启请求发出后，U-Boot 网页一直没有断开；不能继续。\n"
                "先看串口/电源，确认设备是否真的在重启。\n"
                f"/reboot 结果：{reboot_error or '已发出'}\n"
                f"等待断开错误：{e}"
            )
        try:
            wait_http_ready(timeout=30 if not wait_web else 240, cancel_check=self.check_cancel)
        except FlashError as e:
            if not wait_web:
                progress("U-Boot 网页未保持，等待系统 SSH 启动……", 60)
                return "已重启；网页未保持，后续用 SSH 验证"
            if plan.mode == "boot_only":
                # 只换引导时，U-Boot 可能直接启动了原系统，网页消失不一定是失败；
                # 但不能算成功，交给 verify 再确认。
                progress("网页未保持，可能已启动原系统；转未确认", 60)
                return "已重启；网页未保持，未自动验证，请用串口/③ 再确认"
            raise FlashError(
                "重启后 U-Boot 网页没有重新上线。\n"
                "可能 FIP/布局不对，也可能正在启动系统；先看串口，不要重复刷。\n"
                f"原错误：{e}"
            )
        info = inspect_web()
        if info.layout != plan.target_layout:
            raise FlashError(
                f"重启后布局是 {info.layout}，目标是 {plan.target_layout}。\n"
                "布局环境没有生效或 FIP 不匹配；先不要继续写系统。"
            )
        self._check_target_ubi(plan, info)
        self.fw_device = info.profile
        self.detected_layout = info.layout
        return f"新引导已上线：{info.layout} / ubi {info.ubi_size // 1024 // 1024} MiB"

    def install_recovery(self, plan, progress):
        """D 首刷：把 ubootmod initramfs 上传到 U-Boot 内存并启动。

        这个步骤只写 RAM，不写 flash；/result 后 U-Boot 会跳进 initramfs，
        网页可能立刻断开，所以连接断开不能直接判失败。最终以 recovery 的
        SSH 是否能连上、布局是否为 ubootmod 为准。
        """
        if not plan.recovery_image:
            raise FlashError("D 首刷没有 recovery 镜像，停止。")
        progress("等待 U-Boot 网页，准备载入 recovery……", 58)
        wait_http_ready(timeout=120, cancel_check=self.check_cancel)
        info = inspect_web()
        if info.layout != plan.target_layout:
            raise FlashError(
                f"载入 recovery 前布局是 {info.layout}，目标是 {plan.target_layout}；停止。"
            )
        self._check_target_ubi(plan, info)
        self.fw_device = info.profile
        self.detected_layout = info.layout
        data = self.read_file(plan.recovery_image.path)
        progress(f"上传 recovery 到内存（{len(data)} 字节）……", 61)
        self.check_cancel()
        try:
            code, body = http_post_multipart(
                "http://192.168.1.1/upload", "initramfs",
                os.path.basename(plan.recovery_image.path), data, timeout=300,
            )
        except FlashError:
            # 上传只进 RAM；等待网页恢复后重传一次是安全的。
            progress("recovery 上传连接中断，等待 U-Boot 网页恢复……", 61)
            wait_http_ready(timeout=90, cancel_check=self.check_cancel)
            code, body = http_post_multipart(
                "http://192.168.1.1/upload", "initramfs",
                os.path.basename(plan.recovery_image.path), data, timeout=300,
            )
        text = body.decode("utf-8", "replace").strip()
        if code != 200 or not re.match(r"^\d+\s+[0-9a-f]{32}", text):
            raise FlashError(f"recovery 上传失败：HTTP {code} {text[:300]}")
        parts = text.split()
        size_remote = int(parts[0])
        md5_remote = parts[1]
        md5_local = md5_data(data)
        if size_remote != len(data) or md5_remote.lower() != md5_local:
            raise FlashError(
                f"recovery 校验不一致：设备 {size_remote}/{md5_remote}，"
                f"本地 {len(data)}/{md5_local}"
            )
        progress("recovery 已上传，启动临时系统……", 66)
        self.check_cancel()
        result_error = ""
        try:
            code, body = post_result(timeout=120)
        except FlashError as e:
            # /result 成功后 U-Boot 会立刻跳 initramfs，连接断开很常见；
            # 不把断开当失败，继续用 SSH 验证；连不上再报“未确认”。
            result_error = str(e)
            self.log(f"recovery /result 连接中断（可能已开始启动）：{e}\n")
        else:
            text = body.decode("utf-8", "replace").strip()
            if code != 200:
                raise FlashError(f"recovery 启动失败：HTTP {code} {text[:300]}")
            if not text.startswith("success"):
                raise FlashError(f"recovery 启动失败：{text[:300]}")
        try:
            wait_http_down(timeout=20, cancel_check=self.check_cancel)
        except FlashError:
            # 有些 U-Boot 会保留网页；只要下面 SSH 能起来就行。
            pass
        progress("等待 recovery 的 SSH……", 70)
        host = self._install_ssh_host(plan)
        try:
            s, info = self._wait_install_ssh(timeout=180, host=host)
        except FlashError as e:
            suffix = f"\n/result 异常：{result_error}" if result_error else ""
            raise FlashError(
                "recovery 启动结果未确认：没有等到临时系统的 SSH。\n"
                "先看串口/U-Boot 网页，不要直接重刷。\n"
                f"最后错误：{e}{suffix}"
            )
        try:
            if not info.profile:
                raise FlashError("recovery SSH 已连上，但读不到布局/分区。")
            layout = info.profile.layout
            if layout != plan.target_layout:
                raise FlashError(
                    f"recovery 布局是 {layout}，目标是 {plan.target_layout}；停止。"
                )
            self._check_target_ubi(plan, info)
            self.fw_device = info.profile
            self.detected_layout = layout
        finally:
            s.close()
        return f"recovery 已启动：{host} / {plan.target_layout}"

    def install_erase_ubi(self, plan, progress):
        if not plan.first_install:
            return "不是 D 首刷，跳过清 UBI"
        progress("SSH 进 recovery，清空旧 ubi……", 73)
        host = self._install_ssh_host(plan)
        s, info = self._wait_install_ssh(timeout=120, host=host)
        try:
            if not info.profile or info.profile.layout != plan.target_layout:
                layout = info.profile.layout if info.profile else "unknown"
                raise FlashError(
                    f"清 UBI 前布局是 {layout}，目标是 {plan.target_layout}；停止。"
                )
            # 清 UBI 是不可逆的数据删除；必须在 mtd erase 之前证明
            # recovery 读到的 ubi 大小就是计划目标，不能等写完系统再发现。
            self._check_target_ubi(plan, info, require=True)
            if not getattr(self, "_install_boot_id_before", ""):
                self._install_boot_id_before = info.boot_id or ""
            rc, out, err = s.run(
                "command -v mtd 2>/dev/null || command -v /usr/sbin/mtd 2>/dev/null"
            )
            mtd = out.strip().splitlines()[0] if out.strip() else ""
            if rc != 0 or not mtd:
                raise FlashError("recovery 里没有 mtd 命令，无法清 ubi；停止。")
            rc, out, err = s.run("cat /proc/mtd 2>/dev/null")
            if rc != 0 or not out.strip():
                raise FlashError("recovery 读不到 /proc/mtd，不能清 ubi；停止。")
            ubi_line = ""
            for line in out.splitlines():
                if 'ubi' in line.lower() and ':' in line:
                    ubi_line = line.strip()
                    break
            if not ubi_line:
                raise FlashError("recovery 的 /proc/mtd 里没有 ubi 分区，不能清；停止。")
            mtd_num = ubi_line.split(':', 1)[0].strip()
            # initramfs 可能已经自动 attach 了 ubi；直接 mtd erase 会 EBUSY。
            # 先 detach（不存在/未安装不算失败），再擦；仍失败才用 ubiformat。
            s.run(
                "if command -v ubidetach >/dev/null 2>&1; then "
                f"ubidetach -p /dev/{mtd_num} 2>/dev/null || true; fi",
                timeout=60,
            )
            rc, out, err = s.run(f"{mtd} erase ubi", timeout=900)
            if rc != 0:
                self.log(
                    f"mtd erase ubi 失败（{(out + err).strip()[:200]}），"
                    f"尝试 ubiformat /dev/{mtd_num}……\n"
                )
                rc2, out2, err2 = s.run(
                    f"if command -v ubiformat >/dev/null 2>&1; then "
                    f"ubiformat /dev/{mtd_num} -y; else exit 127; fi",
                    timeout=900,
                )
                if rc2 != 0:
                    raise FlashError(
                        "清 ubi 失败：mtd erase 和 ubiformat 都没成功。\n"
                        f"mtd: {(out + err).strip()[:300]}\n"
                        f"ubiformat: {(out2 + err2).strip()[:300] or '命令不存在'}"
                    )
            s.run("sync", timeout=60)
        finally:
            s.close()
        return "旧 ubi 已清空"

    def _install_ssh_host(self, plan=None):
        if plan is not None:
            host = getattr(plan, "ssh_host", "") or ""
            if host:
                return host
        return self.var_ssh_host.get().strip() or "192.168.10.1"

    def _wait_install_ssh(self, timeout=240, host=None):
        if not host:
            host = self.var_ssh_host.get().strip() or "192.168.10.1"
        try:
            port = int(self.var_ssh_port.get().strip() or "22")
        except ValueError:
            port = 22
        user = self.var_ssh_user.get().strip() or "root"
        pwd = self.var_ssh_pass.get()
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            self.check_cancel()
            s = None
            try:
                s = SshSession(host, port, user, pwd)
                info = inspect_ssh(s)
                return s, info
            except FlashError as e:
                last = e
                if s:
                    s.close()
                time.sleep(3)
        raise FlashError(f"等待 SSH 超时：{last}")

    def install_write_system(self, plan, progress):
        if not plan.system:
            return "没有系统步骤"
        system = plan.system
        if system.transport == "web":
            progress("等待 U-Boot 网页，准备写系统……", 65)
            wait_http_ready(timeout=120, cancel_check=self.check_cancel)
            info = inspect_web()
            if info.layout != plan.target_layout:
                raise FlashError(
                    f"写系统前布局是 {info.layout}，目标是 {plan.target_layout}；停止。"
                )
            self._check_target_ubi(plan, info)
            self.fw_device = info.profile
            self.detected_layout = info.layout
            progress(f"网页写系统：{os.path.basename(system.path)}", 70)
            try:
                result = self.task_firmware_upload(system.path)
            except FlashError as e:
                text = str(e)
                # 连接在“写完/重启”瞬间断掉，不能判失败；交给 verify 用 SSH 再确认。
                if "固件写入结果未确认" in text:
                    return "系统写入结果未确认：" + text + "\n请用 SSH/串口确认，不要重复刷。"
                raise
            if result == "reboot-unconfirmed":
                return "系统已写入；重启请求未确认，未自动验证，请手动重启后看串口/SSH"
            return "系统已通过 U-Boot 网页写入；已确认旧网页断开，系统版本待验证"
        if system.transport == "ssh":
            if not self.var_ssh_pass.get() and not plan.first_install:
                raise FlashError(
                    "C/SSH 系统写入需要 SSH 密码；主界面“系统内直刷”里的密码为空。\n"
                    "先填 root 密码，或改用只写引导 + 手动 sysupgrade。"
                )
            progress("等待目标系统 SSH……", 65)
            host = self._install_ssh_host(plan)
            s, info = self._wait_install_ssh(timeout=240, host=host)
            try:
                if not info.profile:
                    raise FlashError("SSH 已连上，但没读到设备布局/分区；不能继续 sysupgrade。")
                if info.profile.layout != plan.target_layout:
                    raise FlashError(
                        f"SSH 读到布局 {info.profile.layout}，目标是 {plan.target_layout}；停止。"
                    )
                self._check_target_ubi(plan, info)
                if not getattr(self, "_install_boot_id_before", ""):
                    self._install_boot_id_before = info.boot_id or ""
                self.fw_device = info.profile
                self.detected_layout = info.profile.layout
                self.fw_image = parse_firmware(system.path)
                self.fw_report = check_compatibility(info.profile, self.fw_image)
                if self.fw_report.level == "red":
                    raise FlashError("SSH 系统兼容性复核失败：" + "；".join(self.fw_report.reasons))
            finally:
                s.close()
            try:
                port = int(self.var_ssh_port.get().strip() or "22")
            except ValueError as e:
                raise FlashError("SSH 端口不是数字，停止 sysupgrade。") from e
            progress(f"SSH sysupgrade：{os.path.basename(system.path)}", 75)
            try:
                self.task_fw_sysupgrade(
                    host,
                    port,
                    self.var_ssh_user.get().strip() or "root",
                    self.var_ssh_pass.get(), system.path, keep_config=False,
                    silent=True,
                )
            except FlashError as e:
                text = str(e)
                # 已经交给 sysupgrade、只是没确认重启：不能算失败，也不能算成功。
                if ("sysupgrade 已发出" in text or "没能确认设备重新启动" in text
                        or "sysupgrade 后 SSH 已连上" in text):
                    return "系统 sysupgrade 已发出，但未确认重启/新系统：" + text + "\n请用串口/③ 确认，不要重复刷。"
                raise
            return "系统已通过 SSH sysupgrade 写入"
        raise FlashError(f"不支持的 systems transport：{system.transport}")

    def install_verify(self, plan, progress):
        progress("验证：重新读取设备状态……", 90)
        if plan.system:
            if not self.var_ssh_pass.get():
                # 没有 SSH 密码就不要空等 180 秒；明确“未确认”，不能假绿。
                return (
                    "系统已写入；但没有提供 SSH 密码，未自动验证。"
                    "请用主界面 ③ 或 SSH 确认布局/版本后再使用。"
                )
            try:
                s, info = self._wait_install_ssh(
                    timeout=180, host=self._install_ssh_host(plan)
                )
            except FlashError as e:
                # 系统写入后 SSH 没起来不等于写失败；但必须明确“未确认”。
                return f"系统已写入，但 SSH 验证未完成：{e}。请用主界面 ③ 再检测。"
            try:
                layout = info.profile.layout if info.profile else "unknown"
                if layout != plan.target_layout:
                    raise FlashError(
                        f"验证失败：系统布局是 {layout}，目标是 {plan.target_layout}。"
                    )
                if getattr(info, "recovery", False):
                    raise FlashError(
                        "验证失败：SSH 连到的是 recovery/initramfs，不是刚写入的正式系统。"
                    )
                self._check_target_ubi(plan, info)
                model = info.model or (info.profile.model if info.profile else "")
                if model and "cmcc" not in model.lower() and "mt7981" not in model.lower():
                    raise FlashError(f"验证失败：型号是 {model}。")

                expected_version = getattr(plan.system, "version", "") or ""
                actual_version = info.version or ""
                if expected_version:
                    if not actual_version:
                        return (
                            "系统已写入，但读不到系统版本，版本未确认；"
                            "请用主界面 ③ 再检测。"
                        )
                    if not _version_matches(expected_version, actual_version):
                        raise FlashError(
                            f"验证失败：目标版本是 {expected_version}，"
                            f"实际读到 {actual_version}。\n"
                            "系统可能没有真正升级到目标版本；先不要继续操作。"
                        )

                before_boot_id = getattr(self, "_install_boot_id_before", "") or ""
                if before_boot_id:
                    actual_boot_id = getattr(info, "boot_id", "") or ""
                    if not actual_boot_id:
                        return (
                            "系统已写入，但读不到 boot_id，无法证明设备已重启到新系统；"
                            "请用串口/③ 再确认。"
                        )
                    if actual_boot_id == before_boot_id:
                        raise FlashError(
                            "验证失败：boot_id 与写入前相同，设备没有真正重启到新系统。"
                        )
                return (
                    f"验证通过：{model or 'CMCC-A10'} / {layout} / "
                    f"{actual_version or '版本未读到'}"
                )
            finally:
                s.close()
        try:
            info = inspect_web()
        except FlashError:
            return "只写引导：网页未保持，未能自动验证；请用串口/③ 再确认。"
        if info.layout != plan.target_layout:
            raise FlashError(
                f"验证失败：网页布局是 {info.layout}，目标是 {plan.target_layout}。"
            )
        self._check_target_ubi(plan, info)
        return f"验证通过：U-Boot 网页布局 {info.layout}"

    # ---------- 固件安装 / 升级 ----------
    def open_firmware_window(self):
        ui_firmware.open(self)

    def refresh_fw_window(self):
        ui_firmware.refresh(self)

    def start_fw_inspect(self):
        if self.sm.busy:
            messagebox.showwarning("正在执行", "等当前操作结束再检测")
            return
        if self.sm.state == State.SSH_READY:
            self.start_fw_inspect_ssh()
        elif self.sm.state == State.UBOOT_READY:
            self.start_fw_inspect_web()
        else:
            messagebox.showwarning("还不能检测", "先检测网页救援页，或先 SSH 检测系统。")

    def start_fw_inspect_ssh(self):
        if not self.sm.can(Action.FW_INSPECT):
            messagebox.showwarning("当前状态不能执行", "等当前操作结束再检测")
            return
        host = self.var_ssh_host.get().strip()
        if not host:
            messagebox.showerror("缺少地址", "请填路由器的 IP")
            return
        try:
            port = int(self.var_ssh_port.get().strip() or "22")
        except ValueError:
            port = 22
        self.run_worker(
            self.task_fw_inspect_ssh, host, port,
            self.var_ssh_user.get().strip() or "root", self.var_ssh_pass.get(),
            action=Action.FW_INSPECT,
        )

    def task_fw_inspect_ssh(self, host, port, user, pwd):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        progress(f"固件检查：SSH 连接 {host}:{port} ……", 5)
        s = SshSession(host, port, user, pwd)
        try:
            info = inspect_ssh(s)
            self.fw_device = info.profile
            self.ssh_parts = info.parts
            self.detected_layout = (
                info.profile.layout if info.profile and info.profile.layout != "unknown"
                else info.layout_hint
            )
            self._apply_ssh_capacity(info)
            progress("已读取 /proc/mtd、cmdline、release、ubus、fw_printenv", 70)
            self.log(
                "\n=== 固件环境检查（SSH）===\n"
                f"型号：{info.model or '未知'}\n"
                f"布局：{info.profile.layout if info.profile else 'unknown'}\n"
                f"ubi：{(info.profile.ubi_size // 1024 // 1024) if info.profile else 0} MiB\n"
                f"NMBM：{info.profile.nmbm if info.profile else None}\n"
                f"系统：{info.version or '未知'}\n"
                f"cmdline：{info.cmdline[:180]}\n"
            )
            progress("环境检查完成", 100)
        finally:
            s.close()

    def start_fw_inspect_web(self):
        if not self.sm.can(Action.FW_INSPECT):
            messagebox.showwarning("当前状态不能执行", "等当前操作结束再检测")
            return
        self.run_worker(self.task_fw_inspect_web, action=Action.FW_INSPECT)

    def task_fw_inspect_web(self):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        progress("固件检查：读取 U-Boot /sysinfo ……", 10)
        info = inspect_web()
        self.fw_device = info.profile
        self.detected_layout = info.layout
        self._apply_web_capacity(info.layout, info.ubi_size, "固件检查")
        self.root.after(0, lambda: self.var_webdirect.set(True))
        self.log(
            "\n=== 固件环境检查（U-Boot 网页）===\n"
            f"U-Boot：{info.version}\n"
            f"型号：{info.model or '未知'}\n"
            f"布局：{info.layout}\n"
            f"ubi：{info.ubi_size // 1024 // 1024} MiB\n"
            f"current_parts：{info.current_parts[:200]}\n"
        )
        progress("环境检查完成", 100)

    def start_fw_sysupgrade(self):
        if not self.sm.can(Action.FW_SYSUPGRADE):
            messagebox.showwarning("当前状态不能执行", "sysupgrade 只在 SSH 已连接、状态为“系统内可写”时可用。")
            return
        if not self.fw_image or not self.fw_report or self.fw_report.route != "sysupgrade":
            messagebox.showwarning("路线不对", "当前固件不是可用的 sysupgrade 路线")
            return
        if not self.fw_confirm.get():
            messagebox.showwarning("请先确认", "请勾选“我已备份，并确认刷错布局会导致无法启动”")
            return
        mode = "保留配置" if self.fw_keep_config.get() else "不保留配置（sysupgrade -n）"
        ok = messagebox.askokcancel(
            "确认 sysupgrade",
            f"文件：{os.path.basename(self.fw_image.path)}\n"
            f"当前布局：{self.fw_device.layout if self.fw_device else '?'}\n"
            f"方式：{mode}\n\n"
            "sysupgrade 会先做镜像测试，再交给 OpenWrt 写入；写入期间不要断电。\n"
            "如果镜像测试不通过，会停在原系统。继续？",
        )
        if not ok:
            return
        host = self.var_ssh_host.get().strip()
        try:
            port = int(self.var_ssh_port.get().strip() or "22")
        except ValueError:
            port = 22
        self.log(f"\n=== 固件 sysupgrade ===\n{self.fw_image.path}\n")
        self.run_worker(
            self.task_fw_sysupgrade, host, port,
            self.var_ssh_user.get().strip() or "root", self.var_ssh_pass.get(),
            self.fw_image.path, bool(self.fw_keep_config.get()),
            action=Action.FW_SYSUPGRADE,
        )

    def _wait_ssh_reconnect(self, host, port, user, pwd, timeout=240, old_boot_id=None,
                            old_uptime=None):
        deadline = time.time() + timeout
        last = ""
        while time.time() < deadline:
            self.check_cancel()
            s = None
            try:
                s = SshSession(host, port, user, pwd)
                rc, out, err = s.run("cat /etc/openwrt_release 2>/dev/null")
                if rc != 0:
                    last = err.strip()[-200:]
                else:
                    _, mtd_text, _ = s.run("cat /proc/mtd")
                    _, model, _ = s.run(
                        "cat /tmp/sysinfo/model 2>/dev/null || cat /proc/device-tree/model 2>/dev/null"
                    )
                    _, boot_id, _ = s.run("cat /proc/sys/kernel/random/boot_id 2>/dev/null")
                    boot_id = boot_id.strip()
                    _, uptime_text, _ = s.run("cat /proc/uptime 2>/dev/null")
                    new_uptime = None
                    try:
                        new_uptime = float(uptime_text.split()[0])
                    except (ValueError, IndexError):
                        pass
                    # boot_id 没变说明连到的还是旧系统，sysupgrade 尚未真正重启；
                    # 继续等，不能把“又 SSH 上了”当成升级成功。
                    # 老系统没有 boot_id 时，用 uptime 是否回零做第二证据。
                    rebooted = True
                    if old_boot_id:
                        if not boot_id or boot_id == old_boot_id:
                            rebooted = False
                    elif old_uptime is not None:
                        if new_uptime is None or new_uptime >= old_uptime:
                            rebooted = False
                    if not rebooted:
                        last = "SSH 已连上，但 boot_id/uptime 未变或读不到，设备还没重启"
                    else:
                        return out, mtd_text, model.strip().replace("\x00", ""), boot_id
            except FlashError as e:
                last = str(e)
            finally:
                if s is not None:
                    s.close()
            time.sleep(5)
        raise FlashError(
            f"sysupgrade 后 {timeout} 秒内没有重新连上 SSH。\n"
            f"最后错误：{last}\n"
            "可能仍在重启、IP 变了，或镜像没有启动；用串口/网页救援页确认，不要反复盲目重刷。"
        )

    def task_fw_sysupgrade(self, host, port, user, pwd, path, keep_config=False, silent=False):
        self._verify_selected_builtin(path)
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        progress(f"SSH 连接 {host} ……", 3)
        s = SshSession(host, port, user, pwd)
        try:
            rc, sysup, _ = s.run("command -v sysupgrade 2>/dev/null")
            if rc != 0 or not sysup.strip():
                raise FlashError("设备上没有 sysupgrade 命令；这条路线不可用，改走网页/TFTP。")
            # sysupgrade 前再核对型号/布局：固件窗口分析后设备可能换过，
            # 不能拿旧 DeviceProfile 的结论直接写。
            self._ensure_cmcc_model(s, "sysupgrade")
            current_info = inspect_ssh(s)
            expected_layout = getattr(getattr(self, "fw_device", None), "layout", "unknown")
            if (expected_layout not in ("", "unknown")
                    and current_info.profile and current_info.profile.layout != "unknown"
                    and current_info.profile.layout != expected_layout):
                raise FlashError(
                    f"当前布局已变化：分析时是 {expected_layout}，现在是 {current_info.profile.layout}。\n"
                    "已停止 sysupgrade；重新检测环境/重新分析固件后再来。"
                )
            rc, out, _ = s.run("df -k /tmp | tail -1")
            avail = 0
            fields = out.split()
            if len(fields) >= 4:
                try:
                    avail = int(fields[3]) * 1024
                except ValueError:
                    pass
            need = os.path.getsize(path) * 2 + 2 * 1024 * 1024
            if avail and avail < need:
                raise FlashError(f"/tmp 空间不足：剩 {avail // 1024} KiB，需要约 {need // 1024} KiB")
            remote = "/tmp/mtkfw-" + re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(path))
            progress(f"上传到 {remote} ……", 15)
            s.put(path, remote)
            rc, out, err = s.run(f"md5sum {remote}")
            remote_md5 = out.split()[0].lower() if out.split() else ""
            with open(path, "rb") as f:
                local_md5 = md5_data(f.read())
            if remote_md5 != local_md5:
                raise FlashError(f"上传后 MD5 不一致：设备 {remote_md5}，本地 {local_md5}")
            progress("镜像测试 sysupgrade -T ……", 35)
            rc, out, err = s.run(f"sysupgrade -T {remote}", timeout=180)
            test_msg = (out + err).strip()
            if rc != 0:
                low = test_msg.lower()
                if any(x in low for x in ("invalid option", "unknown option",
                                           "unrecognized", "usage")):
                    self.log("此系统的 sysupgrade 不支持 -T，跳过测试（仍会做上传 MD5 校验）。\n")
                else:
                    raise FlashError(f"镜像测试失败（sysupgrade -T）：{test_msg[:500]}")
            else:
                self.log(f"镜像测试通过：{test_msg[-300:]}\n")
            try:
                _, before_boot_id, _ = s.run("cat /proc/sys/kernel/random/boot_id 2>/dev/null")
                before_boot_id = before_boot_id.strip()
                _, before_uptime_text, _ = s.run("cat /proc/uptime 2>/dev/null")
                try:
                    before_uptime = float(before_uptime_text.split()[0])
                except (ValueError, IndexError):
                    before_uptime = None
            except FlashError:
                before_boot_id = ""
                before_uptime = None
            if not before_boot_id and before_uptime is None:
                raise FlashError(
                    "读不到重启前的 boot_id 和 uptime，无法确认 sysupgrade 后是否真的重启。\n"
                    "已停止，未执行 sysupgrade；请换用网页/TFTP 路线，或先检查设备。"
                )
            cmd = ("sysupgrade " if keep_config else "sysupgrade -n ") + remote
            progress("执行 " + cmd, 50)
            try:
                rc, out, err = s.run(cmd, timeout=60)
            except FlashError as e:
                # 连接被重启切断是正常的；真正的返回码失败在下面单独处理
                self.log(f"sysupgrade 连接中断（通常表示开始重启）：{e}\n")
            else:
                if rc != 0:
                    raise FlashError(f"sysupgrade 返回失败：{(out + err).strip()[:500]}")
            progress("已交给 sysupgrade，等待重启并重新连 SSH ……", 65)
            for _ in range(10):
                self.check_cancel()
                time.sleep(1)
            try:
                release, mtd_text, model, after_boot_id = self._wait_ssh_reconnect(
                    host, port, user, pwd, timeout=240, old_boot_id=before_boot_id,
                    old_uptime=before_uptime,
                )
            except FlashError as e:
                # “没收到重启后的 SSH”不等于失败，更不能算成功。
                # 明确抛错，让状态机退回 IDLE；用户用串口/网页确认后再重试。
                raise FlashError(
                    "sysupgrade 已发出，但工具没能确认设备重新启动并连上 SSH。\n"
                    "这不代表刷机失败，也不代表成功；先看串口/网页救援页，不要反复盲目重刷。\n"
                    f"最后错误：{e}"
                )
            fields = {}
            for line in release.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    fields[k.strip()] = v.strip().strip('"').strip("'")
            desc = fields.get("DISTRIB_DESCRIPTION") or fields.get("DISTRIB_RELEASE") or "未知"
            target_version = ""
            image = getattr(self, "fw_image", None)
            if image is not None:
                target_version = getattr(image, "version", "") or ""
            if not target_version:
                builtin = getattr(self, "fw_builtin", None)
                if builtin is not None:
                    target_version = getattr(builtin, "version", "") or ""
            if target_version and not _version_matches(target_version, desc):
                raise FlashError(
                    f"sysupgrade 后版本不匹配：目标是 {target_version}，设备读到 {desc}。\n"
                    "设备可能还在旧系统，或镜像没有真正应用；先不要重复刷。"
                )
            new_parts, _ = parse_mtd_table(mtd_text)
            if not new_parts:
                raise FlashError(
                    "sysupgrade 后 SSH 已连上，但重新读 /proc/mtd 为空，无法确认新系统分区表。\n"
                    "先看串口/网页确认系统是否正常，再点 ③ 重新检测；不要拿旧分区表继续写。"
                )
            new_profile = profile_from_parts(
                new_parts, model=model or (self.fw_device.model if self.fw_device else ""),
                source="ssh", version=desc,
            )
            old_layout = self.fw_device.layout if self.fw_device else "unknown"
            self.fw_device = new_profile
            if new_profile.layout != "unknown":
                self.detected_layout = new_profile.layout
            self._apply_web_capacity(new_profile.layout, new_profile.ubi_size, "sysupgrade 后")
            self.ssh_parts = new_parts or self.ssh_parts
            if new_parts:
                self.root.after(0, lambda ps=new_parts, fp=find_part(new_parts, ["fip"]),
                                bp=find_part(new_parts, ["bl2"]):
                                self.apply_ssh_parts(ps, fp, bp))
            if self.fw_image:
                self.fw_report = check_compatibility(new_profile, self.fw_image)
            layout_note = ""
            if new_profile.layout != old_layout:
                layout_note = f"\n注意：布局从 {old_layout} 变成 {new_profile.layout}，先核对再继续。"
            progress(f"设备已重新连上：{desc}", 100)
            if not silent:
                self.root.after(0, lambda d=desc, n=layout_note: messagebox.showinfo(
                    "sysupgrade 完成",
                    f"设备已重新连上 SSH。\n系统版本：{d}\n型号：{model or '未读到'}\n\n"
                    "已重新读 /proc/mtd；如果布局/型号和预期不一致，先不要继续操作。" + n,
                ))
        finally:
            s.close()

    def start_fw_web_upload(self):
        if not self.sm.can(Action.FW_UPLOAD):
            messagebox.showwarning("当前状态不能执行", "需要 U-Boot 网页救援页在线")
            return
        if not self.fw_image or not self.fw_report or self.fw_report.route != "web":
            messagebox.showwarning("路线不对", "当前固件/环境不是网页上传路线")
            return
        if not self.fw_confirm.get():
            messagebox.showwarning("请先确认", "请勾选“我已备份，并确认刷错布局会导致无法启动”")
            return
        ok = messagebox.askokcancel(
            "确认 U-Boot 网页上传",
            f"文件：{os.path.basename(self.fw_image.path)}\n"
            f"当前布局：{self.fw_device.layout if self.fw_device else '?'}\n\n"
            "U-Boot 会把它写入 ubi；写入完成后由本工具发 /reboot。\n"
            "U-Boot 自身只校验镜像完整性，不校验型号/布局；本窗口已经替你核对过。继续？",
        )
        if not ok:
            return
        self.log(f"\n=== 网页上传固件 ===\n{self.fw_image.path}\n")
        self.run_worker(self.task_firmware_upload, self.fw_image.path, action=Action.FW_UPLOAD)

    # ---------- 日志 ----------
    def log(self, text):
        self.log_queue.put(text)

    def drain_log(self):
        try:
            while True:
                text = self.log_queue.get_nowait()
                self.txt.configure(state="normal")
                self.txt.insert("end", text)
                self.txt.see("end")
                self.txt.configure(state="disabled")
        except queue.Empty:
            pass
        self.root.after(100, self.drain_log)

    # ---------- 镜像选择 ----------
    def variant_key(self):
        label = self.var_variant.get()
        for key, v in PROFILES.items():
            if v["label"] == label:
                return key
        return "default"

    def model_key(self):
        if self.detected_model:
            return self.detected_model
        return "cmcc_a10_256m" if "256" in self.var_model.get() else "cmcc_a10"

    def pick_images(self):
        key = self.variant_key()
        model = self.model_key()
        ddr = "ddr4" if "DDR4" in self.var_ddr.get() else "ddr3-bga"
        info = pick_image_files(self.manifest, key, model, ddr)
        self.current_md5 = info["md5"]
        return info["bl2_ram"], info["bl2_flash"], info["fip"], info["write_bl2"]

    # ---------- ③/④ SSH 直刷 ----------
    def start_ssh_probe(self):
        if not self.sm.can(Action.SSH_PROBE):
            messagebox.showwarning("当前状态不能执行", "等当前操作结束再检测")
            return
        host = self.var_ssh_host.get().strip()
        if not host:
            messagebox.showerror("缺少地址", "请填路由器的 IP")
            return
        try:
            port = int(self.var_ssh_port.get().strip() or "22")
        except ValueError:
            port = 22
        self.ssh_parts = None
        self.run_worker(
            self.task_ssh_probe, host, port,
            self.var_ssh_user.get().strip() or "root", self.var_ssh_pass.get(),
            action=Action.SSH_PROBE,
        )

    def task_ssh_probe(self, host, port, user, pwd):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        progress(f"SSH 连接 {host}:{port} ……", 5)
        s = SshSession(host, port, user, pwd)
        try:
            progress("读取 /proc/mtd、release、ubus、fw_printenv、dmesg ……", 15)
            info = inspect_ssh(s)
            self.ssh_parts = info.parts
            self.fw_device = info.profile
            progress(f"读到 {len(info.parts)} 个 mtd 分区", 35)

            self.log("\n分区表：\n")
            for p in info.parts:
                w = info.write_status.get(p["dev"])
                flag = "可写" if w else ("只读" if w is False else "未知")
                self.log(f"  {p['dev']:<6} {p['size'] // 1024:>8} KiB  {p['name']:<12} {flag}\n")
            if not info.mtd_ok:
                self.log("警告：系统里没有 mtd 命令，④/恢复会失败；先安装 mtd 工具。\n")
            if info.ro_boot:
                self.log(f"写保护：{','.join(info.ro_boot)} 是只读，④ 之前要先解锁 mtd-rw。\n")

            self._apply_ssh_capacity(info)
            self.detected_layout = (
                info.profile.layout
                if info.profile and info.profile.layout != "unknown"
                else info.layout_hint
            )
            self.log(
                f"\n型号：{info.model or '未知'}\n"
                f"NAND：{info.nand_mb or '?'} MiB"
                f"（来源 {info.nand_mb_source or '未读到'}；分区表合计 "
                f"{info.total // 1024 // 1024} MiB）\n"
                f"FIP 分区：{info.fpart['name'] + ' / ' + info.fpart['dev'] if info.fpart else '未找到'}\n"
                f"BL2 分区：{info.bpart['name'] + ' / ' + info.bpart['dev'] if info.bpart else '未找到'}\n"
                f"布局提示：{info.layout_hint or '未识别'}（{info.layout_why}）\n"
                f"NMBM：{'dmesg 检测到' if info.nmbm_text else 'dmesg 未见'}\n"
                f"mtd 命令：{'有' if info.mtd_ok else '缺失'}\n"
                f"cmdline：{info.cmdline[:160]}\n"
            )
            if not info.fpart:
                raise FlashError("分区表里没有名为 fip 的分区，先别写。把上面的分区表发我看看。")

            self.root.after(0, lambda: self.apply_ssh_parts(info.parts, info.fpart, info.bpart))
            unlock_hint = "，需先解锁 MTD" if info.ro_boot else ""
            layout_for_label = (
                info.profile.layout if info.profile and info.profile.layout != "unknown"
                else (info.layout_hint or "?")
            )
            self.root.after(0, lambda lv=layout_for_label: self.lbl_ssh.config(
                text=f"已识别：{info.model or '未知型号'} / {info.nand_mb or '?'} MiB，"
                     f"fip={info.fpart['name']}，布局={lv}{unlock_hint}",
                foreground="#0a6",
            ))
            progress("检测完成；只读先点解锁，再点 ④", 100)
            self.root.after(0, lambda: messagebox.showinfo(
                "检测结果",
                f"型号：{info.model or '未知'}\nNAND：{info.nand_mb or '?'} MiB\n"
                f"FIP 分区：{info.fpart['name']}（{info.fpart['size'] // 1024} KiB）\n"
                f"BL2 分区：{info.bpart['name'] if info.bpart else '无'}\n"
                f"布局提示：{info.layout_hint or '未识别'}（{info.layout_why}）\n"
                f"NMBM：{'dmesg 检测到' if info.nmbm_text else 'dmesg 未见'}\n"
                + (f"写保护：{','.join(info.ro_boot)} 只读，④ 前先点“解锁 MTD 只读”\n" if info.ro_boot else "")
                + "\n布局只是按 ubi 分区大小推断，不替你改下拉框；确认“固件类型”选的是你要刷的那一套，再点 ④。",
            ))
        finally:
            s.close()

    def apply_ssh_parts(self, parts, fpart, bpart):
        values = [part_label(p) for p in parts]
        self.cb_ssh_fip["values"] = values
        self.cb_ssh_bl2["values"] = values
        if fpart:
            self.var_ssh_fip.set(part_label(fpart))
        if bpart:
            self.var_ssh_bl2.set(part_label(bpart))
        values = [part_label(p) for p in self.ssh_parts]
        self.cb_ssh_restore["values"] = values
        if values and not self.var_ssh_restore.get():
            self.var_ssh_restore.set(values[0])
        self.btn_ssh_backup.config(state="normal")

    def start_ssh_backup(self):
        if not self.sm.can(Action.BACKUP) or not self.ssh_parts:
            messagebox.showwarning("还不能备份", "先点 ③ 检测系统与分区")
            return
        fpart = select_part(self.ssh_parts, self.var_ssh_fip.get(), ["fip"])
        bpart = select_part(self.ssh_parts, self.var_ssh_bl2.get(), ["bl2"])
        envpart = find_part(self.ssh_parts, ["u-boot-env", "uboot-env"])
        if fpart and fpart["name"].strip().lower() != "fip":
            messagebox.showerror("FIP 目标不对", f"你选的是 {fpart['dev']} / {fpart['name']}，不是 fip。已停止。")
            return
        if bpart and bpart["name"].strip().lower() != "bl2":
            messagebox.showerror("BL2 目标不对", f"你选的是 {bpart['dev']} / {bpart['name']}，不是 bl2。已停止。")
            return
        if self.var_full_backup.get():
            if not messagebox.askokcancel(
                "完整备份：ubi 可能不一致",
                "完整备份会读取正在运行的 ubi。\n"
                "如果系统正在写 ubi/overlay，备份可能不是同一时刻的快照。\n"
                "更稳妥的做法：在 initramfs 或 U-Boot 里备份。\n\n继续？",
            ):
                return
        host = self.var_ssh_host.get().strip()
        try:
            port = int(self.var_ssh_port.get().strip() or "22")
        except ValueError:
            port = 22
        self.run_worker(
            self.task_ssh_backup, host, port,
            self.var_ssh_user.get().strip() or "root", self.var_ssh_pass.get(),
            bpart, fpart, envpart, bool(self.var_full_backup.get()), action=Action.BACKUP,
        )

    def task_ssh_backup(self, host, port, user, pwd, bpart, fpart, envpart, full=False):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        os.makedirs(self.backup_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        prefix = f"{stamp}-{self.detected_model or 'unknown'}"
        progress(f"SSH 连接 {host} ……", 3)
        if full:
            self.log("警告：完整备份包含正在运行的 ubi；备份可能不是同一时刻的快照。\n")
        s = SshSession(host, port, user, pwd)
        try:
            _, mtd, _ = s.run("cat /proc/mtd")
            parts, _ = parse_mtd_table(mtd)
            if not parts:
                raise FlashError("任务内重新读 /proc/mtd 失败；分区表为空，已停止备份")
            self.ssh_parts = parts
            fresh_f = find_part(parts, ["fip"])
            fresh_b = find_part(parts, ["bl2"])
            fresh_env = find_part(parts, ["u-boot-env", "uboot-env"])
            self.root.after(0, lambda: self.apply_ssh_parts(parts, fresh_f, fresh_b))
            if not full:
                for old in (bpart, fpart, envpart):
                    if old and not next((p for p in parts if p["dev"] == old["dev"] and p["name"] == old["name"]), None):
                        raise FlashError(f"分区表已变化：{old['name']}（{old['dev']}）不存在，先重新点 ③ 检测")
            _, cmdline, _ = s.run("cat /proc/cmdline")
            info_path = os.path.join(self.backup_dir, prefix + "-info.txt")
            with open(info_path, "w", encoding="utf-8") as f:
                f.write("=== /proc/mtd ===\n" + mtd + "\n=== /proc/cmdline ===\n" + cmdline + "\n")
            self.log(f"已保存分区表：{info_path}\n")

            targets = []
            seen_dev = set()
            if full:
                for part in parts:
                    if part.get("size") and part.get("dev") not in seen_dev:
                        targets.append((part["name"], part))
                        seen_dev.add(part.get("dev"))
            else:
                for label, part in (("bl2", fresh_b if bpart else None), ("fip", fresh_f if fpart else None),
                                    ("uboot-env", fresh_env if envpart else None)):
                    if part and part.get("dev") not in seen_dev:
                        targets.append((label, part))
                        seen_dev.add(part.get("dev"))
            if not targets:
                raise FlashError("没有可备份的分区（bl2/fip 都没选到）")
            need_bytes = sum(p["size"] for _, p in targets) + 16 * 1024 * 1024
            try:
                free_bytes = shutil.disk_usage(self.backup_dir).free
                if free_bytes < need_bytes:
                    raise FlashError(
                        f"本地磁盘空间不足：需要约 {need_bytes // 1024 // 1024} MiB，"
                        f"剩 {free_bytes // 1024 // 1024} MiB"
                    )
            except OSError:
                pass

            total = len(targets)
            entries = []
            for idx, (label, part) in enumerate(targets):
                self.check_cancel()
                if not full and part["size"] > 8 * 1024 * 1024:
                    self.log(f"跳过 {part['name']}：{part['size'] // 1024 // 1024} MiB 太大，只备份引导分区\n")
                    continue
                pct = 8 + int(idx * 88 / max(1, total))
                progress(f"读取 {part['name']}（{part['size'] // 1024} KiB）……", pct)
                timeout = 900 if part["size"] > 64 * 1024 * 1024 else 300
                data = s.get_bytes(
                    f"cat /dev/{part['dev']}", timeout=timeout,
                    cancel_check=self.check_cancel,
                )
                if len(data) != part["size"]:
                    raise FlashError(
                        f"{label} 读回 {len(data)} 字节，分区大小 {part['size']}，长度不对，已停止"
                    )
                safe = re.sub(r"[^0-9A-Za-z._-]+", "_", label)
                name = f"{prefix}-{safe}-{part['dev']}.bin"
                path = os.path.join(self.backup_dir, name)
                with open(path, "wb") as f:
                    f.write(data)
                digest = md5_data(data)
                entries.append({
                    "label": label,
                    "name": part["name"],
                    "dev": part["dev"],
                    "offset": part.get("offset", 0),
                    "size": len(data),
                    "md5": digest,
                    "file": name,
                })
                self.log(f"备份 {label}：{path}\n  md5={digest}\n")
                progress(f"{label} 已备份（{len(data)} 字节）", 8 + int((idx + 1) * 88 / max(1, total)))
            if not entries:
                raise FlashError("没有实际备份到任何分区，未生成索引")
            index_path = os.path.join(self.backup_dir, prefix + "-index.json")
            backup_mod.write_index(index_path, {
                "created": datetime.now().isoformat(timespec="seconds"),
                "model": self.detected_model or "unknown",
                "full": bool(full),
                "info_file": os.path.basename(info_path),
                "partitions": entries,
            })
            self.log(f"已写备份索引：{index_path}\n")
            progress("备份完成", 100)
            scope = "全部分区（含 Factory/ubi）" if full else "bl2 / fip / u-boot-env（存在的才备）"
            self.root.after(0, lambda: messagebox.showinfo(
                "备份完成",
                f"已保存到：\n{self.backup_dir}\n\n"
                f"范围：{scope}\n"
                f"索引：{os.path.basename(index_path)}\n"
                "把整个 backup 目录复制到电脑以外的地方。",
            ))
        finally:
            s.close()

    def start_unlock_mtd(self):
        if not self.sm.can(Action.UNLOCK) or not self.ssh_parts:
            messagebox.showwarning("还不能解锁", "先点 ③ 检测系统与分区")
            return
        parts = [p for p in self.ssh_parts if p["name"].strip().lower() in ("bl2", "fip")]
        if not parts:
            messagebox.showerror("没有 BL2/FIP", "分区表里没有 bl2/fip，不需要解锁")
            return
        ok = messagebox.askokcancel(
            "解锁 MTD 只读",
            "OpenWrt 的 BL2/FIP 分区在 DTS 里通常是 read-only。\n"
            "这一步会在运行中的系统里加载 kmod-mtd-rw：\n"
            "  insmod mtd-rw i_want_a_brick=1\n\n"
            "它只改内存里的内核模块状态，重启就失效；不会写闪存。\n"
            "如果设备没联网、也没预装 kmod-mtd-rw，会安装失败并报错。\n"
            "解锁前请先备份。继续？",
        )
        if not ok:
            return
        host = self.var_ssh_host.get().strip()
        try:
            port = int(self.var_ssh_port.get().strip() or "22")
        except ValueError:
            port = 22
        self.log("\n=== 解锁 MTD 只读（mtd-rw） ===\n")
        self.run_worker(
            self.task_unlock_mtd, host, port,
            self.var_ssh_user.get().strip() or "root", self.var_ssh_pass.get(),
            parts, action=Action.UNLOCK,
        )

    def task_unlock_mtd(self, host, port, user, pwd, parts):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        progress(f"SSH 连接 {host} ……", 3)
        s = SshSession(host, port, user, pwd)
        try:
            progress("检查 root / mtd / mtd-rw ……", 10)
            unlock_mtd_write(s, parts, self.log)
            for p in parts:
                w = mtd_part_writable(s, p)
                state = "可写" if w else ("只读" if w is False else "未知")
                self.log(f"  {p['name']}（{p['dev']}）：{state}\n")
            progress("解锁完成；重启后失效", 100)
            self.root.after(0, lambda: messagebox.showinfo(
                "MTD 解锁完成",
                "BL2/FIP 的 MTD_WRITEABLE 已置位。\n"
                "现在可以点 ④ 写入；重启后需要重新解锁。\n"
                "如果仍然报只读，改走 ①/② 或 TFTP。",
            ))
        finally:
            s.close()

    def start_ssh_flash(self):
        if not self.sm.can(Action.SSH_FLASH) or not self.ssh_parts:
            messagebox.showwarning("还不能写入", "先点 ③ 检测系统与分区")
            return
        if not self.var_model.get().strip():
            messagebox.showwarning("先选 NAND 容量", "当前布局无法自动判容量，请先在下拉框里选 128MB 或 256MB。")
            return
        if not self.var_confirm.get():
            messagebox.showwarning("请先确认", "请勾选“我已备份原机固件，并知晓刷 bootloader 可能导致变砖”")
            return
        if not self.check_layout():
            return
        try:
            _, bl2_flash, fip, write_bl2 = self.pick_images()
        except FlashError as e:
            messagebox.showerror("固件缺失", str(e))
            return

        fpart = select_part(self.ssh_parts, self.var_ssh_fip.get(), ["fip"])
        bpart = select_part(self.ssh_parts, self.var_ssh_bl2.get(), ["bl2"])
        if not fpart:
            messagebox.showerror("没有 fip 分区", "分区表里找不到 fip，已停止")
            return
        if fpart["name"].strip().lower() != "fip":
            messagebox.showerror(
                "FIP 目标不对",
                f"你选的是 {fpart['dev']} / {fpart['name']}，不是 fip 分区。已停止。",
            )
            return
        if write_bl2 and not bpart:
            messagebox.showerror("没有 bl2 分区", "这一档要写 BL2，但分区表里没有 bl2，已停止")
            return
        if write_bl2 and bpart["name"].strip().lower() != "bl2":
            messagebox.showerror(
                "BL2 目标不对",
                f"你选的是 {bpart['dev']} / {bpart['name']}，不是 bl2 分区。已停止。",
            )
            return

        targets = []
        if write_bl2:
            targets.append(("BL2", bl2_flash, bpart))
        targets.append(("FIP", fip, fpart))
        for label, path, part in targets:
            if os.path.getsize(path) > part["size"]:
                messagebox.showerror(
                    "镜像太大",
                    f"{label} {os.path.getsize(path)} 字节 > 分区 {part['name']} {part['size']} 字节",
                )
                return

        lines = "\n".join(
            f"{label} → {part['name']}（{part['dev']}）" for label, path, part in targets
        )
        ok = messagebox.askokcancel(
            "确认从系统内写入",
            "将 SSH 上传后在运行中的 OpenWrt 里直接写 SPI-NAND：\n"
            f"{lines}\n\n"
            "写入时断电或写坏 BL2 会起不来，只能拆机用串口 BROM 救。\n"
            "不要一边刷一边跑其他程序。继续？",
        )
        if not ok:
            return
        if write_bl2:
            ok2 = messagebox.askyesno(
                "再确认一次：要写 BL2",
                "BL2 是开机第一段程序，写它风险最高。\n"
                "确认已经勾选备份、串口线在手边？",
            )
            if not ok2:
                return

        host = self.var_ssh_host.get().strip()
        try:
            port = int(self.var_ssh_port.get().strip() or "22")
        except ValueError:
            port = 22
        self.log(f"\n=== ④ 系统内写入 ===\n{lines}\n")
        self.run_worker(
            self.task_ssh_flash, host, port,
            self.var_ssh_user.get().strip() or "root", self.var_ssh_pass.get(),
            bl2_flash, fip, write_bl2, fpart, bpart, action=Action.SSH_FLASH,
        )

    def task_ssh_flash(self, host, port, user, pwd, bl2_flash, fip, write_bl2, fpart, bpart):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)

        progress(f"SSH 连接 {host} ……", 3)
        s = SshSession(host, port, user, pwd)
        try:
            self._ensure_cmcc_model(s, "④ 系统内写入")
            fresh_parts = self._refresh_parts_for_task(
                s, [p for p in (bpart if write_bl2 else None, fpart) if p]
            )
            if write_bl2:
                bpart = next(p for p in fresh_parts if p["dev"] == bpart["dev"] and p["name"] == bpart["name"])
            fpart = next(p for p in fresh_parts if p["dev"] == fpart["dev"] and p["name"] == fpart["name"])
            for label, path, part in (([("BL2", bl2_flash, bpart)] if write_bl2 else []) + [("FIP", fip, fpart)]):
                if os.path.getsize(path) > part["size"]:
                    raise FlashError(
                        f"{label} 镜像 {os.path.getsize(path)} 字节 > 分区 {part['name']} {part['size']} 字节，已停止"
                    )
            write_parts = ([bpart] if (write_bl2 and bpart) else []) + ([fpart] if fpart else [])
            progress("检查 BL2/FIP 的 MTD 写保护 ……", 5)
            ensure_parts_writable(s, write_parts)
            rc, out, err = s.run("df -k /tmp | tail -1")
            avail = 0
            fields = out.split()
            if len(fields) >= 4:
                try:
                    avail = int(fields[3]) * 1024
                except ValueError:
                    pass
            need = os.path.getsize(fip) + 2 * 1024 * 1024
            if write_bl2:
                need += os.path.getsize(bl2_flash)
            if avail and avail < need:
                raise FlashError(f"/tmp 空间不足：剩 {avail // 1024} KiB，需要 {need // 1024} KiB")

            items = []
            if write_bl2:
                items.append(("BL2", bl2_flash, bpart))
            items.append(("FIP", fip, fpart))

            # ④ 直接写 BL2/FIP 没有 U-Boot 网页的恢复能力：写之前先把
            # 目标分区完整读回本地并校验，任何一块写失败/回读不一致都尝试
            # 把已经动过的分区恢复原样；恢复失败必须明确说“可能半写”。
            snap_dir = tempfile.mkdtemp(prefix="mtkflash-ssh-rollback-")
            snapshots = {}
            written = []
            try:
                progress("读取并校验 BL2/FIP 原分区，准备失败回滚……", 8)
                for label, _, part in items:
                    snapshots[(label, part["dev"])] = self._snapshot_partition(
                        s, label, part, snap_dir
                    )
                try:
                    for idx, (label, path, part) in enumerate(items):
                        self.check_cancel()
                        written.append((label, part))
                        self._ssh_write_partition(s, label, path, part, progress, 10 + idx * 40, pad_full=True)
                except Exception as e:
                    failures = self._rollback_ssh_partitions(s, written, snapshots)
                    if failures:
                        raise FlashError(
                            f"④ 写入失败：{e}\n"
                            "回滚没有完全成功：" + "；".join(failures) + "\n"
                            "设备可能处于半写状态，必须用串口 BROM 救砖，不能重启后当正常设备用。"
                        ) from e
                    raise FlashError(
                        f"④ 写入失败：{e}\n"
                        "已把动过的 BL2/FIP 分区恢复到写入前内容；设备仍是写入前系统。"
                    ) from e
            finally:
                shutil.rmtree(snap_dir, ignore_errors=True)

            rc, out, err = s.run("sync")
            if rc != 0:
                self.log(f"警告：sync 返回 {rc}：{(out + err).strip()[:200]}\n")
            progress("发出重启命令……", 95)
            reboot_sent = False
            try:
                rc, _, _ = s.run("(sleep 1; reboot) >/dev/null 2>&1 &", timeout=5)
                reboot_sent = rc == 0
                if not reboot_sent:
                    self.log(f"重启命令返回 {rc}，未确认已执行；请手动断电/重启设备。\n")
            except FlashError as e:
                self.log(f"重启命令未确认：{e}\n请手动断电/重启设备。\n")
            progress(
                "已重启，观察串口或等网页救援页" if reboot_sent
                else "写入完成，但重启命令未确认；请手动重启设备",
                100,
            )
        finally:
            s.close()

    def _ensure_cmcc_model(self, s, action=""):
        """写 BL2/FIP/恢复前再核对一次型号，不能只靠界面上的旧检测结果。"""
        try:
            _, out, err = s.run(
                "cat /tmp/sysinfo/model 2>/dev/null || cat /proc/device-tree/model 2>/dev/null"
            )
            model = out.strip().replace("\x00", "")
        except FlashError as e:
            raise FlashError(
                f"型号复核读取失败（{action}）：{e}。\n"
                "不能证明当前就是 CMCC-A10，已停止；先重新用 ③ 检测。"
            ) from e
        low = model.lower()
        if not model:
            raise FlashError(
                f"型号复核读不到型号（{action}）；不能证明当前是 CMCC-A10，已停止。"
            )
        if "cmcc" not in low and "mt7981" not in low:
            raise FlashError(
                f"当前设备型号是 {model!r}，不是 CMCC-A10/MT7981；已停止 {action}。"
            )
        self.log(f"型号复核（{action}）：{model or '未读到'}\n")

    def _refresh_parts_for_task(self, s, expected=None):
        """任务内重新读 /proc/mtd，防止探测后布局变化还把旧 mtdN 写错。"""
        _, mtd, _ = s.run("cat /proc/mtd")
        parts, _ = parse_mtd_table(mtd)
        if not parts:
            raise FlashError("任务内重新读 /proc/mtd 失败；分区表为空，已停止")
        for old in expected or []:
            if not old:
                continue
            found = next(
                (p for p in parts if p["dev"] == old.get("dev") and p["name"] == old.get("name")),
                None,
            )
            if not found:
                raise FlashError(
                    f"分区表已变化：{old.get('name')}（{old.get('dev')}）在当前 /proc/mtd 里不存在。\n"
                    "不要用旧的下拉框继续写，先重新点 ③ 检测。"
                )
        self.ssh_parts = parts
        fpart = find_part(parts, ["fip"])
        bpart = find_part(parts, ["bl2"])
        self.root.after(0, lambda: self.apply_ssh_parts(parts, fpart, bpart))
        return parts

    def _ssh_write_partition(self, s, label, path, part, progress, base, expected_md5=None, pad_full=False, allow_cancel=True):
        """上传一个本地镜像到 SSH 目标，写入指定 mtd 分区，回读校验。

        pad_full=True 用于 BL2/FIP：这两个镜像通常比分区小，mtd write 只擦写
        文件覆盖到的块，分区尾部会留下旧数据。补 0xFF 到整分区再写，
        让 mtd 擦除整个分区的块；对 BL2/FIP 的尾部 0xFF 不影响解析。
        """
        if allow_cancel:
            self.check_cancel()
        data = self.read_file(path)
        if expected_md5 and expected_md5.lower() != md5_data(data):
            raise FlashError(
                f"{label} 与备份索引的 MD5 不一致：本地 {md5_data(data)}，索引 {expected_md5}"
            )
        if len(data) > part["size"]:
            raise FlashError(
                f"{label} 镜像 {len(data)} 字节 > 分区 {part['name']} {part['size']} 字节"
            )
        upload_path = path
        temp_path = None
        if pad_full and len(data) < part["size"]:
            data = data + b"\xff" * (part["size"] - len(data))
            fd, temp_path = tempfile.mkstemp(prefix="mtkflash-pad-", suffix=".bin")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            upload_path = temp_path
        md5 = md5_data(data)
        remote = "/tmp/mtkflash-upload.bin"
        progress(f"上传 {label}（{len(data)} 字节）……", base)
        try:
            s.put(upload_path, remote)
            progress(f"校验 {label} 的 MD5 ……", base + 8)
            _, out, _ = s.run(f"md5sum {shlex.quote(remote)}")
            remote_md5 = out.split()[0].lower() if out.split() else ""
            if remote_md5 != md5:
                raise FlashError(f"{label} 上传后 MD5 不一致：本地 {md5}，设备 {remote_md5}")
            progress(f"写入 {part['name']} 分区（{part['dev']}）……", base + 15)
        # 分区名来自设备 /proc/mtd，理论上可能含空格/引号；不能直接拼 shell。
            rc, out, err = s.run(
                f"mtd write {shlex.quote(remote)} {shlex.quote(part['name'])}",
                timeout=900,
            )
            if rc != 0:
                raise FlashError(f"{label} 写入失败：{(out + err).strip()[:300]}")
            progress(f"回读校验 {label} ……", base + 30)
            _, out, _ = s.run(
                f"head -c {len(data)} /dev/{shlex.quote(part['dev'])} | md5sum"
            )
            back = out.split()[0].lower() if out.split() else ""
            if back != md5:
                raise FlashError(
                    f"{label} 回读校验不一致：写入 {md5}，读回 {back}。已停止。"
                )
            s.run(f"rm -f {shlex.quote(remote)}")
            progress(f"{label} 写入并校验完成", base + 36)
        finally:
            if temp_path:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def _snapshot_partition(self, s, label, part, snap_dir):
        """把 mtd 分区原样读回本地；读不满/读失败就不允许开始写。"""
        dev = shlex.quote(part["dev"])
        data = s.get_bytes(
            f"dd if=/dev/{dev} bs=65536 2>/dev/null",
            timeout=300,
            cancel_check=self.check_cancel,
        )
        if len(data) != part["size"]:
            raise FlashError(
                f"回滚快照失败：{label} 分区 {part['name']} 读出 {len(data)} 字节，"
                f"应为 {part['size']} 字节；没有开始写入，已停止。"
            )
        path = os.path.join(snap_dir, f"{label}-{part['dev']}.bin")
        with open(path, "wb") as f:
            f.write(data)
        digest = md5_data(data)
        self.log(f"回滚快照：{label} {part['name']} {len(data)} 字节 MD5 {digest}\n")
        return {"path": path, "md5": digest, "part": part}

    def _rollback_ssh_partitions(self, s, written, snapshots):
        """把已经写过的分区逐个写回快照；返回失败描述列表。"""
        failures = []
        for label, part in reversed(written):
            snap = snapshots.get((label, part["dev"]))
            if not snap:
                failures.append(f"{label}/{part['name']} 没有可用快照")
                continue
            try:
                self._ssh_write_partition(
                    s, f"回滚 {label}", snap["path"], part,
                    lambda text, _pct: self.log("回滚：" + text + "\n"),
                    0, expected_md5=snap["md5"], pad_full=False,
                    allow_cancel=False,
                )
            except Exception as e:  # 回滚阶段不能因为一个分区失败就跳过其它分区
                failures.append(f"{label}/{part['name']}：{e}")
        return failures

    def choose_restore_file(self):
        path = filedialog.askopenfilename(
            title="选择要恢复的分区备份",
            initialdir=self.backup_dir if os.path.isdir(self.backup_dir) else BASE_DIR,
            filetypes=[("备份镜像", "*.bin"), ("所有文件", "*.*")],
        )
        if path:
            self.var_ssh_restore_file.set(path)
            self.lbl_restore_file.config(text=os.path.basename(path))

    def start_ssh_restore(self):
        if not self.sm.can(Action.RESTORE) or not self.ssh_parts:
            messagebox.showwarning("还不能恢复", "先点 ③ 检测系统与分区")
            return
        path = self.var_ssh_restore_file.get().strip()
        if not path or not os.path.isfile(path):
            messagebox.showerror("没有备份文件", "先点“选择备份文件”")
            return
        target = select_part(self.ssh_parts, self.var_ssh_restore.get(), [])
        if not target:
            messagebox.showerror("没有目标分区", "在“恢复分区”下拉框里选一个 mtdN")
            return
        size = os.path.getsize(path)
        if size <= 0:
            messagebox.showerror("文件为空", path)
            return
        if size != target["size"]:
            messagebox.showerror(
                "备份大小必须等于分区",
                f"文件 {size} 字节，分区 {target['name']} 是 {target['size']} 字节。\n"
                "mtd write 只覆盖文件长度，小文件会在分区尾部留下旧数据；\n"
                "请使用按整分区备份的文件，或先在 SSH 里整分区擦除再写入。",
            )
            return
        idx_path, entry = backup_mod.find_entry_for_file(path)
        expected_md5 = None
        if entry:
            try:
                idx_data = backup_mod.load_index(idx_path)
                index_model = str(idx_data.get("model") or "")
                if (index_model and index_model != "unknown" and self.detected_model
                        and index_model != self.detected_model):
                    messagebox.showerror(
                        "备份不是这台机器",
                        f"索引记录 {index_model}，当前检测到 {self.detected_model}。已停止。",
                    )
                    return
            except FlashError as e:
                messagebox.showerror("索引打不开", str(e))
                return
            if entry.get("name") != target["name"] or entry.get("dev") != target["dev"]:
                messagebox.showerror(
                    "备份与目标分区不匹配",
                    f"这个文件在索引里属于 {entry.get('name')}（{entry.get('dev')}），"
                    f"现在选的是 {target['name']}（{target['dev']}）。已停止。",
                )
                return
            if entry.get("size") not in (None, size):
                messagebox.showerror(
                    "备份大小不对",
                    f"索引记录 {entry.get('size')} 字节，文件实际 {size} 字节。已停止。",
                )
                return
            expected_md5 = entry.get("md5")
            self.log(f"使用备份索引：{os.path.basename(idx_path)}，md5={expected_md5}\n")
        warn = ""
        if target["name"].lower() == "ubi":
            warn = ("\n\n警告：这是 ubi 分区，当前系统通常正运行在它上面；"
                    "从运行中的系统写 ubi 可能立即崩溃。更安全的做法是在 initramfs 或 U-Boot 里恢复。")
        ok = messagebox.askokcancel(
            "确认恢复分区",
            f"将把：\n{path}\n\n写入：{target['name']}（{target['dev']}，{target['size'] // 1024} KiB）\n"
            f"{warn}\n\n写错分区会起不来。确认已备份、串口在手边？",
        )
        if not ok:
            return
        if target["name"].lower() in ("bl2", "fip"):
            if not messagebox.askyesno("再确认", f"要写 {target['name']} 引导分区，继续？"):
                return
        host = self.var_ssh_host.get().strip()
        try:
            port = int(self.var_ssh_port.get().strip() or "22")
        except ValueError:
            port = 22
        self.log(f"\n=== 恢复分区 ===\n{path} -> {target['name']} ({target['dev']})\n")
        self.run_worker(
            self.task_ssh_restore, host, port,
            self.var_ssh_user.get().strip() or "root", self.var_ssh_pass.get(),
            path, target, expected_md5, action=Action.RESTORE,
        )

    def task_ssh_restore(self, host, port, user, pwd, path, part, expected_md5=None):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        self.check_cancel()
        progress(f"SSH 连接 {host} ……", 3)
        s = SshSession(host, port, user, pwd)
        try:
            self._ensure_cmcc_model(s, f"恢复 {part.get('name', '')}")
            fresh = self._refresh_parts_for_task(s, [part])
            part = next(p for p in fresh if p["dev"] == part["dev"] and p["name"] == part["name"])
            if os.path.getsize(path) != part["size"]:
                raise FlashError(
                    f"备份文件 {os.path.getsize(path)} 字节 != 分区 {part['name']} {part['size']} 字节，已停止"
                )
            progress("检查目标分区的 MTD 写保护 ……", 5)
            ensure_parts_writable(s, [part])
            rc, out, err = s.run("df -k /tmp | tail -1")
            avail = 0
            fields = out.split()
            if len(fields) >= 4:
                try:
                    avail = int(fields[3]) * 1024
                except ValueError:
                    pass
            need = os.path.getsize(path) + 2 * 1024 * 1024
            if avail and avail < need:
                raise FlashError(f"/tmp 空间不足：剩 {avail // 1024} KiB，需要 {need // 1024} KiB")
            self._ssh_write_partition(s, part["name"], path, part, progress, 10, expected_md5)
            rc, out, err = s.run("sync")
            if rc != 0:
                self.log(f"警告：sync 返回 {rc}：{(out + err).strip()[:200]}\n")
            progress("恢复完成，未自动重启", 100)
            self.root.after(0, lambda: messagebox.showinfo(
                "分区恢复完成",
                f"已写入 {part['name']}（{part['dev']}）并通过回读校验。\n"
                "确认无误后自行重启；如果写的是 ubi，重启前先确认系统还能正常关机。",
            ))
        finally:
            s.close()

    def start_ssh_restore_all(self):
        if not self.sm.can(Action.RESTORE) or not self.ssh_parts:
            messagebox.showwarning("还不能批量恢复", "先点 ③ 检测系统与分区")
            return
        path = filedialog.askopenfilename(
            title="选择备份索引（*-index.json）",
            initialdir=self.backup_dir if os.path.isdir(self.backup_dir) else BASE_DIR,
            filetypes=[("备份索引", "*-index.json"), ("JSON", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            idx = backup_mod.load_index(path)
        except FlashError as e:
            messagebox.showerror("索引打不开", str(e))
            return
        index_model = str(idx.get("model") or "")
        if (index_model and index_model != "unknown" and self.detected_model
                and index_model != self.detected_model):
            messagebox.showerror(
                "备份不是这台机器",
                f"索引记录 {index_model}，当前检测到 {self.detected_model}。\n"
                "128MB/256MB 的 ubi 边界不同，不要跨容量恢复。已停止。",
            )
            return
        include_ubi = bool(self.var_restore_ubi.get())
        targets = []
        seen_dev = set()
        for entry in idx["partitions"]:
            name = entry.get("name") or ""
            if name.lower() == "ubi" and not include_ubi:
                continue
            part = next(
                (p for p in self.ssh_parts
                 if p["dev"] == entry.get("dev") and p["name"] == name),
                None,
            )
            if not part:
                messagebox.showerror(
                    "分区对不上",
                    f"索引里的 {name}（{entry.get('dev')}）在当前分区表里找不到。\n"
                    "可能设备布局变了，不要继续。",
                )
                return
            if entry.get("dev") in seen_dev:
                messagebox.showerror("索引重复", f"索引里 {entry.get('dev')} 出现多次，已停止。")
                return
            seen_dev.add(entry.get("dev"))
            try:
                file_path = backup_mod.resolve_entry_file(path, entry)
            except FlashError as e:
                messagebox.showerror("备份文件缺失", str(e))
                return
            size = os.path.getsize(file_path)
            if entry.get("size") not in (None, size):
                messagebox.showerror(
                    "备份大小不对",
                    f"{entry.get('file')} 索引 {entry.get('size')} 字节，实际 {size} 字节。",
                )
                return
            if size != part["size"]:
                messagebox.showerror(
                    "备份大小必须等于分区",
                    f"{name} 文件 {size} 字节，分区 {part['size']} 字节。\n"
                    "小文件会在分区尾部留下旧数据，已停止。",
                )
                return
            targets.append((name, file_path))
        if not targets:
            messagebox.showwarning("没有可恢复项", "索引里没有当前要恢复的分区（或只选了 ubi 但没勾选）")
            return
        preview = "\n".join(f"{n} ← {os.path.basename(f)}" for n, f in targets[:12])
        if len(targets) > 12:
            preview += f"\n……共 {len(targets)} 项"
        ok = messagebox.askokcancel(
            "确认批量恢复",
            f"将按索引顺序写入：\n{preview}\n\n"
            "每一项都会先校验索引 MD5、再 mtd write、再回读 MD5。\n"
            "不会自动重启。写 BL2/ubi 风险最高，确认串口线和备份都在手边？",
        )
        if not ok:
            return
        if any(n.lower() == "bl2" for n, _ in targets):
            if not messagebox.askyesno("再确认", "批量恢复里包含 BL2，继续？"):
                return
        host = self.var_ssh_host.get().strip()
        try:
            port = int(self.var_ssh_port.get().strip() or "22")
        except ValueError:
            port = 22
        self.run_worker(
            self.task_ssh_restore_all, host, port,
            self.var_ssh_user.get().strip() or "root", self.var_ssh_pass.get(),
            path, include_ubi, action=Action.RESTORE,
        )

    def task_ssh_restore_all(self, host, port, user, pwd, index_path, include_ubi=False):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        idx = backup_mod.load_index(index_path)
        targets = []
        seen = set()
        seen_dev = set()
        for entry in idx["partitions"]:
            if not isinstance(entry, dict):
                raise FlashError("备份索引里有非对象的条目，已停止")
            name = entry.get("name") or ""
            dev = entry.get("dev") or ""
            if name.lower() == "ubi" and not include_ubi:
                self.log(f"跳过 ubi（未勾选“批量恢复包含 ubi”）：{entry.get('file')}\n")
                continue
            part = next(
                (p for p in (self.ssh_parts or [])
                 if p["dev"] == entry.get("dev") and p["name"] == name),
                None,
            )
            if not part:
                raise FlashError(f"索引里的 {name}（{entry.get('dev')}）在当前分区表里找不到")
            if (name, dev) in seen or dev in seen_dev:
                raise FlashError(f"备份索引里 {name}（{dev}）重复，已停止")
            seen.add((name, dev))
            seen_dev.add(dev)
            path = backup_mod.resolve_entry_file(index_path, entry)
            size = os.path.getsize(path)
            if entry.get("size") not in (None, size):
                raise FlashError(f"{entry.get('file')} 大小与索引不一致")
            if size != part["size"]:
                raise FlashError(
                    f"{name} 文件 {size} 字节 != 分区 {part['size']} 字节；小文件会留下尾部旧数据，已停止"
                )
            targets.append((entry, part, path))
        if not targets:
            raise FlashError("索引里没有可恢复的分区")

        self.check_cancel()
        progress(f"SSH 连接 {host} ……", 3)
        s = SshSession(host, port, user, pwd)
        try:
            self._ensure_cmcc_model(s, "批量恢复")
            fresh_parts = self._refresh_parts_for_task(s, [p for _, p, _ in targets])
            new_targets = []
            for entry, old_part, path in targets:
                part = next(
                    (p for p in fresh_parts if p["dev"] == old_part["dev"] and p["name"] == old_part["name"]),
                    None,
                )
                if not part:
                    raise FlashError(f"批量恢复目标 {old_part['name']} 已不在当前分区表，已停止")
                if os.path.getsize(path) != part["size"]:
                    raise FlashError(
                        f"{entry['name']} 文件 {os.path.getsize(path)} 字节 != 分区 {part['size']} 字节，已停止"
                    )
                new_targets.append((entry, part, path))
            targets = new_targets
            progress("检查批量恢复目标的 MTD 写保护 ……", 4)
            ensure_parts_writable(s, [p for _, p, _ in targets])
            rc, out, err = s.run("df -k /tmp | tail -1")
            avail = 0
            fields = out.split()
            if len(fields) >= 4:
                try:
                    avail = int(fields[3]) * 1024
                except ValueError:
                    pass
            need = sum(os.path.getsize(p) for _, _, p in targets) + 4 * 1024 * 1024
            if avail and avail < need:
                raise FlashError(f"/tmp 空间不足：剩 {avail // 1024} KiB，需要 {need // 1024} KiB")

            for i, (entry, part, path) in enumerate(targets):
                self.check_cancel()
                progress(f"批量恢复 {entry['name']}（{i + 1}/{len(targets)}）……", 5 + int(i * 90 / len(targets)))
                self._ssh_write_partition(
                    s, entry["name"], path, part, progress,
                    5 + int(i * 90 / len(targets)), entry.get("md5"),
                )
            rc, out, err = s.run("sync")
            if rc != 0:
                self.log(f"警告：sync 返回 {rc}：{(out + err).strip()[:200]}\n")
            progress("批量恢复完成，未自动重启", 100)
            self.root.after(0, lambda: messagebox.showinfo(
                "批量恢复完成",
                f"已恢复 {len(targets)} 个分区，全部通过 MD5 回读校验。\n"
                "确认无误后自行重启；如果包含 ubi，重启前先确认系统还能正常关机。",
            ))
        finally:
            s.close()

    # ---------- 线程控制 ----------
    def run_worker(self, fn, *args, action):
        if self.worker and self.worker.is_alive():
            messagebox.showwarning("正在执行", "上一个操作还没结束")
            return
        try:
            self.sm.begin(action)
        except FlashError as e:
            messagebox.showwarning("当前状态不能执行", str(e))
            return
        self.cancel_flag.clear()
        self._worker_action = action
        self._pending_auto_flash = False
        self.refresh_actions()
        self.bar["value"] = 0
        self.worker = threading.Thread(target=self._wrap, args=(fn, args), daemon=True)
        self.worker.start()

    def _wrap(self, fn, args):
        ok = False
        err = ""
        try:
            fn(*args)
            ok = True
            self.log("\n=== 操作完成 ===\n")
            self.set_status("完成")
        except FlashError as e:
            err = str(e)
            self.log(f"\n[错误] {err}\n")
            self.set_status(f"失败：{err}")
            self.root.after(0, lambda m=err: messagebox.showerror("失败", m))
        except Exception:
            tb = traceback.format_exc()
            err = tb.splitlines()[-1]
            self.log("\n[异常]\n" + tb + "\n")
            self.set_status("异常，详见日志")
            self.root.after(0, lambda m=err: messagebox.showerror("异常", m))
        finally:
            action = self._worker_action
            self._worker_action = None
            self.worker = None
            if action is not None:
                self.sm.end(action, ok, err)
            auto = ok and action is Action.BOOT and self._pending_auto_flash
            self._pending_auto_flash = False
            self.root.after(0, self.refresh_actions)
            if action is Action.INSTALL:
                self.root.after(0, lambda: ui_install.set_busy(self, False))
            if self.fw_win and self.fw_win.winfo_exists():
                self.root.after(150, self.refresh_fw_window)
            if auto:
                self.root.after(120, lambda: self.start_flash(auto=True))

    def set_status(self, text):
        self.root.after(0, lambda: self.lbl_status.config(text=text))

    def refresh_actions(self):
        """按钮可用性唯一入口：只读 StateMachine，不再散落 booted/ssh_ready 布尔。"""
        st = self.sm.state
        idle_ok = st in (State.IDLE, State.UBOOT_READY, State.SSH_READY)

        def setb(btn, cond):
            btn.config(state="normal" if cond else "disabled")

        setb(self.btn_boot, idle_ok)
        setb(self.btn_webprobe, idle_ok)
        setb(self.btn_ssh_probe, idle_ok)
        setb(self.btn_flash, st is State.UBOOT_READY)
        setb(self.btn_firmware, st in (State.UBOOT_READY, State.SSH_READY))
        if hasattr(self, "btn_install"):
            setb(self.btn_install, st in (State.IDLE, State.UBOOT_READY))
        setb(self.btn_ssh_flash, st is State.SSH_READY)
        setb(self.btn_ssh_unlock, st is State.SSH_READY)
        setb(self.btn_ssh_backup, st is State.SSH_READY)
        setb(self.btn_ssh_restore, st is State.SSH_READY)
        setb(self.btn_ssh_restore_all, st is State.SSH_READY)
        setb(self.btn_env, not self.sm.busy)
        setb(self.btn_repair, not self.sm.busy)
        setb(self.btn_tftp, not self.sm.busy)
        setb(self.btn_console, not self.sm.busy)
        setb(self.btn_web, not self.sm.busy)
        # 写入闪存期间不允许“中止”：停在 BL2 与 FIP 之间会留下半刷设备。
        # 只允许在探测、串口载入、备份/等待重启这些不会造成半写的阶段中止。
        # 整套安装只在 preflight/backup/boot/recovery/verify 等安全步骤开放中止；
        # sysupgrade 发出后不再提供“中止”，避免误以为设备端也停止了。
        abortable = {
            State.BOOTING, State.WEB_PROBING, State.SSH_PROBING,
            State.BACKUPING, State.FW_INSPECTING,
        }
        if st is State.INSTALLING:
            setb(self.btn_abort, bool(self._install_abort_safe))
        else:
            setb(self.btn_abort, st in abortable)
        labels = {
            State.IDLE: "空闲",
            State.BOOTING: "串口载入中",
            State.WEB_PROBING: "探测网页救援页",
            State.UBOOT_READY: "U-Boot 网页可用",
            State.WEB_FLASHING: "写入 BL2/FIP",
            State.FW_FLASHING: "写入系统固件",
            State.SSH_PROBING: "检测 OpenWrt",
            State.SSH_READY: "系统内可写",
            State.SSH_FLASHING: "系统内写入",
            State.UNLOCKING: "解锁 MTD 只读",
            State.RESTORING: "恢复分区",
            State.BACKUPING: "备份分区",
            State.ENV_CHECKING: "本机自检",
            State.FW_INSPECTING: "固件：检测环境",
            State.FW_SYSUPGRADING: "固件：sysupgrade",
            State.INSTALLING: "整套安装 / 布局转换",
        }
        self.lbl_stage.config(text="阶段：" + labels.get(st, st.value))

    def abort(self):
        if not self.sm.busy:
            return
        if self.sm.state is State.FW_SYSUPGRADING:
            self.log("\n[用户] sysupgrade 已交给设备，不能从工具侧中止；请等设备重启。\n")
            return
        if self.sm.state is State.INSTALLING and not self._install_abort_safe:
            self.log("\n[用户] 当前安装步骤不可中止（正在写 flash/重启）；等该步骤结束。\n")
            return
        self.cancel_flag.set()
        self.set_status("正在中止……")
        self.log("\n[用户] 请求中止\n")

    # ---------- ① 串口载入 ----------
    def start_boot(self):
        if not self.sm.can(Action.BOOT):
            messagebox.showwarning("当前状态不能执行", "等当前操作结束再载入")
            return
        if self.var_auto.get() and not self.var_confirm.get():
            messagebox.showwarning(
                "自动执行需要确认",
                "你勾选了“① 成功后自动执行 ②”。\n"
                "请先勾选主界面的“我已备份原机固件，并知晓刷 bootloader 可能导致变砖”。",
            )
            return
        # 勾选“网页救援页已在运行”时，① 不再碰串口，直接确认网页并可选自动进 ②。
        if self.var_webdirect.get():
            auto = bool(self.var_auto.get())
            if not messagebox.askokcancel(
                "确认跳过串口",
                "将直接确认 U-Boot 网页救援页在线，不打开串口。\n"
                + ("你勾选了“① 成功后自动执行 ②”，确认网页后会直接进入写 BL2/FIP。\n" if auto else "")
                + "继续？",
            ):
                return
            self.run_worker(self.task_boot_web, auto, action=Action.BOOT)
            return
        if not self.var_port.get():
            messagebox.showerror("缺少串口", "没有可用的串口，请插入 USB-TTL 并点“刷新”")
            return
        try:
            bl2_ram, bl2_flash, fip, write_bl2 = self.pick_images()
            selected_ddr = "DDR4" if "DDR4" in self.var_ddr.get() else "DDR3-BGA"
            alt_ddr = "ddr3-bga" if selected_ddr == "DDR4" else "ddr4"
            alt_label = "DDR3-BGA" if selected_ddr == "DDR4" else "DDR4"
            alt_info = pick_image_files(self.manifest, self.variant_key(), self.model_key(), alt_ddr)
            alt_bl2_ram = alt_info["bl2_ram"]
            self.current_md5[alt_bl2_ram] = alt_info["md5"].get(alt_bl2_ram)
        except FlashError as e:
            messagebox.showerror("固件缺失", str(e))
            return

        ok = messagebox.askokcancel(
            "准备串口引导",
            "接下来会：\n"
            "1) 打开串口并等待 BootROM 握手\n"
            "2) 请在这一步给路由器重新上电\n\n"
            f"先试 {selected_ddr}；如果 BL2 不启动，会提示你重新上电，自动换 {alt_label} 再试。\n"
            + ("你勾选了“① 成功后自动执行 ②”，U-Boot 一就绪会直接写 BL2/FIP。\n" if self.var_auto.get() else "")
            + "串口载入本身只把 U-Boot 载入内存，不会写闪存。继续？",
        )
        if not ok:
            return

        port = self.var_port.get()
        auto = bool(self.var_auto.get())
        self.log(
            f"\n=== ① 串口载入 ===\nBL2(RAM): {bl2_ram}\nFIP: {fip}\n"
            f"DDR: {selected_ddr}（失败自动试 {alt_label}）\n"
        )
        self.run_worker(self.task_boot, bl2_ram, bl2_flash, fip, write_bl2, port, auto,
                        selected_ddr, alt_bl2_ram, alt_label, action=Action.BOOT)

    def task_boot_web(self, auto=False):
        """不碰串口：确认 U-Boot 网页在线，把状态推进到 UBOOT_READY；auto 时接 ②。"""
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        progress("按勾选跳过串口，确认 U-Boot 网页救援页……", 10)
        info = inspect_web()
        self.fw_device = info.profile
        self.detected_layout = info.layout
        self._apply_web_capacity(info.layout, info.ubi_size, "网页直连")
        self.root.after(0, lambda: self.var_webdirect.set(True))
        self.log(
            f"\n=== ① 网页直连（跳过串口）===\n"
            f"U-Boot：{info.version}\n型号：{info.model or '未读到'}\n"
            f"布局：{info.layout}\nubi：{info.ubi_size // 1024 // 1024} MiB\n"
        )
        self._pending_auto_flash = bool(
            auto and info.layout in ("default", "ubootmod")
            and bool(self.detected_model)
            and bool(self.var_model.get().strip())
        )
        if auto and not self._pending_auto_flash:
            self.log(
                "自动执行 ② 已取消：当前是 stock 或容量证据不足；"
                "stock 必须按 NAND 丝印手选 128/256，再手动点 ②。\n"
            )
        progress("U-Boot 网页在线" + ("，准备自动进入 ②" if self._pending_auto_flash else ""), 100)

    def task_boot(self, bl2_ram, bl2_flash, fip, write_bl2=True, port=None, auto=False,
                  ddr_label="DDR3-BGA", alt_bl2_ram=None, alt_label="DDR4"):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)
        if serial is None:
            raise FlashError("未安装 pyserial，请先执行：pip install pyserial")

        # 串口载入前先清掉上一次的布局/容量结论；新设备/重新上电后不能拿旧布局
        # 或旧容量去通过 start_flash() 的自动执行。
        self.detected_layout = None
        self.detected_model = None
        self.root.after(0, lambda: self.var_model.set(""))
        self.fw_device = None
        port = port or ""
        try:
            ser = serial.Serial(port, 115200, timeout=0.5, write_timeout=5)
        except Exception as e:
            raise FlashError(f"打开串口 {port} 失败：{e}")

        attempts = [(ddr_label, bl2_ram)]
        if alt_bl2_ram and os.path.abspath(alt_bl2_ram) != os.path.abspath(bl2_ram):
            attempts.append((alt_label, alt_bl2_ram))

        try:
            fipdata = self.read_file(fip)
            last_err = None
            for idx, (label, ram_path) in enumerate(attempts):
                if idx:
                    if not self._ask_power_cycle(
                        "换 DDR 再试",
                        f"{last_err}\n\n请把路由器断电，再重新上电；点“确定”后工具会等 BootROM 握手，"
                        f"并改用 {label} 的 RAM BL2。\n\n如果不想再试，点“取消”。",
                    ):
                        raise FlashError("用户取消 DDR 重试")
                    try:
                        ser.baudrate = 115200
                        ser.timeout = 0.5
                        ser.reset_input_buffer()
                    except Exception:
                        pass
                try:
                    self._boot_attempt(ser, ram_path, fipdata, progress, label)
                    if idx:
                        self.log(f"DDR 重试成功：{label}\n")
                    break
                except _DdrMismatch as e:
                    last_err = str(e)
                    self.log(f"\n{label} 尝试失败：{last_err}\n")
                    if idx == len(attempts) - 1:
                        raise FlashError(last_err)
                    self.log(f"准备改用 {attempts[idx + 1][0]} 重试；需要你重新给路由器上电。\n")

            self.auto_detect_nand()
            # U-Boot 已经起来，网页救援页现在确实在线；勾选框同步为真，
            # 下一次点 ① 不会再误走串口/要求重新上电。
            self.root.after(0, lambda: self.var_webdirect.set(True))
            # 不管是否自动写，都尽量从 U-Boot /sysinfo 取当前布局。
            # 物理 NAND 容量不等于 FIP 变体；布局必须由 ubi/current_parts 确认，
            # 否则 256M 机器跑 128M/default 布局时会被物理容量带错。
            web_info = None
            try:
                info = inspect_web()
                web_info = info
                self.fw_device = info.profile
                self.detected_layout = info.layout
                self._apply_web_capacity(info.layout, info.ubi_size, "串口启动后网页",
                                         preserve_existing=bool(self.detected_model))
                self.log(f"U-Boot 网页已就绪：{info.version}，布局={info.layout}\n")
            except FlashError as e:
                self.log(f"U-Boot 网页暂未就绪，布局留待 ② 探测：{e}\n")
            # 自动执行只在“网页布局已确认、容量有证据、且不是 stock”时放行。
            # stock 的 128/256 无法仅凭网页区分，必须由用户在 ② 手选确认；
            # 串口日志/task_boot_web 失败时也不能拿默认容量自动写。
            self._pending_auto_flash = bool(
                auto and web_info is not None
                and web_info.layout in ("default", "ubootmod")
                and bool(self.detected_model)
                and bool(self.var_model.get().strip())
            )
            if auto and not self._pending_auto_flash:
                self.log(
                    "自动执行 ② 已取消：网页布局/容量尚未同时确认，"
                    "请核对 NAND 丝印后在主界面手动点 ②。\n"
                )
            if self._pending_auto_flash:
                progress("按设置自动进入 ② 写入闪存……", 100)
        finally:
            try:
                ser.close()
            except Exception:
                pass

    def _boot_attempt(self, ser, bl2_ram, fipdata, progress, ddr_label):
        """一次完整的 BROM→RAM BL2→FIP→U-Boot；只有 BL2 起不来时才抛 _DdrMismatch。"""
        progress(f"尝试 {ddr_label}：等待 BootROM 握手……", None)
        link = SerialLink(ser, progress, cancel_check=self.check_cancel)
        link.brom_handshake()
        self.check_cancel()
        link.brom_get_chip_info()

        bl2 = self.read_file(bl2_ram)
        try:
            link.brom_set_baud(460800)
            progress("BootROM 波特率已切到 460800", 10)
        except FlashError as e:
            progress(f"升速失败（{e}），继续用 115200 发送，速度会慢一些", 10)
        link.brom_send_da(bl2)
        self.check_cancel()
        link.brom_set_baud(115200)
        link.brom_jump64()

        if not link.wait_for_text("Starting UART download handshake", 30):
            self.last_text = link.last_text
            raise _DdrMismatch(
                f"{ddr_label} 的 RAM BL2 没有启动。常见原因：\n"
                "- DDR 类型不匹配\n"
                "- 串口接触不良 / TX-RX 接反\n"
                "- BL2 与 SoC 不匹配"
            )
        link.bl2_handshake()
        ver = link.bl2_version()
        progress(f"BL2 UART DL 版本：{ver}", 40)

        link.bl2_set_baud(921600)
        link.bl2_handshake()
        progress("BL2 波特率已切到 921600", 42)

        link.bl2_send_fip(fipdata)
        self.check_cancel()
        link.bl2_go()
        # U-Boot 控制台默认 115200，立刻切回来，尽量完整捕获启动日志（含 NAND 容量）
        ser.baudrate = 115200
        progress("FIP 已发送，等待 U-Boot 启动……", 92)

        if not link.wait_for_text("Web failsafe UI started", 40):
            # 有些配置不打印这句，退而求其次
            if not link.wait_for_text("U-Boot", 3):
                self.last_text = link.last_text
                raise FlashError("没等到 U-Boot 启动日志，请查看串口输出")
        self.last_text = link.last_text
        progress("U-Boot 已启动（Web failsafe 就绪）", 100)

    def _ask_power_cycle(self, title, message):
        """后台线程里向 Tk 主线程要一个确认，等待用户回答。"""
        result = {}
        done = threading.Event()

        def ask():
            try:
                result["ok"] = messagebox.askokcancel(title, message)
            finally:
                done.set()

        self.root.after(0, ask)
        done.wait()
        return bool(result.get("ok"))

    def check_cancel(self):
        if self.cancel_flag.is_set():
            raise FlashError("用户中止")

    def auto_detect_nand(self):
        """从 U-Boot 启动日志里读 SPI-NAND 容量（驱动 probe 时会打印 xx MiB）。"""
        text = self.last_text or ""
        size = None
        m = re.search(r"spi-?nand\d*[^\n]{0,80}?(\d+)\s*MiB", text, re.IGNORECASE)
        if not m:
            m = re.search(r"(?:nand|flash)[^\n]{0,40}?(\d+)\s*MiB", text, re.IGNORECASE)
        if m:
            size = int(m.group(1))

        if size in (128, 256):
            # 这只是“物理 NAND 容量”，不等于该用哪套 FIP：256M 机器也可能
            # 跑 128M/default 布局。不要在这里锁定 detected_model；等
            # /sysinfo 或 SSH 读到 ubi 布局后再由 _apply_web_capacity 定。
            self.detected_model = None
            self.log(
                f"串口日志读到物理 NAND 容量 {size} MiB；"
                "这只是提示，FIP 变体仍等网页/SSH 的布局确认。\n"
            )
            self.root.after(0, lambda s=size: self.var_model.set(f"CMCC-A10 {s}MB"))
            self.root.after(0, lambda s=size: self.lbl_nand.config(
                text=f"NAND 物理容量：{s} MiB（布局未确认，请核对 FIP 变体）",
                foreground="#b36b00",
            ))
            return

        # 串口日志没抓到，再用网页终端执行 mtd list 兜底
        size = detect_nand_from_mtd_list(log=self.log)
        if size in (128, 256):
            self.detected_model = None
            self.log(
                f"mtd list 读到物理 NAND 容量 {size} MiB；"
                "这只是提示，FIP 变体仍等布局确认。\n"
            )
            self.root.after(0, lambda s=size: self.var_model.set(f"CMCC-A10 {s}MB"))
            self.root.after(0, lambda s=size: self.lbl_nand.config(
                text=f"NAND 物理容量：{s} MiB（布局未确认，请核对 FIP 变体）",
                foreground="#b36b00",
            ))
            return

        self.detected_model = None
        self.log("未能自动识别 NAND 容量，沿用当前手选值\n")
        self.root.after(0, lambda: self.lbl_nand.config(
            text="NAND 容量：未识别，请按 /proc/mtd 手选 128MB / 256MB", foreground="#c00"))

    def apply_detected_nand(self, size):
        self.var_model.set(f"CMCC-A10 {size}MB")
        self.cb_model.config(state="disabled")
        self.lbl_nand.config(text=f"NAND 容量：{size} MiB（自动识别，已锁定）", foreground="#0a6")

    def _apply_ssh_capacity(self, info):
        """SSH 容量/变体判定：default/ubootmod 以 ubi 为准，stock 才看 NAND 总容量。

        物理 NAND 是 256M，并不等于应该用 256M 那一套 FIP：
        完全可能是一台 256M 机器跑 128M/default 布局。MBR/布局看 ubi，
        只有 stock 的 ubi 128/256 都是 64MiB，才必须用 NAND 总容量区分。
        """
        layout = info.profile.layout if info.profile else "unknown"
        if layout in ("default", "ubootmod") and info.profile:
            self._apply_web_capacity(layout, info.profile.ubi_size, "SSH 探测")
            return
        if layout == "stock":
            # stock 的 128/256 ubi 都是 64 MiB；只有 dmesg 明确读到物理
            # NAND 才能自动锁定。MTD 分区表合计只是当前布局可用空间，
            # 不能拿它把“256M 物理 NAND + 128M 分区表”误锁成 128M。
            if info.nand_mb in (128, 256) and info.nand_mb_source == "dmesg":
                self.detected_model = "cmcc_a10_256m" if info.nand_mb == 256 else "cmcc_a10"
                self.root.after(0, lambda v=info.nand_mb: self.apply_detected_nand(v))
                return
            self.detected_model = None
            self.root.after(0, lambda: self.cb_model.config(state="readonly"))
            self.root.after(0, lambda: self.var_model.set(""))
            source = info.nand_mb_source or "unknown"
            self.root.after(0, lambda s=source: self.lbl_nand.config(
                text=f"NAND 容量：stock 只有 {s} 证据，不能自动锁定；请按丝印/备份手选",
                foreground="#c00",
            ))
            return
        # 布局未知：不能把物理 NAND 容量当成“该用哪套 FIP”的依据。
        self.detected_model = None
        self.root.after(0, lambda: self.cb_model.config(state="readonly"))
        self.root.after(0, lambda: self.var_model.set(""))
        self.root.after(0, lambda: self.lbl_nand.config(
            text="NAND 容量：布局未知，不能只按物理容量选 FIP，请先确认布局/手选",
            foreground="#c00",
        ))

    def _apply_web_capacity(self, layout, ubi_size, source="网页", preserve_existing=False):
        """只在 ubi 大小能唯一对应 default/ubootmod 时自动判容量。

        stock 布局的 ubi 可能只有 64 MiB，128M 和 256M 机器看起来一样；
        这时绝不能猜 128，必须让用户按 NAND 丝印/备份确认。
        """
        mib = ubi_size / 1024 / 1024
        if layout not in ("default", "ubootmod", "stock"):
            self.log(
                f"{source}：布局未知（ubi 约 {mib:.0f} MiB），不能只按 ubi 猜 128/256 变体；"
                "请按丝印/备份手选并核对。\n"
            )
            if not preserve_existing:
                self.detected_model = None
                self.root.after(0, lambda: self.cb_model.config(state="readonly"))
                self.root.after(0, lambda: self.var_model.set(""))
                self.root.after(0, lambda: self.lbl_nand.config(
                    text="NAND 容量：布局未知，不能只按 ubi 猜变体，请先确认布局/手选",
                    foreground="#c00",
                ))
            return
        if layout == "stock":
            self.log(
                f"{source}：布局是 stock，ubi 约 {mib:.0f} MiB；"
                "stock 的 128M/256M 分区可能相同，不能据此判容量，请手选并核对。\n"
            )
            if not preserve_existing:
                self.detected_model = None
                self.root.after(0, lambda: self.cb_model.config(state="readonly"))
                self.root.after(0, lambda: self.var_model.set(""))
                self.root.after(0, lambda: self.lbl_nand.config(
                    text="NAND 容量：stock 布局无法自动判，请按 NAND 丝印/备份手选",
                    foreground="#c00",
                ))
            return
        if ubi_size >= 180 * 1024 * 1024:
            self.detected_model = "cmcc_a10_256m"
            self.root.after(0, lambda: self.apply_detected_nand(256))
        elif ubi_size >= 100 * 1024 * 1024:
            self.detected_model = "cmcc_a10"
            self.root.after(0, lambda: self.apply_detected_nand(128))
        else:
            if not preserve_existing:
                self.detected_model = None
                self.root.after(0, lambda: self.var_model.set(""))
                self.root.after(0, lambda: self.lbl_nand.config(
                    text="NAND 容量：读到的 ubi 大小不在已知范围，请手选并核对",
                    foreground="#c00",
                ))
            self.log(
                f"{source}：ubi 约 {mib:.0f} MiB，布局 {layout}，"
                "不在已知 default/ubootmod 容量范围，容量保持手选。\n"
            )

    def check_layout(self):
        """③ 已知布局时，写 FIP 前拦住会“新 FIP + 旧 BL2”的组合。"""
        variant = self.variant_key()
        detected = self.detected_layout
        decision = layout_gate(variant, detected)
        if decision == "allow":
            return True
        if decision == "block":
            messagebox.showerror(
                "不能只写 ubootmod FIP",
                f"③ 检测到当前布局是 {detected}，但你选的是 ubootmod。\n\n"
                "ubootmod 变体只写 FIP、不写 BL2；当前 BL2 很可能仍是 "
                "default/stock 的 BL2，刷完就是“新 FIP + 旧 BL2”，大概率起不来。\n\n"
                "请走整套安装的 C（已是 ubootmod）或 D（串口/网页首刷），"
                "不要用主界面 ②/④ 跨布局只写 FIP。",
            )
            return False
        return messagebox.askokcancel(
            "无法确认 BL2 布局",
            "③ 没有确认当前 BL2 是不是官方 ubootmod preloader，但你选的是 ubootmod。\n\n"
            "ubootmod 变体只写 FIP、不写 BL2；如果 BL2 还是 default/stock，刷完起不来。\n"
            "确认当前 BL2 已经是官方 ubootmod preloader，仍要继续？",
        )

    # ---------- ② 网页写入 ----------
    def start_flash(self, auto=False):
        if not self.sm.can(Action.WEB_FLASH):
            messagebox.showwarning("当前状态不能执行", "需要 U-Boot 网页救援页在线")
            return
        if not self.var_model.get().strip():
            messagebox.showwarning("先选 NAND 容量", "当前布局无法自动判容量，请先在下拉框里选 128MB 或 256MB。")
            return
        if auto:
            # 自动 ② 只允许在“网页布局已确认且不是 stock”时进入。
            # stock 的 128/256 无法仅凭网页/默认值区分，必须人工确认。
            if self.detected_layout not in ("default", "ubootmod") or not self.detected_model:
                self.log(
                    "自动执行 ② 已取消：当前布局/容量证据不是已确认的 default/ubootmod。\n"
                    "请按 NAND 丝印核对容量后，手动点 ②。\n"
                )
                return
            if not self.var_confirm.get():
                messagebox.showwarning("请先确认", "自动执行 ② 需要先勾选备份/风险确认。")
                return
        if not self.var_confirm.get():
            messagebox.showwarning("请先确认", "请勾选“我已备份原机固件，并知晓刷 bootloader 可能导致变砖”")
            return
        if not self.check_layout():
            return
        try:
            _, bl2_flash, fip, write_bl2 = self.pick_images()
        except FlashError as e:
            messagebox.showerror("固件缺失", str(e))
            return

        if self.variant_key() == "ubootmod":
            tip = ("注意：ubootmod(FIT) 版只写 FIP，保留设备上 OpenWrt/ImmortalWrt 自带的 BL2；"
                   "仅适用于 ubootmod 布局，否则刷完起不来。")
            bl2_line = "BL2: 保留原机（不写入）\n"
        else:
            tip = "注意：这是 default 布局，原 OpenWrt（如果是 ubootmod）会无法启动，需要在救援页重刷 default 布局固件。"
            bl2_line = f"BL2: {os.path.basename(bl2_flash)}\n"

        ok = True if auto else messagebox.askokcancel(
            "确认写入闪存",
            "即将通过 U-Boot 的 Web 接口写入：\n"
            f"{bl2_line}"
            f"FIP: {os.path.basename(fip)}\n\n"
            f"{tip}\n\n写入过程中绝对不能断电。继续？",
        )
        if not ok:
            return

        self.log(f"\n=== ② 写入闪存 ===\nBL2: {bl2_flash or '保留原机'}\nFIP: {fip}\n")
        self.run_worker(self.task_flash, bl2_flash, fip, write_bl2, action=Action.WEB_FLASH)

    @_failsafe_guard
    def task_flash(self, bl2_flash, fip, write_bl2=True, reboot=True):
        progress = Progress(self.root, self.log, self.bar, self.lbl_status)

        progress("等待 U-Boot 网页服务……", 5)
        version = wait_http_ready(timeout=90, cancel_check=self.check_cancel)
        progress(f"U-Boot 版本：{version}", 10)

        # 写之前再读一次 /sysinfo：型号必须对；如果 U-Boot 现在的布局和
        # 之前探测/确认时不一样，说明中间换过设备/固件，停止，避免按旧布局写。
        try:
            model, layout, _ubi_size = self._read_web_layout()
            progress(f"设备型号：{model or '未读到'}，U-Boot 布局：{layout}", 12)
            if model and "cmcc" not in model.lower() and "mt7981" not in model.lower():
                raise FlashError(f"设备型号不匹配（读到 {model}），已停止")
            if (self.detected_layout and layout != "unknown"
                    and layout != self.detected_layout):
                raise FlashError(
                    f"U-Boot 布局已变化：确认时是 {self.detected_layout}，现在是 {layout}。\n"
                    "不要按旧选择写入；重新点 ①/检测网页，确认布局后再来。"
                )
            if self.sm.state is not State.INSTALLING:
                selected_cap = 256 if "256" in self.var_model.get() else (
                    128 if "128" in self.var_model.get() else 0)
                if not selected_cap:
                    raise FlashError("主界面没有选择 128M/256M 容量，不能写 FIP。")
                if layout in ("default", "ubootmod") and _ubi_size:
                    actual_cap = 256 if _ubi_size >= 180 * 1024 * 1024 else (
                        128 if _ubi_size >= 100 * 1024 * 1024 else 0)
                    if actual_cap and selected_cap != actual_cap:
                        raise FlashError(
                            f"当前布局 {layout} 的 ubi 约 {_ubi_size // 1024 // 1024} MiB，"
                            f"对应 {actual_cap}M，但主界面选的是 {selected_cap}M。\n"
                            "FIP 变体和容量不一致，已停止；先按当前 ubi 重选 NAND。"
                        )
                elif layout == "stock":
                    # stock 的 ubi 128/256 都是 64 MiB，不能用 ubi 反推；
                    # 只有串口/dmesg 明确读到的物理容量才能作为第二证据。
                    evidence = None
                    if self.detected_model:
                        t = str(self.detected_model).lower()
                        if "256" in t:
                            evidence = 256
                        elif "128" in t:
                            evidence = 128
                    if evidence and evidence != selected_cap:
                        raise FlashError(
                            f"串口/SSH 读到的物理 NAND 是 {evidence}M，"
                            f"但主界面选的是 {selected_cap}M。\n"
                            "stock 刷错容量 FIP 会起不来；先按丝印/证据重选。"
                        )
                    self.log(
                        f"stock 布局：按手选 {selected_cap}M 继续；"
                        "如果丝印/备份显示另一容量，请先停止并重选。\n"
                    )
                elif not _ubi_size:
                    self.log(
                        f"当前布局 {layout} 的 ubi 大小未读到；"
                        f"按手选 {selected_cap}M 继续，但必须已按丝印核对。\n"
                    )
        except FlashError:
            raise
        except Exception as e:
            # 写前布局核对不能 fail-open：任何未预期解析异常都必须阻断，
            # 否则会在“布局未确认”的情况下继续写 BL2/FIP。
            raise FlashError(
                f"读取 /sysinfo 异常：{e}\n"
                "无法在写前确认布局/容量，已停止；先检查网页救援页或串口。"
            ) from e

        items = []
        if write_bl2:
            bl2data = self.read_file(bl2_flash)
            items.append(("BL2", "bl2", bl2_flash, bl2data, 15))
        else:
            progress("按 ubootmod 方案保留原机 BL2，只写 FIP", 14)
        fipdata = self.read_file(fip)
        items.append(("FIP", "fip", fip, fipdata, 55 if write_bl2 else 20))

        # 装饰器已临时关闭 U-Boot 升级后自动重启，并在函数结束/失败后恢复原值。
        progress("已临时关闭升级后自动重启", 14)

        # 写前预检：作者 U-Boot 若没有开启 Flash Editor，就没有 /flash/read。
        # 不能先把 BL2/FIP 写进去，再在最后一步才发现无法回读确认。
        try:
            _, probe_status = read_flash_md5(
                "fip", 1, cancel_check=self.check_cancel,
            )
        except FlashError as e:
            raise FlashError(
                f"写前预检 /flash/read 失败：{e}\n"
                "无法确认 U-Boot 是否支持回读；没有开始写 BL2/FIP。"
            ) from e
        if probe_status == "no-endpoint":
            raise FlashError(
                "当前 U-Boot 没有 /flash/read（Flash Editor 未开启），"
                "无法在写入后回读校验。\n"
                "已拒绝写入 BL2/FIP；请先在 U-Boot 网页开启 Flash Editor 或改用 TFTP/串口方案。"
            )
        self.log("写前预检：/flash/read 可用，写入后可回读校验。\n")

        written = []
        for label, field, path, data, base in items:
            self.check_cancel()
            progress(f"上传 {label}（{len(data)} 字节）……", base)
            try:
                code, body = http_post_multipart(
                    "http://192.168.1.1/upload", field, os.path.basename(path), data,
                    timeout=300,
                )
            except FlashError:
                # 上传阶段连接断开只说明数据未确认收到；U-Boot 还没开始写 flash，
                # 可安全等待并重传。
                progress("上传连接中断，等待设备重新连上……", base)
                wait_http_ready(timeout=90, cancel_check=self.check_cancel)
                code, body = http_post_multipart(
                    "http://192.168.1.1/upload", field, os.path.basename(path), data,
                    timeout=300,
                )
            text = body.decode("utf-8", "replace").strip()
            if code != 200 or not re.match(r"^\d+\s+[0-9a-f]{32}", text):
                raise FlashError(f"{label} 上传失败：HTTP {code} {text[:200]}")
            parts = text.split()
            size_str, md5_remote = parts[0], parts[1]
            if int(size_str) != len(data):
                raise FlashError(f"{label} 大小不一致：本地 {len(data)}，设备 {size_str}")
            md5_local = md5_data(data)
            if md5_remote.lower() != md5_local:
                raise FlashError(f"{label} MD5 不一致：本地 {md5_local}，设备 {md5_remote}")
            progress(f"{label} 上传完成，MD5 校验通过", base + 5)

            progress(f"写入 {label} 到闪存……", base + 8)
            self.check_cancel()
            try:
                code, body = post_result(timeout=300)
            except FlashError as e:
                progress("写入连接中断，检查设备状态……", base + 8)
                try:
                    wait_http_ready(timeout=90, cancel_check=self.check_cancel)
                except FlashError as e2:
                    raise FlashError(
                        f"{label} 写入结果未确认：连接断开后设备没有重新提供网页。\n"
                        "可能正在重启，也可能写失败/卡住；先看串口，不要立刻重复刷。\n"
                        f"原错误：{e}; {e2}"
                    )
                err_code, err_msg = self._read_last_error()
                if err_code or err_msg:
                    raise FlashError(
                        f"{label} 写入失败：{err_msg or ('错误码 ' + str(err_code))}"
                    )
                raise FlashError(
                    f"{label} 写入结果未确认：没有收到 /result 的 success 响应。\n"
                    "设备仍在 U-Boot 网页；先看串口日志或 /last-error，确认后再操作。\n"
                    "如果写的是 BL2，不要贸然继续写 FIP。"
                )

            text = body.decode("utf-8", "replace").strip()
            if code != 200:
                raise FlashError(f"{label} 写入失败：HTTP {code} {text[:300]}")
            if not text.startswith("success"):
                raise FlashError(f"{label} 写入失败：{text[:300]}")
            written.append((label, field, data, md5_local))
            progress(f"{label} 写入返回 success，准备回读校验", base + 15)

        # /result 的 success 只说明 U-Boot 自己写完了；再从 flash 读回同样长度，
        # 算 MD5 和本地镜像核对。必须分块，不能把 929KB 的 FIP 一次性 hex 拉回。
        unavailable = []
        for label, field, data, expect_md5 in written:
            progress(f"从闪存回读 {label}（{len(data)} 字节）……", 88)
            try:
                got_md5, status = read_flash_md5(
                    field, len(data), cancel_check=self.check_cancel,
                )
            except FlashError as e:
                raise FlashError(
                    f"{label} 已写入，但回读失败：{e}\n"
                    "已停在 U-Boot 网页，不要重启、不要重复刷；先看串口/网页确认。"
                )
            if status == "no-endpoint":
                unavailable.append(label)
                self.log(
                    f"{label} 回读端点 /flash/read 不可用（U-Boot 未开启 Flash Editor）。\n"
                )
                continue
            if got_md5.lower() != expect_md5.lower():
                raise FlashError(
                    f"{label} 回读 MD5 不一致：闪存 {got_md5}，本地 {expect_md5}\n"
                    "已停在 U-Boot 网页，不要重启、不要重复刷；先看串口/网页确认。"
                )
            progress(f"{label} 回读 MD5 校验通过", 92)
        if unavailable:
            raise FlashError(
                "BL2/FIP 已写入，但 U-Boot 没有 /flash/read，无法回读确认："
                + "、".join(unavailable) + "\n"
                "不能显示“写入完成”。已停在 U-Boot 网页，不要重启；"
                "请用网页 Flash Editor 或串口核对，确认无误后再重启。"
            )

        if not reboot:
            progress("BL2/FIP 写入并回读校验完成（按安装计划暂不重启）", 100)
            return
        self._restore_failsafe_auto_reboot(getattr(self, "_failsafe_original", None))
        if not getattr(self, "_failsafe_restored", False):
            raise FlashError(
                "BL2/FIP 已写入并回读确认，但恢复 failsafe_auto_reboot 失败；不要重启。\n"
                "请先在 U-Boot 网页/串口手动恢复该变量。"
            )
        progress("重启设备……", 95)
        reboot_sent = True
        try:
            http_post_empty("http://192.168.1.1/reboot", timeout=10)
        except Exception as e:
            reboot_sent = False
            self.log(f"重启请求未确认：{e}\n请手动断电/重启设备。\n")
        if reboot_sent:
            try:
                wait_http_down(timeout=20, cancel_check=self.check_cancel)
            except FlashError as e:
                raise FlashError(
                    "BL2/FIP 已写入，但 /reboot 后旧 U-Boot 网页一直没有断开；"
                    "不能确认设备真的重启。\n先看串口/电源，不要重复刷。\n"
                    f"等待断开错误：{e}"
                ) from e
        progress(
            "完成，设备正在重启" if reboot_sent
            else "写入完成，但重启请求未确认；请手动断电/重启设备",
            100,
        )

    def read_file(self, path):
        expect = getattr(self, "current_md5", {}).get(path)
        data, md5 = read_image(path, expect)
        self.log(f"读取 {os.path.basename(path)}：{len(data)} 字节，md5={md5}\n")
        return data

def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--fix-dhcp":
        alias = sys.argv[2]
        ok, msg = apply_dhcp(alias)
        root = tk.Tk()
        root.withdraw()
        (messagebox.showinfo if ok else messagebox.showerror)(
            "网卡已设为 DHCP" if ok else "设置失败", msg[-1500:]
        )
        root.destroy()
        return

    root = tk.Tk()
    try:
        ttk.Style().theme_use("clam")
    except Exception:
        pass
    FlashApp(root)
    root.mainloop()
