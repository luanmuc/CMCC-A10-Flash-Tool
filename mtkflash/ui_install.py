# -*- coding: utf-8 -*-
"""整套安装 / 布局转换窗口（只做 UI 与计划展示）。

写 flash 仍回 app.py 的 install_* host 方法；这个窗口不直接碰串口/HTTP/SSH。
"""
import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from .core import State
from .firmware import DeviceProfile, LAYOUT_LABELS
from .install_catalog import load_install_catalog
from .install_plan import MODE_LABELS, build_install_plan, format_plan

STATUS_LABELS = {
    "pending": "待执行",
    "running": "进行中",
    "ok": "完成",
    "failed": "失败",
    "error": "异常",
    "unconfirmed": "未确认",
}


def _window_size(screen_w, screen_h):
    """返回一个不超出当前屏幕的默认窗口尺寸。

    Windows 高缩放/小屏下，固定 1000x940 会把底部操作区推到屏幕外；
    这里只决定初始大小，窗口本身允许继续缩放和最大化。
    """
    try:
        sw = int(screen_w)
        sh = int(screen_h)
    except (TypeError, ValueError):
        sw, sh = 1366, 768
    width = max(780, min(1000, sw - 80))
    height = max(560, min(740, sh - 120))
    return width, height


def _make_scrollable(host):
    """给内容区加垂直滚动，底部操作栏由调用方固定在外层。"""
    bg = ttk.Style(host).lookup("TFrame", "background") or host.cget("background")
    canvas = tk.Canvas(
        host, highlightthickness=0, borderwidth=0, background=bg,
        yscrollincrement=18,
    )
    scrollbar = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=scrollbar.set)
    scrollbar.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True)

    body = ttk.Frame(canvas)
    body_id = canvas.create_window((0, 0), window=body, anchor="nw")

    def on_body_configure(_event=None):
        canvas.configure(scrollregion=canvas.bbox("all"))

    def on_canvas_configure(event):
        canvas.itemconfigure(body_id, width=max(1, event.width))

    body.bind("<Configure>", on_body_configure)
    canvas.bind("<Configure>", on_canvas_configure)
    return canvas, body


def _bind_scroll_wheel(canvas, body):
    """鼠标滚轮滚外层；文本框/表格/下拉框保留自己的滚轮行为。"""
    def on_wheel(event):
        if getattr(event, "num", None) == 4:
            canvas.yview_scroll(-3, "units")
        elif getattr(event, "num", None) == 5:
            canvas.yview_scroll(3, "units")
        else:
            delta = getattr(event, "delta", 0)
            if delta:
                step = int(-delta / 120) or (-1 if delta > 0 else 1)
                canvas.yview_scroll(step * 2, "units")

    def bind_widget(widget):
        if isinstance(widget, (tk.Text, ttk.Treeview, ttk.Combobox, ttk.Scrollbar)):
            return
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            widget.bind(sequence, on_wheel, add="+")
        for child in widget.winfo_children():
            bind_widget(child)

    for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        canvas.bind(sequence, on_wheel, add="+")
    bind_widget(body)


def _device(app):
    if app.fw_device:
        return app.fw_device
    layout = app.detected_layout or "unknown"
    model = ""
    if app.detected_model:
        model = "CMCC-A10"
    ubi = 0
    return DeviceProfile(source="unknown", layout=layout, model=model, ubi_size=ubi)


def _capacity(app):
    """只在有硬件证据时自动填容量；读不到就留空，绝不默认 128。"""
    device = app.fw_device
    if device and device.layout in ("default", "ubootmod") and device.ubi_size:
        return 256 if device.ubi_size >= 180 * 1024 * 1024 else 128
    if device and device.nand_mb in (128, 256):
        return device.nand_mb
    for text in (
        getattr(device, "model", "") if device else "",
        app.detected_model or "",
    ):
        t = str(text).lower()
        if "256" in t:
            return 256
        if "128" in t:
            return 128
    return 0


def _device_text(app):
    d = app.fw_device
    if not d:
        return "未检测：先点主界面“检测网页救援页”或“③ 检测系统与分区”。"
    ubi = f"{d.ubi_size // 1024 // 1024} MiB" if d.ubi_size else "未读到"
    nmbm = "未确认" if d.nmbm is None else ("开" if d.nmbm else "关")
    if d.nand_mb in (128, 256):
        nand = f"{d.nand_mb}MB"
    elif app.detected_model:
        nand = app.detected_model
    elif d.ubi_size:
        nand = f"由 ubi {d.ubi_size // 1024 // 1024} MiB 推断"
    else:
        nand = "未确认（必须手选）"
    return (
        f"型号：{d.model or '未读到'}    NAND：{nand}    当前布局："
        f"{LAYOUT_LABELS.get(d.layout, d.layout)}    NMBM：{nmbm}    ubi：{ubi}"
    )


def _plan_choices(catalog):
    return [p.id for p in catalog.plans.values()]


def set_busy(app, busy):
    """执行整套安装时锁住会改计划的控件，避免界面上的选择和执行中的计划不一致。"""
    items = getattr(app, "install_lock_widgets", [])
    for widget, normal_state in items:
        try:
            if not widget.winfo_exists():
                continue
            if busy:
                widget.configure(state="disabled")
            else:
                # 只读下拉框恢复 readonly；普通控件恢复 normal。
                # 擦除确认框只在“布局转换”模式下可勾；ATF 无选项时保持禁用。
                state = normal_state
                if widget is getattr(app, "install_erase_cb", None):
                    state = ("normal" if app.install_mode.get() in ("layout", "first")
                             else "disabled")
                elif widget is getattr(app, "install_atf_combo", None):
                    state = "readonly" if widget.cget("values") else "disabled"
                widget.configure(state=state)
        except tk.TclError:
            pass
    if busy:
        try:
            app.btn_install_run.configure(state="disabled")
        except (AttributeError, tk.TclError):
            pass
        try:
            app.install_run_hint.configure(
                text="正在执行，不能关窗中止；等步骤结束或看日志按失败提示处理。",
                foreground="#a33",
            )
        except (AttributeError, tk.TclError):
            pass


def open(app):
    if app.sm.state not in (State.IDLE, State.UBOOT_READY):
        messagebox.showwarning(
            "还不能打开",
            "整套安装要从 U-Boot 网页或空闲串口开始。\n"
            "正在运行的 SSH 救援系统请先重启到 U-Boot，或先用“只升级系统”。",
        )
        return
    if app.install_win and app.install_win.winfo_exists():
        app.install_win.lift()
        app.install_win.focus_force()
        return

    try:
        catalog = load_install_catalog()
    except Exception as e:
        messagebox.showerror("安装清单读取失败", str(e))
        return
    app.install_catalog = catalog
    app.install_custom_system = getattr(app, "install_custom_system", "") or ""
    plan_entry = catalog.plans.get(app.install_plan_id.get().strip() or "A")
    if plan_entry and plan_entry.first_install:
        # D 重新打开窗口也必须重新手选容量，不能沿用上次的 128/256。
        app.install_capacity.set("")
    else:
        app.install_capacity.set(str(_capacity(app)) if _capacity(app) else "")
    app.install_confirm.set(False)
    app.install_erase.set(False)
    app.install_skip_serial.set(False)

    win = tk.Toplevel(app.root)
    win.title("整套安装 / 布局转换 / 首刷救砖 — 先算方案，再执行")
    width, height = _window_size(win.winfo_screenwidth(), win.winfo_screenheight())
    screen_w, screen_h = win.winfo_screenwidth(), win.winfo_screenheight()
    pos_x = max(0, (screen_w - width) // 2)
    pos_y = max(0, (screen_h - height) // 2 - 20)
    win.geometry(f"{width}x{height}+{pos_x}+{pos_y}")
    win.minsize(760, 520)
    win.resizable(True, True)
    app.install_win = win

    def toggle_maximize():
        try:
            win.state("normal" if win.state() == "zoomed" else "zoomed")
        except tk.TclError:
            win.geometry(f"{win.winfo_screenwidth()}x{win.winfo_screenheight()}+0+0")

    # 底部操作栏先占住窗口底部，不随内容滚动，保证任何屏幕高度都能点到按钮。
    action = ttk.Frame(win, padding=(10, 8))
    action.pack(side="bottom", fill="x")
    ttk.Separator(win, orient="horizontal").pack(side="bottom", fill="x")

    app.install_run_hint = ttk.Label(
        action, text="", foreground="#a33", justify="left", wraplength=900
    )
    app.install_run_hint.pack(anchor="w", pady=(0, 6))

    btn = ttk.Frame(action)
    btn.pack(fill="x")
    app.btn_install_run = ttk.Button(
        btn, text="开始执行整套安装", command=lambda: run(app),
        state="disabled", width=20,
    )
    app.btn_install_run.pack(side="left")
    ttk.Button(btn, text="刷新方案", command=lambda: refresh(app)).pack(side="left", padx=8)
    ttk.Button(btn, text="关闭", command=lambda: close(app)).pack(side="right")
    ttk.Button(
        btn, text="最大化/还原", command=toggle_maximize
    ).pack(side="right", padx=8)
    win.bind("<F11>", lambda _event: toggle_maximize())

    scroll_host = ttk.Frame(win)
    scroll_host.pack(fill="both", expand=True)
    canvas, body = _make_scrollable(scroll_host)
    app.install_scroll_canvas = canvas
    wrap_labels = []

    head1 = ttk.Label(
        body,
        text="这里只做“引导 + 布局 + 系统”的整套安装；D 支持当前布局任意，但入口必须是串口 BROM 或在线 U-Boot 网页；只升级系统请回主界面“只升级系统”。",
        font=("Microsoft YaHei UI", 11, "bold"),
        wraplength=900,
    )
    head1.pack(anchor="w", padx=10, pady=(10, 3))
    wrap_labels.append(head1)
    head2 = ttk.Label(
        body,
        text="正在运行的 SSH 救援系统不是整套安装入口：先重启到 U-Boot 网页，或接串口从 BROM 开始。",
        foreground="#a33",
        wraplength=900,
    )
    head2.pack(anchor="w", padx=10, pady=(0, 2))
    wrap_labels.append(head2)
    head3 = ttk.Label(
        body,
        text="方案只按清单里真实存在、哈希核对过的组合生成；缺文件会红色阻断，不会假装能刷。",
        foreground="#666",
        wraplength=900,
    )
    head3.pack(anchor="w", padx=10, pady=(0, 6))
    wrap_labels.append(head3)

    dev_box = ttk.LabelFrame(body, text="当前设备")
    dev_box.pack(fill="x", padx=10, pady=4)
    app.install_dev_lbl = ttk.Label(
        dev_box, text=_device_text(app), foreground="#333", wraplength=900, justify="left"
    )
    app.install_dev_lbl.pack(anchor="w", padx=8, pady=5)
    wrap_labels.append(app.install_dev_lbl)

    ctl = ttk.LabelFrame(body, text="方案")
    ctl.pack(fill="x", padx=10, pady=4)
    row = ttk.Frame(ctl)
    row.pack(fill="x", padx=8, pady=4)

    ttk.Label(row, text="模式：").pack(side="left")
    app.install_mode_radios = []
    for key in ("boot_only", "full", "layout", "first"):
        rb = ttk.Radiobutton(
            row, text=MODE_LABELS[key], value=key, variable=app.install_mode,
            command=lambda: refresh(app),
        )
        rb.pack(side="left", padx=(0, 12))
        app.install_mode_radios.append(rb)

    row2 = ttk.Frame(ctl)
    row2.pack(fill="x", padx=8, pady=4)
    ttk.Label(row2, text="方案：").pack(side="left")
    app.install_plan_combo = ttk.Combobox(
        row2, textvariable=app.install_plan_id, width=8, state="readonly",
        values=_plan_choices(catalog),
    )
    app.install_plan_combo.pack(side="left")
    app.install_plan_combo.bind("<<ComboboxSelected>>", lambda e: refresh(app))
    app.install_plan_desc = ttk.Label(
        row2, text="", foreground="#666", wraplength=600, justify="left"
    )
    app.install_plan_desc.pack(side="left", padx=10, fill="x", expand=True)

    row3 = ttk.Frame(ctl)
    row3.pack(fill="x", padx=8, pady=4)
    ttk.Label(row3, text="引导版本：").pack(side="left")
    app.install_atf_combo = ttk.Combobox(
        row3, textvariable=app.install_atf, width=12, state="readonly"
    )
    app.install_atf_combo.pack(side="left")
    app.install_atf_combo.bind("<<ComboboxSelected>>", lambda e: refresh(app))

    ttk.Label(row3, text="NAND：").pack(side="left", padx=(18, 0))
    app.install_cap_combo = ttk.Combobox(
        row3, textvariable=app.install_capacity, width=8, state="readonly",
        values=["128", "256"],
    )
    app.install_cap_combo.pack(side="left")
    app.install_cap_combo.bind("<<ComboboxSelected>>", lambda e: refresh(app))

    row4 = ttk.Frame(ctl)
    row4.pack(fill="x", padx=8, pady=4)
    ttk.Label(row4, text="系统：").pack(side="left")
    app.install_system_combo = ttk.Combobox(
        row4, textvariable=app.install_system_choice, width=58, state="readonly"
    )
    app.install_system_combo.pack(side="left", fill="x", expand=True, padx=(2, 6))
    app.install_system_combo.bind(
        "<<ComboboxSelected>>", lambda e: choose_builtin_system(app)
    )
    btn_custom = ttk.Button(row4, text="自定义…", command=lambda: choose_system(app))
    btn_custom.pack(side="right")
    btn_clear = ttk.Button(row4, text="清除", command=lambda: clear_system(app))
    btn_clear.pack(side="right", padx=4)

    app.install_system_lbl = ttk.Label(
        ctl, text="", foreground="#666", wraplength=900, justify="left"
    )
    app.install_system_lbl.pack(anchor="w", padx=8, pady=(0, 4))
    wrap_labels.append(app.install_system_lbl)

    opt = ttk.Frame(body)
    opt.pack(fill="x", padx=10, pady=(0, 2))
    app.install_skip_cb = ttk.Checkbutton(
        opt, text="U-Boot 网页已在线，跳过串口载入",
        variable=app.install_skip_serial, command=lambda: refresh(app),
    )
    app.install_skip_cb.pack(side="left")
    app.install_confirm_cb = ttk.Checkbutton(
        opt, text="我已备份 BL2/FIP/系统，并接受刷错布局会导致无法启动",
        variable=app.install_confirm,
    )
    app.install_confirm_cb.pack(side="left", padx=24)
    app.install_erase_cb = ttk.Checkbutton(
        opt, text="首刷/布局转换：确认清空系统区/配置",
        variable=app.install_erase,
    )
    app.install_erase_cb.pack(side="left", padx=12)

    report_box = ttk.LabelFrame(body, text="兼容性与执行计划")
    report_box.pack(fill="both", expand=True, padx=10, pady=4)
    app.install_report = ScrolledText(
        report_box, height=15, wrap="word", font=("Consolas", 10)
    )
    app.install_report.pack(fill="both", expand=True, padx=6, pady=5)
    app.install_report.configure(state="disabled")

    steps_box = ttk.LabelFrame(body, text="步骤")
    steps_box.pack(fill="x", padx=10, pady=4)
    app.install_tree = ttk.Treeview(
        steps_box, columns=("step", "status", "detail"), show="headings", height=7
    )
    app.install_tree.heading("step", text="步骤")
    app.install_tree.heading("status", text="状态")
    app.install_tree.heading("detail", text="说明")
    app.install_tree.column("step", width=150, anchor="w")
    app.install_tree.column("status", width=80, anchor="center")
    app.install_tree.column("detail", width=700, anchor="w")
    tree_xscroll = ttk.Scrollbar(
        steps_box, orient="horizontal", command=app.install_tree.xview
    )
    app.install_tree.configure(xscrollcommand=tree_xscroll.set)
    app.install_tree.pack(fill="x", padx=6, pady=(5, 0))
    tree_xscroll.pack(fill="x", padx=6, pady=(0, 5))

    def fit_wrap(event=None):
        width = event.width if event is not None else canvas.winfo_width()
        if width <= 1:
            width = win.winfo_width()
        wrap = max(360, width - 48)
        for label in wrap_labels:
            try:
                label.configure(wraplength=wrap)
            except tk.TclError:
                pass
        try:
            app.install_run_hint.configure(wraplength=wrap)
        except (AttributeError, tk.TclError):
            pass

    canvas.bind("<Configure>", fit_wrap, add="+")
    _bind_scroll_wheel(canvas, body)
    win.after_idle(fit_wrap)

    app.install_lock_widgets = [
        (w, "normal") for w in app.install_mode_radios
    ] + [
        (app.install_plan_combo, "readonly"),
        (app.install_atf_combo, "readonly"),
        (app.install_cap_combo, "readonly"),
        (app.install_system_combo, "readonly"),
        (btn_custom, "normal"),
        (btn_clear, "normal"),
        (app.install_skip_cb, "normal"),
        (app.install_confirm_cb, "normal"),
        (app.install_erase_cb, "normal"),
    ]

    def on_close():
        if app.sm.busy and app.sm.state is State.INSTALLING:
            messagebox.showwarning(
                "正在执行",
                "整套安装执行中不能关窗中止；关窗不会停止后台步骤。\n"
                "等步骤结束，或看日志按失败提示处理。",
            )
            return
        app.install_win = None
        app.install_step_cb = None
        win.destroy()

    win.protocol("WM_DELETE_WINDOW", on_close)
    app.install_step_cb = lambda step, status, detail: update_step(app, step, status, detail)
    refresh(app)


def close(app):
    if app.sm.busy and app.sm.state is State.INSTALLING:
        messagebox.showwarning(
            "正在执行",
            "整套安装执行中不能关窗中止；关窗不会停止后台步骤。\n"
            "等步骤结束，或看日志按失败提示处理。",
        )
        return
    if app.install_win and app.install_win.winfo_exists():
        app.install_win.destroy()
    app.install_win = None
    app.install_step_cb = None


def choose_builtin_system(app):
    """选择内置系统版本；清掉自定义文件覆盖。"""
    plan_id = app.install_plan_id.get().strip() or "A"
    plan_entry = app.install_catalog.plans.get(plan_id)
    if not plan_entry:
        return
    label = app.install_system_choice.get()
    selected = None
    for entry in app.install_catalog.system_entries(plan_entry):
        if entry.label == label:
            selected = entry
            break
    if selected is None:
        return
    app.install_custom_system = ""
    app.install_system_id.set(selected.id)
    refresh(app)


def choose_system(app):
    path = filedialog.askopenfilename(
        title="选择与目标布局匹配的系统镜像",
        filetypes=[
            ("固件镜像", "*.bin *.itb *.img *.trx *.tar"),
            ("所有文件", "*.*"),
        ],
    )
    if path:
        app.install_custom_system = path
        app.install_system_id.set("")
        refresh(app)


def clear_system(app):
    app.install_custom_system = ""
    plan_id = app.install_plan_id.get().strip() or "A"
    plan_entry = app.install_catalog.plans.get(plan_id)
    app.install_system_id.set(plan_entry.system_id if plan_entry else "")
    refresh(app)


def _set_report(app, text):
    app.install_report.configure(state="normal")
    app.install_report.delete("1.0", "end")
    app.install_report.insert("1.0", text)
    app.install_report.configure(state="disabled")


def _reset_steps(app, plan):
    for item in app.install_tree.get_children():
        app.install_tree.delete(item)
    for step in plan.steps:
        app.install_tree.insert(
            "", "end", iid=step.key,
            values=(step.title, STATUS_LABELS["pending"], step.detail),
        )


def update_step(app, step, status, detail=""):
    try:
        tree = getattr(app, "install_tree", None)
        if not tree or not tree.winfo_exists() or not tree.exists(step.key):
            return
        values = list(tree.item(step.key, "values"))
        values[1] = STATUS_LABELS.get(status, status)
        if detail:
            values[2] = detail
        tree.item(step.key, values=values)
        tree.see(step.key)
    except tk.TclError:
        pass


def refresh(app):
    if not getattr(app, "install_win", None) or not app.install_win.winfo_exists():
        return
    # 执行中不要在后台步骤之间重建计划/清空步骤状态；只让执行器更新步骤行。
    if app.sm.busy and app.sm.state is State.INSTALLING:
        return
    catalog = app.install_catalog
    plan_id = app.install_plan_id.get().strip() or "A"
    plan_entry = catalog.plans.get(plan_id)
    if plan_entry:
        app.install_plan_desc.configure(text=plan_entry.label + " — " + plan_entry.note)
        # D 只有“首刷/救砖”模式；A/B/C 不能误选 first。切方案时自动纠正，
        # 用户仍可手动切回，但非法组合会在 build_install_plan 里红。
        if getattr(plan_entry, "first_install", False):
            if app.install_mode.get() != "first":
                app.install_mode.set("first")
                # D 是任意状态首刷：不能沿用主界面当前设备的容量推断，
                # 必须让用户按 NAND 丝印重新手选 128/256。
                app.install_capacity.set("")
        elif app.install_mode.get() == "first":
            app.install_mode.set("full")
    app.install_dev_lbl.configure(text=_device_text(app))

    # 系统版本是方案内的白名单：D 有 24.10.7 / 25.12.2，A/B/C 仍只有各自
    # 的一个系统。自定义文件优先；选内置项会清掉自定义覆盖。
    system_entries = catalog.system_entries(plan_entry) if plan_entry else []
    system_labels = [entry.label for entry in system_entries]
    app.install_system_combo.configure(
        values=system_labels, state="readonly" if system_labels else "disabled"
    )
    if app.install_custom_system:
        app.install_system_id.set("")
        app.install_system_choice.set(
            "自定义：" + os.path.basename(app.install_custom_system)
        )
        app.install_system_combo.configure(state="disabled")
    else:
        allowed_ids = [entry.id for entry in system_entries]
        if app.install_system_id.get() not in allowed_ids:
            app.install_system_id.set(plan_entry.system_id if plan_entry else "")
        selected_system = next(
            (entry for entry in system_entries
             if entry.id == app.install_system_id.get()),
            None,
        )
        app.install_system_choice.set(selected_system.label if selected_system else "")

    try:
        cap = int(app.install_capacity.get() or "")
    except ValueError:
        # 不在这里用当前设备兜底：D 必须由用户按丝印手选容量；
        # A/B/C 打开窗口时已经填过，用户清空就应当重新选。
        cap = 0
    options = catalog.atf_options(plan_entry, cap) if plan_entry else []
    app.install_atf_combo.configure(values=options, state="readonly" if options else "disabled")
    if options and app.install_atf.get() not in options:
        app.install_atf.set(options[0])
    if not options:
        app.install_atf.set("")

    mode = app.install_mode.get()
    app.install_erase_cb.configure(
        state="normal" if mode in ("layout", "first") else "disabled"
    )
    if mode not in ("layout", "first"):
        app.install_erase.set(False)

    try:
        plan = build_install_plan(
            _device(app), mode, plan_id, app.install_atf.get(), capacity=cap,
            custom_system_path=(app.install_custom_system or None),
            catalog=catalog,
            system_id=(app.install_system_id.get() or None),
        )
    except Exception as e:
        _set_report(app, f"方案解析失败：\n{e}")
        app.install_plan = None
        app.install_system_lbl.configure(text="—")
        app.btn_install_run.configure(state="disabled")
        try:
            app.install_run_hint.configure(
                text="方案解析失败，按钮不可用；看上方报告里的红色原因。",
                foreground="#a33",
            )
        except (AttributeError, tk.TclError):
            pass
        return
    app.install_plan = plan
    system_text = plan.system.label if plan.system else "只换引导，不写系统"
    if plan.first_install:
        system_text += "（D 的 recovery 固定 24.10.7，仅临时载入内存）"
    app.install_system_lbl.configure(text=system_text)
    _set_report(app, format_plan(plan))
    _reset_steps(app, plan)
    has_boot_path = (
        app.sm.state is State.UBOOT_READY
        or bool(app.var_port.get().strip())
        or app.install_skip_serial.get()
    )
    enabled = plan.executable and app.sm.state in (State.IDLE, State.UBOOT_READY) and has_boot_path
    app.btn_install_run.configure(state="normal" if enabled else "disabled")
    try:
        if enabled:
            app.install_run_hint.configure(
                text="计划可执行，可以点左侧“开始执行整套安装”。",
                foreground="#217a46",
            )
        else:
            app.install_run_hint.configure(
                text="按钮灰色：先确认 NAND 容量、勾选上面的确认项，并确认入口是串口 BROM 或在线 U-Boot。",
                foreground="#a33",
            )
    except (AttributeError, tk.TclError):
        pass


def run(app):
    plan = getattr(app, "install_plan", None)
    if not plan:
        return
    app.start_install(plan)
