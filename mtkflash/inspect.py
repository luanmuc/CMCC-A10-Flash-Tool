# -*- coding: utf-8 -*-
"""当前设备检查层。

把“从 SSH 读 OpenWrt”和“从 U-Boot 网页读 /sysinfo”这两条探测链集中在这里，
避免 app.py 的多个入口各写一份 /proc/mtd、release、ubus、sysinfo 解析。
"""
from dataclasses import dataclass, field
import json
import re
from typing import Dict, List, Optional

from .core import FlashError
from .firmware import (
    DeviceProfile, layout_from_text, profile_from_parts, ubi_size_from_mtdparts,
)
from .transport import (
    find_part, http_request, parse_mtd_table, detect_layout_hint, mtd_part_writable,
    wait_http_ready,
)


@dataclass
class SshInfo:
    parts: List[dict] = field(default_factory=list)
    total: int = 0
    model: str = ""
    compatible: str = ""
    version: str = ""
    cmdline: str = ""
    dmesg: str = ""
    nmbm_text: str = ""
    mtd_layout: str = ""
    mtd_ok: bool = False
    fpart: Optional[dict] = None
    bpart: Optional[dict] = None
    write_status: Dict[str, bool] = field(default_factory=dict)
    ro_boot: List[str] = field(default_factory=list)
    nand_mb: Optional[int] = None
    nand_mb_source: str = ""
    boot_id: str = ""
    uptime: Optional[float] = None
    recovery: bool = False
    layout_hint: Optional[str] = None
    layout_why: str = ""
    profile: Optional[DeviceProfile] = None


@dataclass
class WebInfo:
    version: str = ""
    model: str = ""
    compatible: str = ""
    layout_text: str = ""
    current_parts: str = ""
    ubi_size: int = 0
    layout: str = "unknown"
    profile: Optional[DeviceProfile] = None


def _release_fields(text):
    fields = {}
    for line in (text or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            fields[k.strip()] = v.strip().strip('"').strip("'")
    return fields


def _ubus_fields(text):
    try:
        data = json.loads(text) if (text or "").strip() else {}
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def inspect_ssh(s):
    """读一个已连接的 SSH 会话；返回 SshInfo，不负责弹窗/按钮。"""
    rc, uid, _ = s.run("id -u")
    if rc != 0 or uid.strip() != "0":
        raise FlashError("当前 SSH 不是 root；OpenWrt 下看/写 mtd、备份和 sysupgrade 都需要 root。")

    rc, mtdbin, _ = s.run("command -v mtd 2>/dev/null")
    mtd_ok = rc == 0 and bool(mtdbin.strip())
    rc, mtd_text, err = s.run("cat /proc/mtd")
    parts, total = parse_mtd_table(mtd_text)
    if not parts:
        raise FlashError(
            "没读到 /proc/mtd 的分区表。\n"
            "确认地址正确、当前系统是 OpenWrt、账号有 root 权限。\n"
            f"返回：{(mtd_text or '')[:200]}{(err or '')[:200]}"
        )

    write_status = {}
    for p in parts:
        write_status[p["dev"]] = mtd_part_writable(s, p)
    ro_boot = [
        p["name"] for p in parts
        if p["name"].strip().lower() in ("bl2", "fip")
        and write_status.get(p["dev"]) is False
    ]

    _, cmdline, _ = s.run("cat /proc/cmdline")
    _, model, _ = s.run(
        "cat /tmp/sysinfo/model 2>/dev/null || cat /proc/device-tree/model 2>/dev/null"
    )
    model = model.strip().replace("\x00", "")
    _, dmesg, _ = s.run("dmesg 2>/dev/null | grep -iE 'spi-nand|nand:' | head -5")
    _, nmbm_text, _ = s.run("dmesg 2>/dev/null | grep -i nmbm | head -3")
    _, release, _ = s.run("cat /etc/openwrt_release 2>/dev/null")
    _, ubus, _ = s.run("ubus call system board 2>/dev/null")
    _, env, _ = s.run("fw_printenv mtd_layout mtdparts bootcmd 2>/dev/null")
    _, boot_id, _ = s.run("cat /proc/sys/kernel/random/boot_id 2>/dev/null")
    _, uptime_text, _ = s.run("cat /proc/uptime 2>/dev/null")
    try:
        uptime = float(uptime_text.split()[0])
    except (ValueError, IndexError):
        uptime = None

    release_fields = _release_fields(release)
    ubus_fields = _ubus_fields(ubus)
    if not model:
        model = str(ubus_fields.get("model") or ubus_fields.get("board_name") or "")
    compatible = str(ubus_fields.get("board_name") or ubus_fields.get("compatible") or "")
    version = (
        release_fields.get("DISTRIB_DESCRIPTION")
        or release_fields.get("DISTRIB_RELEASE")
        or ""
    )

    mtd_layout = ""
    mtdparts = ""
    for line in env.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == "mtd_layout":
                mtd_layout = v.strip()
            elif k.strip() == "mtdparts":
                mtdparts = v.strip()

    nand_mb = None
    nand_mb_source = ""
    # 优先看 spi-nand/nand 驱动那行的总容量；不能拿 dmesg 里第一个
    # "xx MiB"（可能是 NMBM/ubi 的可用空间）当 NAND 总容量。
    m = re.search(r"(?:spi-?nand|nand)[^\n]{0,100}?(\d+)\s*MiB", dmesg, re.IGNORECASE)
    if not m:
        m = re.search(r"(?:flash|MTD)[^\n]{0,100}?(\d+)\s*MiB", dmesg, re.IGNORECASE)
    if m:
        nand_mb = int(m.group(1))
        if nand_mb in (128, 256):
            nand_mb_source = "dmesg"
    if nand_mb not in (128, 256):
        # MTD 分区表合计只是“当前布局可用空间”，不等于物理 NAND；
        # 只把它作为提示，不允许上游据此自动锁定 stock 容量。
        if total >= 180 * 1024 * 1024:
            nand_mb = 256
            nand_mb_source = "mtd_total"
        elif total >= 100 * 1024 * 1024:
            nand_mb = 128
            nand_mb_source = "mtd_total"
        else:
            nand_mb = None
            nand_mb_source = ""

    layout_hint, layout_why = detect_layout_hint(parts)
    nmbm_probe = " ".join([nmbm_text, mtd_layout, mtdparts, cmdline]).lower()
    if "nmbm" in nmbm_probe:
        nmbm = True
    elif "spi-nand" in nmbm_probe or "spi_nand" in nmbm_probe:
        nmbm = False
    else:
        nmbm = None
    profile = profile_from_parts(
        parts, model=model, compatible=compatible, mtd_layout=mtd_layout,
        nmbm=nmbm, source="ssh", version=version,
    )
    # 只有 dmesg 的物理容量才写进 profile；mtd_total 只是提示，避免被
    # 计划层/UI 当成可靠物理 NAND 证据。
    if nand_mb_source == "dmesg" and nand_mb in (128, 256):
        profile.nand_mb = nand_mb
    recovery = bool(re.search(
        r"(?:root=/dev/ram|rdinit=|initramfs|rootfstype=ramfs)",
        cmdline or "", re.IGNORECASE,
    ))
    return SshInfo(
        parts=parts, total=total, model=model, compatible=compatible,
        version=version, cmdline=cmdline.strip(), dmesg=dmesg.strip(),
        nmbm_text=nmbm_text.strip(), mtd_layout=mtd_layout, mtd_ok=mtd_ok,
        fpart=find_part(parts, ["fip"]), bpart=find_part(parts, ["bl2"]),
        write_status=write_status, ro_boot=ro_boot, nand_mb=nand_mb,
        nand_mb_source=nand_mb_source, boot_id=boot_id.strip(),
        uptime=uptime, recovery=recovery,
        layout_hint=layout_hint, layout_why=layout_why, profile=profile,
    )


def inspect_web(version=None):
    """读 U-Boot 网页 /sysinfo；返回 WebInfo，不负责弹窗/按钮。"""
    if version is None:
        version = wait_http_ready(timeout=12)
    code, body = http_request("http://192.168.1.1/sysinfo", timeout=10)
    if code != 200:
        raise FlashError(f"读取 /sysinfo 失败：HTTP {code}")
    try:
        info = json.loads(body.decode("utf-8", "replace"))
    except ValueError as e:
        raise FlashError(f"/sysinfo 不是 JSON：{e}")
    if not isinstance(info, dict):
        raise FlashError("/sysinfo 不是 JSON 对象")

    board = info.get("board")
    storage = info.get("storage")
    if not isinstance(board, dict):
        board = {}
    if not isinstance(storage, dict):
        storage = {}
    mtd = storage.get("mtd_layout") or {}
    if not isinstance(mtd, dict):
        mtd = {}
    model = str(board.get("model") or "")
    compatible = str(board.get("compatible") or "")
    layout_text = str(mtd.get("current") or info.get("build_variant") or "")
    current_parts = str(mtd.get("current_parts") or "")
    ubi_size = ubi_size_from_mtdparts(current_parts)
    layout = layout_from_text(layout_text)
    if layout == "unknown" and ubi_size:
        layout = profile_from_parts(
            [{"name": "ubi", "size": ubi_size}], source="web"
        ).layout
    if layout == "unknown":
        # ubootmod 的 OpenWrt DTS 用 spi-nand0，且 ubi 写成 -(ubi)，
        # 没有固定 ubi 大小，也没有 mtd_layout 节点；只能按 mtdids 判断。
        low_parts = current_parts.lower()
        if "spi-nand" in low_parts and "nmbm" not in low_parts:
            layout = "ubootmod"
    nmbm = None
    if layout in ("stock", "default"):
        nmbm = True
    elif layout == "ubootmod":
        nmbm = False
    profile = DeviceProfile(
        source="web", layout=layout, model=model, compatible=compatible,
        version=version, ubi_size=ubi_size, nmbm=nmbm, mtd_layout=layout_text,
    )
    return WebInfo(
        version=version, model=model, compatible=compatible, layout_text=layout_text,
        current_parts=current_parts, ubi_size=ubi_size, layout=layout, profile=profile,
    )
