# -*- coding: utf-8 -*-
"""固件安装 / 升级窗口（纯 UI + 本地分析）。

执行仍然回 app：sysupgrade、网页 /upload、状态机和线程都在 app.py。
这样固件窗口的按钮/提示不会再和主界面混在一起。

v1.9 起增加“内置固件”选择：只从 `images/firmware/manifest.json` 读官方
ImmortalWrt 官方镜像（24.10.7 / 25.12.2）；载入前校验大小/SHA256。内置固件仍然走同一套
`parse_firmware()` / `check_compatibility()`，没有绕过布局判断。
"""
import os
import re

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from .core import IMAGE_DIR, FlashError, State
from .firmware import format_report, check_compatibility, parse_firmware
from .firmware_catalog import format_entry, load_catalog, resolve_builtin
from .ui_window import (
    add_maximize_button, bind_mousewheel, fit_labels, fit_window, make_scrollable,
)

ROLE_LABELS = {
    "ssh-sysupgrade": "SSH sysupgrade",
    "web-factory": "U-Boot 网页 factory/UBI",
    "tftp-initramfs": "TFTP initramfs/recovery",
}


def _role_label(entry):
    return ROLE_LABELS.get(entry.role, entry.role)


def open(app):
    if app.sm.state not in (State.UBOOT_READY, State.SSH_READY):
        messagebox.showwarning(
            "还不能打开",
            "先点“检测网页救援页”或“③ 检测系统与分区”，让工具确认当前环境。\n"
            "固件窗口不会写 BL2/FIP，只处理系统固件。",
        )
        return
    if app.fw_win and app.fw_win.winfo_exists():
        app.fw_win.lift()
        app.fw_win.focus_force()
        return

    app.fw_confirm.set(False)
    app.fw_image = None
    app.fw_report = None
    app.fw_path = ""
    app.fw_builtin = None
    app.fw_builtin_catalog = None
    app.fw_builtin_var.set("")

    win = tk.Toplevel(app.root)
    win.title("固件安装 / 升级 — 先判断能不能刷")
    fit_window(win, preferred=(920, 740), minimum=(760, 520))
    app.fw_win = win

    # 底部按钮固定；上方内容可滚动，小屏不会再把执行按钮裁掉。
    action = ttk.Frame(win, padding=(10, 8))
    action.pack(side="bottom", fill="x")
    ttk.Separator(win, orient="horizontal").pack(side="bottom", fill="x")
    btn_row = ttk.Frame(action)
    btn_row.pack(fill="x")
    app.btn_fw_run = ttk.Button(
        btn_row, text="按推荐路线执行", command=lambda: run(app), state="disabled",
        width=20,
    )
    app.btn_fw_run.pack(side="left")
    app.btn_fw_tftp = ttk.Button(
        btn_row, text="复制 TFTP 救援命令", command=lambda: copy_tftp(app), state="disabled"
    )
    app.btn_fw_tftp.pack(side="left", padx=8)
    ttk.Button(btn_row, text="关闭", command=lambda: close(app)).pack(side="right")
    add_maximize_button(btn_row, win, side="right", padx=8)

    scroll_host = ttk.Frame(win)
    scroll_host.pack(fill="both", expand=True)
    canvas, body = make_scrollable(scroll_host)
    app.fw_scroll_canvas = canvas
    wrap_labels = []

    head = ttk.Label(
        body,
        text="这里只替换系统固件，不写 BL2/FIP。先检测当前环境，再选固件；红色结论不会允许自动执行。",
        font=("Microsoft YaHei UI", 11, "bold"),
        wraplength=880,
    )
    head.pack(anchor="w", padx=10, pady=(10, 4))
    wrap_labels.append(head)

    env_box = ttk.LabelFrame(body, text="当前设备")
    env_box.pack(fill="x", padx=10, pady=5)
    env_row = ttk.Frame(env_box)
    env_row.pack(fill="x", padx=6, pady=5)
    app.fw_env_lbl = ttk.Label(env_row, text="未检测", foreground="#666")
    app.fw_env_lbl.pack(side="left")
    wrap_labels.append(app.fw_env_lbl)
    app.btn_fw_inspect = ttk.Button(
        env_row, text="重新检测当前环境", command=app.start_fw_inspect
    )
    app.btn_fw_inspect.pack(side="right")

    builtin_box = ttk.LabelFrame(body, text="内置固件（ImmortalWrt 官方原版）")
    builtin_box.pack(fill="x", padx=10, pady=5)
    builtin_row = ttk.Frame(builtin_box)
    builtin_row.pack(fill="x", padx=6, pady=5)
    ttk.Label(builtin_row, text="选择：").pack(side="left")
    app.fw_builtin_combo = ttk.Combobox(
        builtin_row, textvariable=app.fw_builtin_var, width=60, state="disabled"
    )
    app.fw_builtin_combo.pack(side="left", fill="x", expand=True, padx=(2, 6))
    app.fw_builtin_combo.bind(
        "<<ComboboxSelected>>", lambda e: _refresh_builtin_info(app)
    )
    app.btn_fw_builtin = ttk.Button(
        builtin_row, text="载入并分析", command=lambda: load_builtin(app), state="disabled"
    )
    app.btn_fw_builtin.pack(side="right")
    app.fw_builtin_info = ttk.Label(
        builtin_box, text="正在读取内置固件清单……", foreground="#666",
        wraplength=870, justify="left",
    )
    app.fw_builtin_info.pack(anchor="w", padx=8, pady=(0, 5))
    wrap_labels.append(app.fw_builtin_info)
    _load_builtin_catalog(app)

    file_box = ttk.LabelFrame(body, text="或手动选择固件文件")
    file_box.pack(fill="x", padx=10, pady=5)
    file_row = ttk.Frame(file_box)
    file_row.pack(fill="x", padx=6, pady=5)
    app.fw_file_lbl = ttk.Label(file_row, text="未选择", foreground="#666")
    app.fw_file_lbl.pack(side="left", fill="x", expand=True)
    wrap_labels.append(app.fw_file_lbl)
    ttk.Button(file_row, text="选择固件…", command=lambda: choose(app)).pack(side="right")
    ttk.Button(file_row, text="重新分析", command=lambda: analyze(app)).pack(side="right", padx=6)

    report_box = ttk.LabelFrame(body, text="兼容性结论")
    report_box.pack(fill="both", expand=True, padx=10, pady=5)
    app.fw_report_box = ScrolledText(
        report_box, height=16, wrap="word", font=("Consolas", 10)
    )
    app.fw_report_box.pack(fill="both", expand=True, padx=6, pady=5)
    app.fw_report_box.configure(state="disabled")

    opt_row = ttk.Frame(body)
    opt_row.pack(fill="x", padx=10, pady=(2, 0))
    ttk.Checkbutton(
        opt_row, text="保留现有配置（不加 sysupgrade -n）", variable=app.fw_keep_config
    ).pack(side="left")
    ttk.Checkbutton(
        opt_row,
        text="我已备份，并确认刷错布局会导致无法启动",
        variable=app.fw_confirm,
    ).pack(side="left", padx=24)

    bind_mousewheel(canvas, body)
    fit_labels(canvas, wrap_labels)

    def on_close():
        if app.sm.busy:
            messagebox.showwarning(
                "正在执行",
                "固件写入/升级/检测执行中不能关窗；关窗不会停止后台步骤，还会丢失进度。\n"
                "等当前步骤结束再关闭。",
            )
            return
        app.fw_win = None
        win.destroy()

    win.protocol("WM_DELETE_WINDOW", on_close)
    refresh(app)


def close(app):
    if app.sm.busy:
        messagebox.showwarning(
            "正在执行",
            "固件写入/升级/检测执行中不能关窗；关窗不会停止后台步骤，还会丢失进度。\n"
            "等当前步骤结束再关闭。",
        )
        return
    if app.fw_win and app.fw_win.winfo_exists():
        app.fw_win.destroy()
    app.fw_win = None


def _load_builtin_catalog(app):
    """读清单；失败只禁用内置下拉，不阻断手动选固件。"""
    try:
        catalog = load_catalog()
    except FlashError as e:
        app.fw_builtin_catalog = None
        if getattr(app, "fw_builtin_combo", None):
            app.fw_builtin_combo.configure(values=[], state="disabled")
        if getattr(app, "btn_fw_builtin", None):
            app.btn_fw_builtin.configure(state="disabled")
        if getattr(app, "fw_builtin_info", None):
            app.fw_builtin_info.configure(text=str(e), foreground="#c00")
        return

    app.fw_builtin_catalog = catalog
    values = catalog.choices()
    if app.fw_builtin_combo:
        app.fw_builtin_combo.configure(
            values=values, state="readonly" if values else "disabled"
        )
    if app.btn_fw_builtin:
        app.btn_fw_builtin.configure(state="normal" if values else "disabled")

    # 打开窗口时只“预选”当前布局的推荐项，不自动分析；用户仍要点载入。
    if values and app.fw_device:
        rec = catalog.recommended_for(app.fw_device.layout)
        if rec:
            app.fw_builtin_var.set(rec.label)
    _refresh_builtin_info(app)


def _refresh_builtin_info(app):
    if not getattr(app, "fw_builtin_info", None):
        return
    cat = app.fw_builtin_catalog
    if not cat:
        return
    bits = []
    if cat.distribution or cat.release:
        bits.append(
            f"{cat.distribution or '内置固件'} {cat.release}（{cat.release_date}）"
            f" · {len(cat.images)} 个官方镜像；载入时校验大小与 SHA256。"
        )
    if cat.errors:
        bits.append("清单有无效条目：" + "；".join(cat.errors[:3]))
    d = app.fw_device
    if d and d.layout == "default":
        bits.append(
            "当前是 default 布局：ImmortalWrt 官方没有 cmcc_a10 default 变体；"
            "stock 64M / ubootmod 122–250M 都不能套 128M 设备的 112 MiB、"
            "256M 设备的 230 MiB NMBM，下面会判红。"
        )
    elif d and d.layout == "stock":
        rec = cat.recommended_for("stock")
        if rec:
            bits.append("当前 stock 布局建议：" + rec.label)
    elif d and d.layout == "ubootmod":
        rec = cat.recommended_for("ubootmod")
        if rec:
            bits.append("当前 ubootmod 布局建议：" + rec.label)
    else:
        bits.append("先检测当前环境；选内置固件后仍按兼容性结论决定能不能刷。")
    if app.fw_builtin:
        bits.append(
            f"已选：{app.fw_builtin.layout} / {_role_label(app.fw_builtin)} / "
            f"{app.fw_builtin.file}"
        )
    color = "#c00" if (d and d.layout == "default") else "#666"
    app.fw_builtin_info.configure(text="\n".join(bits), foreground=color)


def refresh(app):
    if not app.fw_win or not app.fw_win.winfo_exists():
        return
    d = app.fw_device
    if d:
        ubi = f"{d.ubi_size // 1024 // 1024} MiB ubi" if d.ubi_size else "ubi 未读到"
        nmbm = "" if d.nmbm is None else (" / NMBM" if d.nmbm else " / 无 NMBM")
        app.fw_env_lbl.config(
            text=f"{d.source} / {d.layout} / {d.model or '型号未知'} / {ubi}{nmbm}",
            foreground="#0a6",
        )
    else:
        app.fw_env_lbl.config(text="未检测（点右侧按钮）", foreground="#666")
    _refresh_builtin_info(app)

    if app.fw_image:
        tag = "内置 · " if app.fw_builtin else ""
        app.fw_file_lbl.config(
            text=f"{tag}{os.path.basename(app.fw_image.path)}  ({app.fw_image.size // 1024} KiB)",
            foreground="#333",
        )
        # 设备检测结果可能刚刚变化（128/256、default/ubootmod），必须用当前
        # DeviceProfile 重新核对，不能继续显示上一次的绿色结论。
        try:
            app.fw_report = check_compatibility(d, app.fw_image)
        except Exception as e:
            app.fw_report = None
            app.log(f"兼容性复核失败：{e}\n")
    else:
        app.fw_file_lbl.config(text="未选择", foreground="#666")

    if app.fw_image and app.fw_report:
        text = format_report(app.fw_device, app.fw_image, app.fw_report)
        if app.fw_builtin:
            b = app.fw_builtin
            text = (
                f"内置固件：{b.label}\n"
                f"版本：{b.version} / 发布：{b.release_date}\n"
                f"SHA256：{b.sha256}\n"
                f"来源：{b.source_url}\n\n"
            ) + text
        level = app.fw_report.level
    elif app.fw_image:
        text = "已选择固件，点“重新分析”。"
        level = "yellow"
    else:
        text = (
            "① 先点“重新检测当前环境”\n"
            "② 从“内置固件”选一个（推荐）或手动选择文件\n"
            "③ 看结论，再决定是否执行\n\n"
            "说明：U-Boot 的 /upload firmware 只校验镜像完整性，不校验型号与布局；"
            "这个窗口负责把型号、布局、NMBM、ubi 大小和镜像 metadata 对一遍。\n"
            "内置固件来自 ImmortalWrt 官方目录（24.10.7 / 25.12.2）；官方没有 default 变体，"
            "default 布局请自备按该 DTS 构建的固件。"
        )
        level = "yellow"

    app.fw_report_box.configure(state="normal")
    app.fw_report_box.delete("1.0", "end")
    app.fw_report_box.insert("end", text)
    color = {"green": "#0a6", "yellow": "#b36b00", "red": "#c00"}.get(level, "#333")
    app.fw_report_box.tag_add("level", "1.0", "end")
    app.fw_report_box.tag_config("level", foreground=color)
    app.fw_report_box.configure(state="disabled")

    can_run = bool(app.fw_report and app.fw_report.level != "red")
    route = app.fw_report.route if app.fw_report else "unknown"
    if route == "sysupgrade":
        app.btn_fw_run.config(text="系统内 sysupgrade（推荐）", state="normal" if can_run else "disabled")
        app.btn_fw_tftp.config(state="disabled")
    elif route == "web":
        app.btn_fw_run.config(text="U-Boot 网页上传固件", state="normal" if can_run else "disabled")
        app.btn_fw_tftp.config(state="disabled")
    elif route == "tftp":
        app.btn_fw_run.config(text="按推荐路线执行", state="disabled")
        app.btn_fw_tftp.config(state="normal" if can_run else "disabled")
    else:
        app.btn_fw_run.config(text="按推荐路线执行", state="disabled")
        app.btn_fw_tftp.config(state="disabled")


def load_builtin(app):
    cat = app.fw_builtin_catalog
    if not cat:
        messagebox.showerror("内置固件不可用", "内置固件清单没有加载成功；看窗口里的红字。")
        return
    entry = cat.by_label(app.fw_builtin_var.get())
    if not entry:
        messagebox.showwarning("还没选内置固件", "先在内置固件下拉框里选一个。")
        return
    try:
        path = resolve_builtin(entry)
    except FlashError as e:
        messagebox.showerror("内置固件校验失败", str(e))
        return

    app.fw_builtin = entry
    app.fw_path = path
    app.fw_image = None
    app.fw_report = None
    app.log(f"\n=== 内置固件 ===\n{format_entry(entry)}\nSHA256 校验通过：{path}\n")
    analyze(app)


def choose(app):
    path = filedialog.askopenfilename(
        title="选择要安装/升级的固件",
        initialdir=IMAGE_DIR,
        filetypes=[
            ("OpenWrt / FIT / UBI", "*.bin *.itb *.img *.trx *.tar *.gz *.xz *.bz2"),
            ("所有文件", "*.*"),
        ],
    )
    if not path:
        return
    app.fw_builtin = None
    app.fw_builtin_var.set("")
    app.fw_path = path
    app.fw_image = None
    app.fw_report = None
    analyze(app)


def analyze(app):
    if not app.fw_path:
        messagebox.showwarning("还没选固件", "先选内置固件或点“选择固件…”")
        return
    try:
        image = parse_firmware(app.fw_path)
        report = check_compatibility(app.fw_device, image)
    except FlashError as e:
        messagebox.showerror("固件解析失败", str(e))
        return
    except Exception as e:
        messagebox.showerror("固件解析异常", str(e))
        return
    app.fw_image = image
    app.fw_report = report
    if image.kind == "unknown":
        app.log(f"警告：无法识别固件格式 {os.path.basename(app.fw_path)}\n")
    refresh(app)


def run(app):
    if not app.fw_report or not app.fw_image:
        messagebox.showwarning("还没分析", "先选择固件并看兼容性结论")
        return
    if app.fw_report.level == "red":
        messagebox.showerror("不能刷", "结论是红色：先解决布局/型号/镜像类型问题。")
        return
    if not app.fw_confirm.get():
        messagebox.showwarning("请先确认", "请勾选“我已备份，并确认刷错布局会导致无法启动”")
        return
    route = app.fw_report.route
    if route == "sysupgrade":
        app.start_fw_sysupgrade()
    elif route == "web":
        app.start_fw_web_upload()
    elif route == "tftp":
        copy_tftp(app)
    else:
        messagebox.showwarning("没有可执行路线", "看报告里的原因；必要时改走 TFTP 救援。")


def copy_tftp(app):
    if not app.fw_image:
        return
    name = os.path.basename(app.fw_image.path)
    if re.search(r'[\s;"/\\]', name) or ".." in name:
        messagebox.showerror(
            "文件名不适合 U-Boot 命令",
            f"{name}\n请改成不含空格、分号、引号、斜杠的文件名后再复制命令。",
        )
        return
    if app.fw_image.kind != "openwrt-initramfs":
        messagebox.showerror(
            "不能直接 TFTP 刷这种镜像",
            "只有 initramfs/recovery.itb 能 tftpboot + bootm 到内存。\n"
            "sysupgrade/factory/UBI 要么在 OpenWrt 里 sysupgrade，要么用 U-Boot 网页 /upload；\n"
            "不要把这些文件当 initramfs 启动。",
        )
        return
    text = (
        f"tftpboot 0x46000000 {name}\n"
        "bootm 0x46000000\n"
    )
    tftp_dir = os.path.dirname(os.path.abspath(app.fw_image.path))
    msg = (
        "已复制 initramfs 的 TFTP 启动命令。\n"
        f"把 TFTP 共享目录设为：\n{tftp_dir}\n"
        "并确认文件名一致；如果 TFTP 已经在运行，先在 TFTP 窗口停止，改目录后再启动。"
    )
    app.root.clipboard_clear()
    app.root.clipboard_append(text)
    messagebox.showinfo("TFTP 命令", msg)
