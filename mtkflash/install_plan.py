# -*- coding: utf-8 -*-
"""整套安装计划解析（纯逻辑，不碰串口/网页/界面）。

输入：当前设备、安装模式、A/B/C/D 方案、ATF 版本、NAND 容量、可选自定义系统。
输出：一个 InstallPlan；界面只负责显示，执行器只负责按 steps 执行。

这里的原则：
- 不把“能选”当成“能刷”；布局、NMBM、容量、镜像角色必须同时对得上；
- 缺文件、缺系统、缺 BL2 就进 blockers，不生成一条假的执行路线；
- 布局转换和普通整套安装分开，跨 NMBM 必须显式走 layout 模式。
"""
from dataclasses import dataclass, field
import os
from typing import Dict, List, Optional

from .core import FlashError
from .firmware import (
    DeviceProfile, LAYOUT_LABELS, check_compatibility, parse_firmware,
)
from .firmware_catalog import resolve_builtin
from .install_catalog import (
    BootEntry,
    load_install_catalog, sha256_file,
)

MODE_LABELS = {
    "boot_only": "只换引导（同布局）",
    "full": "整套安装",
    "layout": "布局转换",
    "first": "首刷/救砖（串口/网页入口）",
}

TARGET_UBI_MIB = {
    ("stock", 128): 64,
    ("stock", 256): 64,
    ("default", 128): 112,
    ("default", 256): 230,
    ("ubootmod", 128): 122,
    ("ubootmod", 256): 250,
}


@dataclass
class SystemSelection:
    label: str
    path: str
    layout: str
    kind: str
    role: str
    transport: str
    official: bool
    size: int
    version: str = ""
    firmware_id: str = ""
    notes: List[str] = field(default_factory=list)


@dataclass
class PlanStep:
    key: str
    title: str
    detail: str
    kind: str
    transport: str = ""
    optional: bool = False


@dataclass
class InstallPlan:
    plan_id: str
    label: str
    mode: str
    source_layout: str
    target_layout: str
    target_nmbm: bool
    target_ubi_mib: int
    capacity: int
    boot: Optional[BootEntry] = None
    system: Optional[SystemSelection] = None
    recovery_image: Optional[SystemSelection] = None
    steps: List[PlanStep] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    note: str = ""
    env_updates: Dict[str, str] = field(default_factory=dict)
    recovery: str = ""
    source_state: str = ""
    first_install: bool = False
    ssh_host: str = ""

    @property
    def executable(self):
        if self.blockers or self.boot is None:
            return False
        if self.first_install and self.recovery_image is None:
            return False
        return True


def _capacity_from_device(device, capacity=None):
    # default/ubootmod 的容量必须由当前 ubi 反推；手选值只能在拉不出来时
    # 作为“待确认”的候选，不能直接盖过真实分区表（256M 机器也可能跑 128M 布局）。
    if capacity in (128, 256) and (
        device is None or getattr(device, "layout", "unknown") not in ("default", "ubootmod")
    ):
        return capacity
    if device is not None:
        layout = getattr(device, "layout", "unknown")
        ubi_mib = (getattr(device, "ubi_size", 0) or 0) / 1024 / 1024
        # default/ubootmod 的 128/256 只由 ubi 大小决定；256M 物理 NAND
        # 也可能跑 128M/default 布局，不能先用 nand_mb 盖掉。
        if layout in ("default", "ubootmod"):
            if ubi_mib >= 180:
                return 256
            if ubi_mib >= 90:
                return 128
            # ubootmod 的网页 /sysinfo 是 spi-nand0:...-(ubi)，读不到固定
            # ubi 大小；C 只写 FIP、保留 BL2，可以按手选容量继续，但必须提示。
            if not ubi_mib and capacity in (128, 256):
                # 256M 固定 mtdparts 的 default FIP 没有 /sysinfo 分区表；
                # ubootmod 也是 -(ubi)。两种都只能按手选容量继续，计划层给 warning。
                return capacity
            return None
        nand = getattr(device, "nand_mb", None)
        if nand in (128, 256):
            return nand
    return None


def _target_nmbm(layout):
    return layout in ("stock", "default")


def _target_ubi(layout, capacity):
    return TARGET_UBI_MIB.get((layout, capacity), 0)


def _target_profile(plan, device, transport, capacity):
    model = getattr(device, "model", "") if device else ""
    return DeviceProfile(
        source="web" if transport == "web" else "ssh",
        layout=plan.target_layout,
        model=model or "CMCC-A10",
        ubi_size=_target_ubi(plan.target_layout, capacity) * 1024 * 1024,
        nmbm=_target_nmbm(plan.target_layout),
    )


def _check_boot_files(boot, blockers):
    try:
        if boot.write_bl2:
            if not os.path.isfile(boot.bl2_path):
                blockers.append(f"缺少 BL2：{boot.bl2_path}")
            elif boot.bl2_sha256 and sha256_file(boot.bl2_path).lower() != boot.bl2_sha256:
                blockers.append(f"BL2 SHA256 不一致：{boot.bl2_path}")
        if not os.path.isfile(boot.fip_path):
            blockers.append(f"缺少 FIP：{boot.fip_path}")
        elif boot.fip_sha256 and sha256_file(boot.fip_path).lower() != boot.fip_sha256:
            blockers.append(f"FIP SHA256 不一致：{boot.fip_path}")
        for p, expect in (
            (boot.bl2_ram_ddr3_path, boot.bl2_ram_ddr3_sha256),
            (boot.bl2_ram_ddr4_path, boot.bl2_ram_ddr4_sha256),
        ):
            if not os.path.isfile(p):
                blockers.append(f"缺少 RAM BL2：{p}")
            elif expect and sha256_file(p).lower() != expect:
                blockers.append(f"RAM BL2 SHA256 不一致：{p}")
    except FlashError as e:
        blockers.append(str(e))


def _custom_system(path, plan, device, capacity, blockers, warnings):
    try:
        info = parse_firmware(path)
        size = os.path.getsize(path)
    except FlashError as e:
        blockers.append(f"自定义系统镜像无法读取：{e}")
        return None
    if info.layout != plan.target_layout:
        blockers.append(
            f"自定义系统布局是 {info.layout}，目标布局是 {plan.target_layout}；"
            "系统必须和布局一致。"
        )
    if info.kind == "openwrt-initramfs":
        blockers.append("自定义系统是 initramfs/recovery，只能 TFTP 临时启动，不能作为永久系统。")
    if info.kind in ("openwrt-factory", "ubi"):
        transport = "web"
    elif info.kind == "openwrt-sysupgrade":
        transport = "ssh"
    elif info.kind == "fit":
        transport = "ssh"
        blockers.append(
            "自定义 FIT/ITB 没有在文件名里声明 sysupgrade，无法确认它是升级镜像还是普通 FIT；"
            "请用带 sysupgrade 字样的镜像，避免走错写入路线。"
        )
    else:
        transport = "unknown"
        blockers.append("自定义系统格式未识别，不能自动决定网页还是 SSH 写入。")
    target = _target_profile(plan, device, transport, capacity)
    rep = check_compatibility(target, info)
    warnings.extend(rep.warnings)
    if rep.level == "red":
        blockers.extend(rep.reasons)
    return SystemSelection(
        label=os.path.basename(path),
        path=path,
        layout=info.layout,
        kind=info.kind,
        role="custom",
        transport=transport,
        official=False,
        size=size,
        version=info.version,
        notes=info.notes,
    )


def _builtin_system(cat, plan, device, capacity, system_entry, blockers, warnings):
    if system_entry is None:
        blockers.append(f"方案 {plan.id} 没有系统条目")
        return None
    if not system_entry.available:
        blockers.append(
            f"{system_entry.label} 没有内置文件：{system_entry.file_hint or system_entry.note}"
        )
        return None
    fw = cat.system_firmware(system_entry)
    if fw is None:
        blockers.append(f"系统条目 {system_entry.id} 引用的内置固件不存在")
        return None
    if fw.layout != plan.target_layout:
        blockers.append(
            f"系统 {fw.label} 的布局是 {fw.layout}，目标布局是 {plan.target_layout}"
        )
    try:
        path = resolve_builtin(fw)
        info = parse_firmware(path)
    except FlashError as e:
        blockers.append(str(e))
        return None
    transport = system_entry.transport
    if transport not in ("web", "ssh"):
        blockers.append(f"系统 {system_entry.label} 的写入方式未知：{transport}")
    target = _target_profile(plan, device, transport, capacity)
    rep = check_compatibility(target, info)
    warnings.extend(rep.warnings)
    if rep.level == "red":
        blockers.extend(rep.reasons)
    return SystemSelection(
        label=system_entry.label,
        path=path,
        layout=fw.layout,
        kind=info.kind,
        role=system_entry.role,
        transport=transport,
        official=system_entry.official,
        size=fw.size,
        version=fw.version,
        firmware_id=fw.id,
        notes=info.notes,
    )


def _builtin_recovery(cat, plan, blockers, warnings):
    """D 首刷用的临时系统：只从 U-Boot 网页载入内存，不写 flash。"""
    if not plan.recovery_firmware_id:
        blockers.append(f"方案 {plan.id} 没有指定 recovery 固件")
        return None
    fw = cat.firmware_by_id(plan.recovery_firmware_id)
    if fw is None:
        blockers.append(f"recovery 固件不存在：{plan.recovery_firmware_id}")
        return None
    try:
        path = resolve_builtin(fw)
        info = parse_firmware(path)
    except FlashError as e:
        blockers.append(f"recovery 固件无法读取：{e}")
        return None
    if fw.layout != plan.target_layout:
        blockers.append(
            f"recovery 布局是 {fw.layout}，目标布局是 {plan.target_layout}"
        )
    if info.kind != "openwrt-initramfs":
        blockers.append(
            f"recovery 不是 initramfs/recovery 镜像（识别为 {info.kind}），不能临时启动"
        )
    warnings.append("D 首刷会先把 recovery 载入内存，再 SSH 清 ubi、sysupgrade；不会把 recovery 写进 flash。")
    return SystemSelection(
        label="官方 ImmortalWrt 24.10.7 · ubootmod · recovery",
        path=path,
        layout=fw.layout,
        kind=info.kind,
        role="web-initramfs",
        transport="web",
        official=True,
        size=fw.size,
        version=fw.version,
        firmware_id=fw.id,
        notes=info.notes,
    )


def build_install_plan(device, mode, plan_id, atf, capacity=None,
                       custom_system_path=None, catalog=None, system_id=None):
    cat = catalog or load_install_catalog()
    plan = cat.plans.get(str(plan_id))
    if plan is None:
        raise FlashError(f"安装清单里没有方案：{plan_id}")
    if mode not in plan.modes:
        raise FlashError(f"方案 {plan.id} 不支持模式 {MODE_LABELS.get(mode, mode)}")
    first = bool(getattr(plan, "first_install", False))

    requested_cap = capacity if capacity in (128, 256) else None
    # D 首刷必须由用户按丝印/实物手选容量；即使当前设备有 ubi，也不拿它
    # 反推，避免“界面没选、计划却自动填了 128/256”的假确认。
    cap = requested_cap if first else _capacity_from_device(device, capacity)
    blockers = []
    warnings = []
    if cap not in (128, 256):
        blockers.append("NAND 容量未确认：先读丝印/备份或手选 128M / 256M。")
        cap = 0
    if first:
        warnings.append(
            "D 首刷不依赖当前布局和 ubi；容量按你手选的 "
            f"{requested_cap or '未确认'}M 生成。必须按 NAND 丝印/实际颗粒核对，"
            "选错 BL2/FIP 会起不来。"
        )
        derived = _capacity_from_device(device, None) if device is not None else None
        if requested_cap and derived in (128, 256) and derived != requested_cap:
            # D 首刷不是“猜错了也能继续”的场景：当前设备的 ubi 已经给出
            # 另一个容量的强证据时，直接把计划判红，不能只 warning。
            blockers.append(
                f"当前设备布局/ubi 更像 {derived}M，但你手选的是 {requested_cap}M；"
                "D 会按手选容量写 BL2/FIP，选错会起不来。"
                "请按 NAND 丝印重新选择容量，或确认真实颗粒后再执行。"
            )
    if (device is not None and device.layout == "stock"
            and getattr(device, "nand_mb", None) is None and cap):
        warnings.append(
            f"stock 布局的 128M/256M ubi 都是 64 MiB，网页无法自动区分；"
            f"当前按手选 {cap}M 生成。刷错容量 FIP 会起不来，必须按丝印/备份核对。"
        )
    if not first and device is not None and device.layout in ("default", "ubootmod"):
        derived = _capacity_from_device(device, None)
        if device.ubi_size and not derived:
            blockers.append(
                f"当前 {device.layout} 布局的 ubi 大小 {device.ubi_size // 1024 // 1024} MiB "
                "不对应已知的 128M/256M 变体；先确认当前分区表，别按猜测选 FIP。"
            )
        if requested_cap and derived and derived != requested_cap:
            blockers.append(
                f"当前 {device.layout} 布局的 ubi 对应 {derived}M，但方案选择 {requested_cap}M；"
                "容量和布局不一致，先按当前 ubi 重选容量。"
            )
        if (device.layout == "ubootmod" and not device.ubi_size
                and requested_cap in (128, 256)):
            warnings.append(
                "U-Boot 网页读不到 ubootmod 的 ubi 大小（spi-nand0:...-(ubi)）；"
                f"当前按手选 {requested_cap}M 继续。C 只写 FIP，但系统镜像必须和实际 NAND 容量一致。"
            )
        elif (device.layout == "default" and not device.ubi_size
                and requested_cap in (128, 256)):
            warnings.append(
                "U-Boot 网页读不到 default 的 ubi 大小（256M 固定 mtdparts 版本没有 /sysinfo 分区表）；"
                f"当前按手选 {requested_cap}M 继续。必须按丝印/备份确认物理 NAND，"
                "否则 128/256 的 FIP 和系统镜像可能选错。"
            )
    if device is None:
        if not first:
            blockers.append("还没有检测当前设备；先做网页/SSH 检测。")
    elif device.layout == "unknown":
        if not first:
            blockers.append("当前布局未知：不能判断是整套安装还是布局转换。")
    if cat.errors:
        blockers.append("安装清单存在无效条目：" + "；".join(cat.errors[:4]))

    boot = cat.boot_for(plan, cap, atf) if cap else None
    if cap and boot is None:
        blockers.append(
            f"方案 {plan.id} 没有 {cap}M / {atf} 的引导组合；"
            "下拉框里会显示可用版本，缺的不会假装能用。"
        )
    if boot:
        _check_boot_files(boot, blockers)
        if plan.target_layout not in boot.layouts:
            blockers.append(
                f"引导 {boot.label} 不支持目标布局 {plan.target_layout}："
                f"它只支持 {', '.join(boot.layouts) or '未声明'}。"
            )

    target_nmbm = _target_nmbm(plan.target_layout)
    target_ubi = _target_ubi(plan.target_layout, cap) if cap else 0
    if cap and not target_ubi:
        blockers.append(f"没有 {plan.target_layout}/{cap}M 的 ubi 容量定义。")

    if device and device.layout not in ("", "unknown") and not first:
        if mode == "boot_only" and device.layout != plan.target_layout:
            blockers.append("只换引导不能跨布局：先把模式改成“布局转换”。")
        if mode == "full" and device.layout != plan.target_layout:
            blockers.append(
                f"当前是 {LAYOUT_LABELS.get(device.layout, device.layout)}，"
                f"目标是 {LAYOUT_LABELS.get(plan.target_layout, plan.target_layout)}；"
                "整套安装不能跨布局，请选“布局转换”。"
            )
        if mode == "layout" and device.layout == plan.target_layout:
            blockers.append(
                f"当前已经是目标布局 {plan.target_layout}，不需要再做布局转换；"
                "要重装请选“整套安装”。"
            )
        if device.nmbm is not None and device.nmbm != target_nmbm:
            if mode != "layout":
                blockers.append(
                    f"NMBM 不一致：当前 {'开' if device.nmbm else '关'}，"
                    f"目标 {'开' if target_nmbm else '关'}；必须走“布局转换”。"
                )
            else:
                warnings.append("NMBM 状态会改变；系统区必须重建，配置会清空。")
        if device.nmbm is None:
            warnings.append("当前 NMBM 状态未确认；写入前会用 /sysinfo 再核对。")

    if plan.id == "C" and not first and device and device.layout != "ubootmod":
        blockers.append(
            "C 方案只适用于本来就有 ubootmod BL2 的设备。"
            "从 stock/default 首次切 ubootmod 请用 D；C 本身不写 BL2，"
            "不要用作者 default BL2 冒充。"
        )
    if boot and not boot.write_bl2 and not first and device and device.layout != "ubootmod":
        blockers.append("这个引导组合不写 BL2；当前设备不是 ubootmod，刷完可能起不来。")

    system = None
    if mode != "boot_only":
        system_entry = cat.system_entry(plan, system_id)
        if custom_system_path:
            system = _custom_system(custom_system_path, plan, device, cap, blockers, warnings)
        else:
            system = _builtin_system(cat, plan, device, cap, system_entry, blockers, warnings)
        if system:
            if system.layout != plan.target_layout:
                blockers.append(
                    f"系统布局 {system.layout} 和目标布局 {plan.target_layout} 不一致"
                )
            if mode in ("full", "layout") and system.transport == "ssh":
                if device is None or device.layout != plan.target_layout:
                    blockers.append(
                        "sysupgrade 只能在已经运行目标系统的设备上执行；"
                        "从别的布局首次安装必须用 factory/UBI。"
                    )
    else:
        warnings.append("只换引导不会重写系统；刷完必须确认现有系统能启动，否则只是半套。")

    recovery_image = None
    if first:
        recovery_image = _builtin_recovery(cat, plan, blockers, warnings)

    # 重复阻断去重，保持顺序
    seen = set()
    blockers = [x for x in blockers if not (x in seen or seen.add(x))]
    seen = set()
    warnings = [x for x in warnings if not (x in seen or seen.add(x))]

    env_updates = {}
    if plan.env_layout and boot and plan.env_layout in boot.layouts:
        env_updates["mtd_layout"] = plan.env_layout

    steps = []
    if plan.modes:
        steps.append(PlanStep(
            "preflight", "预检与确认",
            "核对型号、NAND 容量、当前布局、NMBM、串口与备份确认。",
            "preflight",
        ))
        steps.append(PlanStep(
            "backup", "备份闸门",
            "确认已有 BL2/FIP/系统备份；从 U-Boot 网页无法自动备份时，必须人工确认已有备份。",
            "backup",
        ))
        steps.append(PlanStep(
            "boot", "进入 U-Boot",
            "串口载入 RAM BL2/FIP；如果网页已经在线可跳过串口。",
            "boot", transport="serial/web",
        ))
        if boot:
            parts = []
            if boot.write_bl2:
                parts.append(f"BL2 {os.path.basename(boot.bl2)}")
            parts.append(f"FIP {os.path.basename(boot.fip)}")
            steps.append(PlanStep(
                "write_boot", "写引导",
                " + ".join(parts) + "；每次写前再读 /sysinfo，MD5 校验后写 flash。",
                "write_boot", transport="web",
            ))
        if env_updates:
            steps.append(PlanStep(
                "env", "设置布局环境",
                f"mtd_layout={plan.env_layout}；写 FIP 后、重启前设置，避免用旧 env 启动新 FIP。",
                "env", transport="web",
            ))
        steps.append(PlanStep(
            "reboot", "重启并确认引导",
            "显式 /reboot，等待 U-Boot 网页重新上线；读 /sysinfo 核对目标布局。",
            "reboot", transport="web",
        ))
        if first:
            steps.append(PlanStep(
                "recovery", "载入临时 recovery",
                (f"U-Boot 网页 /upload initramfs → /result，启动 "
                 f"{os.path.basename(recovery_image.path) if recovery_image else 'ubootmod recovery'}；"
                 "只进内存，不写 flash。"),
                "recovery", transport="web",
            ))
            steps.append(PlanStep(
                "erase_ubi", "清空 UBI",
                "SSH 进 recovery，执行 mtd erase ubi；清掉旧布局的系统区和配置。",
                "erase_ubi", transport="ssh",
            ))
        if mode != "boot_only":
            steps.append(PlanStep(
                "system", "写系统",
                (system.label if system else "系统镜像未确定"),
                "system", transport=(system.transport if system else ""),
            ))
        steps.append(PlanStep(
            "verify", "重启验证",
            "重新读 /sysinfo 或 SSH 的 /proc/mtd、release、fw_printenv，核对目标布局与型号。",
            "verify", transport="web/ssh",
        ))

    recovery = (
        "失败时不要反复重刷：保持串口，走 BROM/串口 + TFTP initramfs；"
        "如果 BL2 已写坏，用 BROM 重新载入 RAM BL2。"
    )
    return InstallPlan(
        plan_id=plan.id,
        label=plan.label,
        mode=mode,
        source_layout=(device.layout if device else "unknown"),
        target_layout=plan.target_layout,
        target_nmbm=target_nmbm,
        target_ubi_mib=target_ubi,
        capacity=cap,
        boot=boot,
        system=system,
        recovery_image=recovery_image,
        steps=steps,
        blockers=blockers,
        warnings=warnings,
        note=plan.note,
        env_updates=env_updates,
        recovery=recovery,
        first_install=first,
        ssh_host=(plan.ssh_host if first else ""),
    )


def format_plan(plan):
    lines = [
        f"方案：{plan.label}",
        f"模式：{MODE_LABELS.get(plan.mode, plan.mode)}",
        f"当前布局：{LAYOUT_LABELS.get(plan.source_layout, plan.source_layout)}",
        f"目标：{LAYOUT_LABELS.get(plan.target_layout, plan.target_layout)} / "
        f"NMBM {'开' if plan.target_nmbm else '关'} / ubi {plan.target_ubi_mib or '?'} MiB / "
        f"{plan.capacity or '?'}M",
        "",
        "引导：",
    ]
    if plan.boot:
        lines += [
            f"  {plan.boot.label}",
            f"  ATF：{plan.boot.atf} / U-Boot：{plan.boot.uboot}",
            f"  BL2：{os.path.basename(plan.boot.bl2) if plan.boot.write_bl2 else '保留原机（不写）'}",
            f"  FIP：{os.path.basename(plan.boot.fip)}",
            f"  支持布局：{', '.join(plan.boot.layouts) or '未声明'}",
        ]
    else:
        lines.append("  未解析到可用引导")
    lines += ["", "系统："]
    if plan.system:
        lines += [
            f"  {plan.system.label}",
            f"  布局：{plan.system.layout} / 类型：{plan.system.kind} / 写入：{plan.system.transport}",
            f"  文件：{os.path.basename(plan.system.path)}（{plan.system.size} 字节）",
            f"  来源：{'官方内置' if plan.system.official else '手动/自编'}",
        ]
    elif plan.mode == "boot_only":
        lines.append("  只换引导，不写系统")
    else:
        lines.append("  未解析到可用系统")

    if plan.recovery_image:
        lines += [
            "",
            "首刷恢复：",
            f"  {plan.recovery_image.label}",
            f"  文件：{os.path.basename(plan.recovery_image.path)}"
            f"（{plan.recovery_image.size} 字节）",
            "  用途：只上传到 U-Boot 内存启动，不写 flash；清 ubi 后 sysupgrade。",
        ]
        if plan.ssh_host:
            lines.append(f"  recovery/系统 SSH：{plan.ssh_host}")

    lines += ["", "将写入："]
    if plan.boot:
        if plan.boot.write_bl2:
            lines.append(f"  BL2  {os.path.basename(plan.boot.bl2)}")
        lines.append(f"  FIP  {os.path.basename(plan.boot.fip)}")
    if plan.system:
        lines.append(f"  系统 {os.path.basename(plan.system.path)}")
    if plan.recovery_image:
        lines.append(f"  临时 recovery（RAM） {os.path.basename(plan.recovery_image.path)}")
    if plan.env_updates:
        lines.append("  环境 " + ", ".join(f"{k}={v}" for k, v in plan.env_updates.items()))

    lines += ["", "步骤："]
    for i, step in enumerate(plan.steps, 1):
        lines.append(f"  {i}. {step.title} — {step.detail}")

    lines += ["", f"结论：{'红 — 不能执行' if plan.blockers else '绿 — 可以执行'}"]
    for b in plan.blockers:
        lines.append(f"  ✗ {b}")
    for w in plan.warnings:
        lines.append(f"  ! {w}")
    lines += ["", f"恢复：{plan.recovery}"]
    return "\n".join(lines)
