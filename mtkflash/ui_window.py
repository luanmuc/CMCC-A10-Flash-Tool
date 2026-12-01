# -*- coding: utf-8 -*-
"""窗口布局小工具：自适应尺寸、滚动内容区、最大化。

刷机工具的所有窗口共用这一套行为，避免不同窗口在小屏/高缩放时
把底部按钮裁到屏幕外。
"""
import tkinter as tk
from tkinter import ttk


def fit_window(window, preferred=(1000, 740), minimum=(760, 520)):
    """把窗口设成当前屏幕放得下的默认尺寸，并允许继续缩放。"""
    try:
        sw = int(window.winfo_screenwidth())
        sh = int(window.winfo_screenheight())
    except (TypeError, ValueError):
        sw, sh = 1366, 768
    width = max(minimum[0], min(preferred[0], sw - 80))
    height = max(minimum[1], min(preferred[1], sh - 120))
    # 极小屏幕下不要让最小尺寸反而把窗口顶出屏幕。
    width = min(width, max(320, sw - 20))
    height = min(height, max(240, sh - 40))
    min_w = min(minimum[0], width)
    min_h = min(minimum[1], height)
    x = max(0, (sw - width) // 2)
    y = max(0, (sh - height) // 2 - 20)
    window.geometry(f"{width}x{height}+{x}+{y}")
    window.minsize(min_w, min_h)
    window.resizable(True, True)
    return width, height


def toggle_maximize(window):
    try:
        window.state("normal" if window.state() == "zoomed" else "zoomed")
    except tk.TclError:
        window.geometry(
            f"{window.winfo_screenwidth()}x{window.winfo_screenheight()}+0+0"
        )


def add_maximize_button(parent, window, **pack_options):
    btn = ttk.Button(
        parent, text="最大化/还原", command=lambda: toggle_maximize(window)
    )
    btn.pack(**pack_options)
    window.bind("<F11>", lambda _event: toggle_maximize(window))
    return btn


def make_scrollable(host):
    """返回 (canvas, body)；body 里的内容可以垂直滚动。"""
    try:
        bg = ttk.Style(host).lookup("TFrame", "background")
    except tk.TclError:
        bg = ""
    if not bg:
        try:
            bg = host.winfo_toplevel().cget("background")
        except tk.TclError:
            bg = "SystemButtonFace"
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


def bind_mousewheel(canvas, body):
    """滚轮滚外层；文本框/表格/下拉框保留自己的滚轮。"""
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


def fit_labels(canvas, labels, padding=48, minimum=360):
    """窗口宽度变化时重设标签换行宽度。"""
    def fit(event=None):
        width = event.width if event is not None else canvas.winfo_width()
        if width <= 1:
            width = canvas.winfo_width()
        wrap = max(minimum, width - padding)
        for label in labels:
            try:
                label.configure(wraplength=wrap)
            except tk.TclError:
                pass

    canvas.bind("<Configure>", fit, add="+")
    canvas.after_idle(fit)
    return fit
