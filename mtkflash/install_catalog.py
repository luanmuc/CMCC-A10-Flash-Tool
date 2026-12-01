# -*- coding: utf-8 -*-
"""整套安装清单（只读）。

`images/install/manifest.json` 是“方案层”唯一索引：
- bootloaders：BL2/FIP 组合（ATF 版本 × 变体 × 容量）；
- systems：系统镜像引用，文件仍由 `images/firmware/manifest.json` 管理；
- plans：A/B/C/D 预置方案，只引用上面的 id，不复制文件。

这一层只负责“文件是否存在、哈希是否对、引用是否成立”，
不判断当前设备能不能刷；能不能刷由 `install_plan.py` 计算。
"""
from dataclasses import dataclass, field
import hashlib
import json
import os
from typing import Dict, List, Optional

from .core import FlashError, IMAGE_DIR
from .firmware_catalog import (
    FirmwareCatalog, load_catalog as load_firmware_catalog,
)

INSTALL_DIR = os.path.join(IMAGE_DIR, "install")
CATALOG_PATH = os.path.join(INSTALL_DIR, "manifest.json")


@dataclass(frozen=True)
class BootEntry:
    id: str
    label: str
    atf: str
    uboot: str
    variant: str
    capacity: int
    write_bl2: bool
    bl2: str
    fip: str
    bl2_ram_ddr3: str
    bl2_ram_ddr4: str
    bl2_sha256: str
    fip_sha256: str
    bl2_ram_ddr3_sha256: str
    bl2_ram_ddr4_sha256: str
    layouts: tuple
    stock_layout: bool
    source_url: str = ""
    note: str = ""

    @property
    def bl2_path(self):
        return _inside_image_dir(self.bl2) if self.bl2 else ""

    @property
    def fip_path(self):
        return _inside_image_dir(self.fip)

    @property
    def bl2_ram_ddr3_path(self):
        return _inside_image_dir(self.bl2_ram_ddr3)

    @property
    def bl2_ram_ddr4_path(self):
        return _inside_image_dir(self.bl2_ram_ddr4)


@dataclass(frozen=True)
class SystemEntry:
    id: str
    label: str
    firmware_id: str
    layout: str
    role: str
    official: bool
    transport: str
    available: bool = True
    note: str = ""
    file_hint: str = ""


@dataclass(frozen=True)
class PlanEntry:
    id: str
    label: str
    target_layout: str
    boot_variant: str
    boots: Dict[str, Dict[str, str]]
    system_id: str
    modes: tuple
    note: str = ""
    env_layout: str = ""
    requires_serial: bool = True
    first_install: bool = False
    recovery_firmware_id: str = ""
    ssh_host: str = ""
    system_ids: tuple = ()


@dataclass
class InstallCatalog:
    version: int = 1
    note: str = ""
    bootloaders: Dict[str, BootEntry] = field(default_factory=dict)
    systems: Dict[str, SystemEntry] = field(default_factory=dict)
    plans: Dict[str, PlanEntry] = field(default_factory=dict)
    firmware: Optional[FirmwareCatalog] = None
    errors: List[str] = field(default_factory=list)

    def boot_for(self, plan, capacity, atf):
        cap = str(capacity)
        by_atf = plan.boots.get(cap) if isinstance(plan.boots, dict) else None
        if not isinstance(by_atf, dict):
            return None
        boot_id = by_atf.get(str(atf).upper()) or by_atf.get(str(atf))
        if not boot_id:
            return None
        return self.bootloaders.get(str(boot_id))

    def atf_options(self, plan, capacity):
        cap = str(capacity)
        by_atf = plan.boots.get(cap) if isinstance(plan.boots, dict) else None
        if not isinstance(by_atf, dict):
            return []
        return sorted(by_atf.keys(), key=lambda x: {"2025": 0, "SP1": 1, "SP2": 2}.get(x, 9))

    def system_entry(self, plan, system_id=None):
        """返回方案的默认系统，或方案允许的指定系统。

        `system_ids` 是方案内的可选系统白名单；没有配置时退回单一
        `system_id`，保持 A/B/C 的旧行为不变。
        """
        ids = tuple(getattr(plan, "system_ids", ()) or (plan.system_id,))
        selected = str(system_id or plan.system_id)
        if selected not in ids:
            return None
        return self.systems.get(selected)

    def system_entries(self, plan):
        """按清单顺序返回方案可选的系统条目。"""
        ids = tuple(getattr(plan, "system_ids", ()) or (plan.system_id,))
        return [self.systems[i] for i in ids if i in self.systems]

    def firmware_by_id(self, firmware_id):
        if not self.firmware:
            return None
        for entry in self.firmware.images:
            if entry.id == firmware_id:
                return entry
        return None

    def system_firmware(self, system):
        return self.firmware_by_id(system.firmware_id) if system else None


def _inside_image_dir(name):
    if not isinstance(name, str) or not name:
        raise FlashError("安装清单里的镜像文件名无效")
    root = os.path.realpath(IMAGE_DIR)
    path = os.path.realpath(os.path.join(root, name))
    try:
        inside = os.path.commonpath([root, path])
    except ValueError:
        inside = ""
    if os.path.normcase(inside) != os.path.normcase(root):
        raise FlashError(f"安装清单里的文件越出了 images 目录：{name}")
    return path


def sha256_file(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
    except OSError as e:
        raise FlashError(f"读取安装镜像失败：{path}\n{e}")
    return h.hexdigest()


def _check_hash(path, expect, label, errors):
    if not os.path.isfile(path):
        errors.append(f"{label} 文件不存在：{path}")
        return
    actual = sha256_file(path)
    if expect and actual.lower() != str(expect).lower():
        errors.append(f"{label} SHA256 不一致：实际 {actual}，清单 {expect}")


def load_install_catalog(path=None):
    path = path or CATALOG_PATH
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except OSError as e:
        raise FlashError(
            f"读取整套安装清单失败：{path}\n{e}\n"
            "确认压缩包完整解压，且 images/install/manifest.json 存在。"
        )
    except ValueError as e:
        raise FlashError(f"整套安装清单不是有效 JSON：{path}\n{e}")
    if not isinstance(raw, dict):
        raise FlashError("整套安装清单根节点必须是 JSON 对象")

    cat = InstallCatalog(
        version=int(raw.get("schema") or 1),
        note=str(raw.get("note") or ""),
        firmware=load_firmware_catalog(),
    )

    boot_raw = raw.get("bootloaders")
    if not isinstance(boot_raw, dict):
        raise FlashError("整套安装清单缺少 bootloaders 对象")
    boot_ids, boot_labels = set(), set()
    for key, item in boot_raw.items():
        try:
            if not isinstance(item, dict):
                raise ValueError("条目不是对象")
            entry = BootEntry(
                id=str(item.get("id") or key),
                label=str(item.get("label") or key),
                atf=str(item.get("atf") or "").upper(),
                uboot=str(item.get("uboot") or ""),
                variant=str(item.get("variant") or "default"),
                capacity=int(item.get("capacity") or 0),
                write_bl2=bool(item.get("write_bl2", True)),
                bl2=str(item.get("bl2") or ""),
                fip=str(item.get("fip") or ""),
                bl2_ram_ddr3=str(item.get("bl2_ram_ddr3") or ""),
                bl2_ram_ddr4=str(item.get("bl2_ram_ddr4") or ""),
                bl2_sha256=str(item.get("bl2_sha256") or "").lower(),
                fip_sha256=str(item.get("fip_sha256") or "").lower(),
                bl2_ram_ddr3_sha256=str(item.get("bl2_ram_ddr3_sha256") or "").lower(),
                bl2_ram_ddr4_sha256=str(item.get("bl2_ram_ddr4_sha256") or "").lower(),
                layouts=tuple(item.get("layouts") or ()),
                stock_layout=bool(item.get("stock_layout", False)),
                source_url=str(item.get("source_url") or ""),
                note=str(item.get("note") or ""),
            )
            if entry.capacity not in (128, 256):
                raise ValueError("capacity 必须是 128 或 256")
            if entry.id in boot_ids:
                raise ValueError(f"重复的引导 id：{entry.id}")
            if entry.label in boot_labels:
                raise ValueError(f"重复的引导 label：{entry.label}")
            boot_ids.add(entry.id)
            boot_labels.add(entry.label)
            if not entry.fip:
                raise ValueError("缺少 fip")
            if not entry.bl2_ram_ddr3 or not entry.bl2_ram_ddr4:
                raise ValueError("缺少 RAM BL2 路径")
            if entry.write_bl2 and not entry.bl2:
                raise ValueError("write_bl2=true 但缺少 bl2")
            _check_hash(entry.fip_path, entry.fip_sha256, f"{entry.id}/fip", cat.errors)
            if entry.write_bl2:
                _check_hash(entry.bl2_path, entry.bl2_sha256, f"{entry.id}/bl2", cat.errors)
            _check_hash(entry.bl2_ram_ddr3_path, entry.bl2_ram_ddr3_sha256,
                        f"{entry.id}/bl2_ram_ddr3", cat.errors)
            _check_hash(entry.bl2_ram_ddr4_path, entry.bl2_ram_ddr4_sha256,
                        f"{entry.id}/bl2_ram_ddr4", cat.errors)
            cat.bootloaders[entry.id] = entry
        except (TypeError, ValueError, FlashError) as e:
            cat.errors.append(f"引导条目 {key} 无效：{e}")

    sys_raw = raw.get("systems")
    if not isinstance(sys_raw, dict):
        raise FlashError("整套安装清单缺少 systems 对象")
    sys_ids, sys_labels = set(), set()
    for key, item in sys_raw.items():
        try:
            if not isinstance(item, dict):
                raise ValueError("条目不是对象")
            entry = SystemEntry(
                id=str(item.get("id") or key),
                label=str(item.get("label") or key),
                firmware_id=str(item.get("firmware_id") or ""),
                layout=str(item.get("layout") or "unknown"),
                role=str(item.get("role") or "web-factory"),
                official=bool(item.get("official", False)),
                transport=str(item.get("transport") or "web"),
                available=bool(item.get("available", True)),
                note=str(item.get("note") or ""),
                file_hint=str(item.get("file_hint") or ""),
            )
            if entry.id in sys_ids:
                raise ValueError(f"重复的系统 id：{entry.id}")
            if entry.label in sys_labels:
                raise ValueError(f"重复的系统 label：{entry.label}")
            sys_ids.add(entry.id)
            sys_labels.add(entry.label)
            if entry.layout not in ("stock", "default", "ubootmod"):
                raise ValueError(f"未知系统布局：{entry.layout}")
            if entry.transport not in ("web", "ssh"):
                raise ValueError(f"未知系统传输方式：{entry.transport}")
            if entry.role == "web-factory" and entry.transport != "web":
                raise ValueError("web-factory 系统必须走 web")
            if entry.role in ("ssh-sysupgrade", "first-install") and entry.transport != "ssh":
                raise ValueError(f"{entry.role} 系统必须走 ssh")
            fw = cat.firmware_by_id(entry.firmware_id) if entry.firmware_id else None
            if entry.available and entry.firmware_id and not fw:
                cat.errors.append(
                    f"系统条目 {entry.id} 引用不存在的内置固件：{entry.firmware_id}"
                )
            if fw is not None and fw.layout != entry.layout:
                cat.errors.append(
                    f"系统条目 {entry.id} 布局 {entry.layout} 与内置固件 "
                    f"{fw.id} 布局 {fw.layout} 不一致"
                )
            cat.systems[entry.id] = entry
        except (TypeError, ValueError) as e:
            cat.errors.append(f"系统条目 {key} 无效：{e}")

    plan_raw = raw.get("plans")
    if not isinstance(plan_raw, dict):
        raise FlashError("整套安装清单缺少 plans 对象")
    plan_ids, plan_labels = set(), set()
    for key, item in plan_raw.items():
        try:
            if not isinstance(item, dict):
                raise ValueError("条目不是对象")
            entry = PlanEntry(
                id=str(item.get("id") or key),
                label=str(item.get("label") or key),
                target_layout=str(item.get("target_layout") or "unknown"),
                boot_variant=str(item.get("boot_variant") or "default"),
                boots=item.get("boots") if isinstance(item.get("boots"), dict) else {},
                system_id=str(item.get("system_id") or ""),
                modes=tuple(item.get("modes") or ()),
                note=str(item.get("note") or ""),
                env_layout=str(item.get("env_layout") or ""),
                requires_serial=bool(item.get("requires_serial", True)),
                first_install=bool(item.get("first_install", False)),
                recovery_firmware_id=str(item.get("recovery_firmware_id") or ""),
                ssh_host=str(item.get("ssh_host") or ""),
                system_ids=tuple(str(x) for x in (item.get("system_ids") or ())),
            )
            if entry.id in plan_ids:
                raise ValueError(f"重复的方案 id：{entry.id}")
            if entry.label in plan_labels:
                raise ValueError(f"重复的方案 label：{entry.label}")
            plan_ids.add(entry.id)
            plan_labels.add(entry.label)
            if entry.env_layout and entry.env_layout != entry.target_layout:
                cat.errors.append(
                    f"方案 {entry.id} 的 env_layout {entry.env_layout} "
                    f"与目标布局 {entry.target_layout} 不一致"
                )
            if entry.system_id not in cat.systems:
                cat.errors.append(f"方案 {entry.id} 引用不存在的系统：{entry.system_id}")
            else:
                sys_layout = cat.systems[entry.system_id].layout
                if sys_layout != entry.target_layout:
                    cat.errors.append(
                        f"方案 {entry.id} 目标布局 {entry.target_layout} "
                        f"与系统 {entry.system_id} 布局 {sys_layout} 不一致"
                    )
            for sid in entry.system_ids:
                if sid in cat.systems:
                    sys_layout = cat.systems[sid].layout
                    if sys_layout != entry.target_layout:
                        cat.errors.append(
                            f"方案 {entry.id} 可选系统 {sid} 布局 {sys_layout} "
                            f"与目标布局 {entry.target_layout} 不一致"
                        )
                if sid not in cat.systems:
                    cat.errors.append(f"方案 {entry.id} 引用不存在的可选系统：{sid}")
            if entry.system_ids and entry.system_id not in entry.system_ids:
                cat.errors.append(
                    f"方案 {entry.id} 的默认系统 {entry.system_id} 不在 system_ids 中"
                )
            if entry.recovery_firmware_id and cat.firmware_by_id(entry.recovery_firmware_id) is None:
                cat.errors.append(
                    f"方案 {entry.id} 引用不存在的 recovery 固件：{entry.recovery_firmware_id}"
                )
            cat.plans[entry.id] = entry
        except (TypeError, ValueError) as e:
            cat.errors.append(f"方案 {key} 无效：{e}")

    # 每个 plan 的 boot 引用必须存在，且容量/ATF/变体对得上。
    for plan in cat.plans.values():
        for cap, by_atf in plan.boots.items():
            if not isinstance(by_atf, dict):
                cat.errors.append(f"方案 {plan.id} 的 {cap} 引导表不是对象")
                continue
            for atf, boot_id in by_atf.items():
                boot = cat.bootloaders.get(str(boot_id))
                if not boot:
                    cat.errors.append(f"方案 {plan.id} 引用不存在的引导：{boot_id}")
                    continue
                if str(boot.capacity) != str(cap):
                    cat.errors.append(
                        f"方案 {plan.id} 的 {cap} 容量引用了 {boot.capacity} 的引导：{boot.id}"
                    )
                if boot.atf.upper() != str(atf).upper():
                    cat.errors.append(
                        f"方案 {plan.id} 的 {atf} 引用了 {boot.atf} 的引导：{boot.id}"
                    )
                if boot.variant != plan.boot_variant:
                    cat.errors.append(
                        f"方案 {plan.id} 的变体 {plan.boot_variant} 引用了 {boot.variant}：{boot.id}"
                    )
                if plan.target_layout not in boot.layouts:
                    cat.errors.append(
                        f"方案 {plan.id} 目标布局 {plan.target_layout} 不在引导 "
                        f"{boot.id} 的 layouts 中"
                    )

    return cat
