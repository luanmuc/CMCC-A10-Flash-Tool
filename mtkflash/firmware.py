# -*- coding: utf-8 -*-
"""固件镜像解析与兼容性判断（纯函数，不碰串口/SSH/HTTP）。

职责：
- 识别 OpenWrt sysupgrade / factory / initramfs、FIT、UBI、未知镜像
- 从 tar 的 CONTROL / metadata 或 FIT 的 compatible/model 提取设备信息
- 根据当前设备的 mtd 布局、ubi 大小、NMBM 状态给出兼容性结论
- 不负责上传、不负责写 flash，也不替用户做最终决定
"""
from dataclasses import dataclass, field
import json
import os
import re
import struct
import tarfile
from typing import Dict, List, Optional

from .core import FlashError

FDT_MAGIC = 0xD00DFEED
UBI_MAGIC = b"UBI#"

LAYOUT_LABELS = {
    "stock": "原厂 / stock OpenWrt 布局",
    "default": "作者 default（NMBM，固定 ubi）",
    "ubootmod": "ubootmod（FIT + UBI env，去 NMBM）",
    "unknown": "未知布局",
}

KIND_LABELS = {
    "openwrt-sysupgrade": "OpenWrt sysupgrade",
    "openwrt-factory": "OpenWrt factory",
    "openwrt-initramfs": "OpenWrt initramfs（临时启动）",
    "fit": "FIT 镜像",
    "ubi": "UBI 原始镜像",
    "unknown": "未识别镜像",
}


@dataclass
class DeviceProfile:
    source: str = "unknown"       # ssh / web / unknown
    layout: str = "unknown"       # stock / default / ubootmod / unknown
    model: str = ""
    compatible: str = ""
    version: str = ""
    ubi_size: int = 0
    nmbm: Optional[bool] = None
    nand_mb: Optional[int] = None
    parts: List[dict] = field(default_factory=list)
    mtd_layout: str = ""


@dataclass
class FirmwareInfo:
    path: str
    size: int
    kind: str = "unknown"
    layout: str = "unknown"
    device: str = ""
    supported: List[str] = field(default_factory=list)
    version: str = ""
    image_type: str = ""
    model: str = ""
    description: str = ""
    compatible: List[str] = field(default_factory=list)
    metadata: Dict[str, str] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)


@dataclass
class CompatibilityReport:
    level: str = "yellow"          # green / yellow / red
    route: str = "unknown"         # sysupgrade / web / tftp / unknown
    summary: str = ""
    reasons: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _norm(text):
    return (text or "").lower().replace("_", "-").replace(" ", "")


def _contains_a10(tokens):
    for t in tokens or []:
        n = _norm(t)
        if "cmcc" in n and ("a10" in n or "a-10" in n):
            return True
    return False


def _contains_generic_mt7981(tokens):
    for t in tokens or []:
        n = _norm(t)
        if "mediatek" in n and "mt7981" in n:
            return True
    return False


def layout_from_text(text):
    low = (text or "").lower().replace("_", "-")
    if "ubootmod" in low:
        return "ubootmod"
    if "stock" in low:
        return "stock"
    if "default" in low:
        return "default"
    return "unknown"


def layout_from_parts(parts):
    """只按分区表/ubi 大小做保守判断；不确定就返回 unknown。"""
    parts = parts or []
    names = {p.get("name", "").strip().lower() for p in parts}
    if "firmware_backup" in names or "zrsave" in names or "config2" in names:
        return "stock"
    ubi = next((p for p in parts if p.get("name", "").strip().lower() == "ubi"), None)
    if not ubi:
        return "unknown"
    mib = ubi.get("size", 0) / 1024 / 1024
    if 48 <= mib <= 80:
        return "stock"
    if 100 <= mib <= 118:
        return "default"
    if 118 < mib <= 126:
        return "ubootmod"
    if 220 <= mib <= 240:
        return "default"
    if 240 < mib <= 256:
        return "ubootmod"
    return "unknown"


def ubi_size_from_mtdparts(text):
    """从 mtdparts / current_parts 字符串里取 ubi 大小（字节）。"""
    if not text:
        return 0
    m = re.search(r"([0-9]+)\s*([kKmMgG])\s*\(\s*ubi\s*\)", text)
    if not m:
        # 也接受 0x... 形式
        m = re.search(r"0x([0-9a-fA-F]+)\s*\(\s*ubi\s*\)", text)
        return int(m.group(1), 16) if m else 0
    n = int(m.group(1))
    unit = m.group(2).lower()
    return n * {"k": 1024, "m": 1024 * 1024, "g": 1024 * 1024 * 1024}[unit]


def profile_from_parts(parts, model="", compatible="", mtd_layout="",
                       nmbm=None, source="ssh", version=""):
    layout = layout_from_text(mtd_layout)
    if layout == "unknown":
        layout = layout_from_parts(parts)
    ubi = next((p for p in (parts or []) if p.get("name", "").strip().lower() == "ubi"), None)
    if nmbm is None and layout in ("stock", "default"):
        nmbm = True
    if nmbm is None and layout == "ubootmod":
        nmbm = False
    return DeviceProfile(
        source=source,
        layout=layout,
        model=model or "",
        compatible=compatible or "",
        version=version or "",
        ubi_size=(ubi.get("size", 0) if ubi else 0),
        nmbm=nmbm,
        parts=parts or [],
        mtd_layout=mtd_layout or "",
    )


def _read_tar(path):
    fields = {}
    metadata = {}
    names = []
    control_text = ""
    metadata_text = ""
    try:
        with tarfile.open(path, "r:*") as tf:
            members = tf.getmembers()
            names = [m.name for m in members]
            for m in members:
                base = os.path.basename(m.name)
                if not m.isfile():
                    continue
                if base == "CONTROL" and not control_text:
                    f = tf.extractfile(m)
                    if f:
                        control_text = f.read().decode("utf-8", "replace")
                elif base == "metadata.json" and not metadata_text:
                    f = tf.extractfile(m)
                    if f:
                        metadata_text = f.read().decode("utf-8", "replace")
    except (tarfile.TarError, OSError, EOFError, ValueError):
        return fields, metadata, names, control_text, metadata_text

    for line in control_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        fields[k.strip()] = v.strip().strip('"').strip("'")
    if metadata_text:
        try:
            data = json.loads(metadata_text)
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(v, (str, int, float)):
                        metadata[str(k)] = str(v)
                for key in ("supported_devices", "devices"):
                    v = data.get(key)
                    if isinstance(v, list):
                        metadata[key] = " ".join(str(x) for x in v)
        except ValueError:
            pass
    return fields, metadata, names, control_text, metadata_text


def _fdt_align(n):
    return (n + 3) & ~3


def _parse_fdt(data):
    """最小 FDT 解析：取 compatible/model/description 字符串。"""
    if len(data) < 40:
        return {}
    try:
        magic, total, off_struct, off_strings, _, _, _, _, size_strings, size_struct = \
            struct.unpack_from(">10I", data, 0)
    except struct.error:
        return {}
    if magic != FDT_MAGIC or off_struct + size_struct > len(data) or off_strings + size_strings > len(data):
        return {}
    strings = data[off_strings:off_strings + size_strings]
    pos = off_struct
    end = off_struct + size_struct
    props = {}
    while pos + 4 <= end:
        token = struct.unpack_from(">I", data, pos)[0]
        pos += 4
        if token == 1:  # FDT_BEGIN_NODE
            nul = data.find(b"\x00", pos, end)
            if nul < 0:
                break
            pos = _fdt_align(nul + 1)
        elif token == 2:  # FDT_END_NODE
            continue
        elif token == 3:  # FDT_PROP
            if pos + 8 > end:
                break
            length, nameoff = struct.unpack_from(">II", data, pos)
            pos += 8
            if nameoff >= len(strings):
                pos = _fdt_align(pos + length)
                continue
            nend = strings.find(b"\x00", nameoff)
            if nend < 0:
                break
            pname = strings[nameoff:nend].decode("ascii", "replace")
            val = data[pos:pos + length]
            pos = _fdt_align(pos + length)
            if pname in ("compatible", "model", "description", "board", "device"):
                items = [x.decode("utf-8", "replace").strip()
                         for x in val.split(b"\x00") if x.strip()]
                if items:
                    props.setdefault(pname, []).extend(items)
        elif token == 4:  # FDT_NOP
            continue
        elif token == 9:  # FDT_END
            break
        else:
            break
    return props


def _fit_props(data):
    """解析 FIT 中所有可验证的 FDT，而不只扫描文件前 1 MiB。

    24.10.7/25.12.2 的 ubootmod recovery/sysupgrade 里，第一个 FDT 往往只有
    description，真正的 compatible/model 在后面的 DTB；只读前 1 MiB 会把
    型号身份全部丢掉。这里逐个 FDT 解析并合并属性；解析失败的直接跳过。
    """
    merged = {}
    magic = struct.pack(">I", FDT_MAGIC)
    start = 0
    count = 0
    while True:
        pos = data.find(magic, start)
        if pos < 0 or count >= 16:
            break
        count += 1
        props = _parse_fdt(data[pos:])
        for key, values in props.items():
            bucket = merged.setdefault(key, [])
            for value in values:
                if value not in bucket:
                    bucket.append(value)
        start = pos + 4
    return merged


def _infer_kind(path, fields, names):
    name = os.path.basename(path).lower()
    itype = (fields.get("IMAGE_TYPE") or fields.get("IMAGE_TYPE_NAME") or
             fields.get("image_type") or "").lower()
    joined = (name + " " + itype).lower()
    if "initramfs" in joined or "recovery" in joined:
        return "openwrt-initramfs"
    if "factory" in joined:
        return "openwrt-factory"
    if "sysupgrade" in joined:
        return "openwrt-sysupgrade"
    if fields or any("sysupgrade-" in n.lower() for n in names):
        return "openwrt-sysupgrade"
    return "unknown"


def parse_firmware(path):
    if not os.path.isfile(path):
        raise FlashError(f"固件文件不存在：{path}")
    size = os.path.getsize(path)
    if size <= 0:
        raise FlashError("固件文件为空")
    try:
        with open(path, "rb") as f:
            head = f.read(min(size, 1 << 20))
            fit_data = b""
            if head[:4] == struct.pack(">I", FDT_MAGIC):
                # FIT 的第二个 DTB/字符串表可能远超 1 MiB；解析型号必须读全文件。
                f.seek(0)
                fit_data = f.read()
    except OSError as e:
        raise FlashError(f"读取固件失败：{path}\n{e}")

    info = FirmwareInfo(path=path, size=size)

    # UBI 原始镜像
    if head.startswith(UBI_MAGIC) or UBI_MAGIC in head[:4096]:
        info.kind = "ubi"
        info.notes.append("检测到 UBI 魔数；这是原始 UBI，不是 sysupgrade tar。")
        info.layout = layout_from_text(os.path.basename(path))
        return info

    # FIT（.itb）在文件开头
    if head[:4] == struct.pack(">I", FDT_MAGIC):
        props = _fit_props(fit_data or head)
        info.kind = "fit"
        info.compatible = props.get("compatible", [])
        info.description = " ".join(props.get("description", []))
        info.model = (
            " ".join(props.get("model", []))
            or " ".join(props.get("board", []))
            or info.description
        )
        info.device = info.model
        info.layout = layout_from_text(
            " ".join(info.compatible + [info.model, info.description, os.path.basename(path)])
        )
        if not (info.compatible or info.model or info.description):
            info.notes.append("检测到 FIT/FDT，但没有读到 compatible/model/description 设备身份。")
        else:
            info.notes.append("检测到 FIT/FDT；已从 FDT 读取设备身份。")
        base = os.path.basename(path).lower()
        if "initramfs" in base or "recovery" in base:
            info.kind = "openwrt-initramfs"
        elif "sysupgrade" in base:
            info.kind = "openwrt-sysupgrade"
        return info

    # tar（gzip / xz / bzip2 / 未压缩）
    if (head[:2] == b"\x1f\x8b"
            or head[:6] == b"\xfd7zXZ\x00"
            or head[:3] == b"BZh"
            or (len(head) > 262 and head[257:262] == b"ustar")):
        fields, metadata, names, control, metadata_text = _read_tar(path)
        if fields or metadata or control or metadata_text or names:
            merged = dict(fields)
            merged.update(metadata)
            info.metadata = merged
            info.kind = _infer_kind(path, merged, names)
            info.device = (merged.get("DEVICE") or merged.get("DEVICE_MODEL") or
                           merged.get("BOARD") or merged.get("device") or
                           merged.get("board") or "")
            supported = merged.get("SUPPORTED_DEVICES") or merged.get("supported_devices") or ""
            info.supported = [x for x in re.split(r"\s+", supported) if x]
            if info.device:
                info.supported.append(info.device)
            info.version = merged.get("VERSION") or merged.get("DISTRIB_RELEASE") or ""
            info.image_type = merged.get("IMAGE_TYPE") or merged.get("image_type") or ""
            text = " ".join([os.path.basename(path), info.device, info.version,
                             info.image_type] + info.supported)
            info.layout = layout_from_text(text)
            info.notes.append(f"tar 内文件：{', '.join(names[:6])}" +
                              ("……" if len(names) > 6 else ""))
            return info
        info.notes.append("是 tar，但没有找到 CONTROL/metadata.json，无法确认设备。")
        return info

    # 其他格式：只做保守提示
    info.notes.append("未识别文件头（不是 FIT/UBI/tar）；不能自动判断设备与布局。")
    return info


def _image_tokens(image):
    tokens = []
    for s in ([image.device, image.model, image.description]
              + list(image.supported) + list(image.compatible)):
        if s:
            tokens.extend(x for x in re.split(r"\s+", s) if x)
    return tokens


def check_compatibility(device, image):
    if device is None:
        return CompatibilityReport(
            level="yellow", route="unknown",
            summary="还没有检测当前设备",
            reasons=["先检测当前 OpenWrt / U-Boot 环境，再分析固件。"],
        )
    errors = []
    warns = []

    if image.kind == "unknown":
        errors.append("镜像格式未识别：不是 OpenWrt sysupgrade/factory/FIT/UBI，不能自动刷。")

    tokens = _image_tokens(image)
    has_a10 = _contains_a10(tokens)
    has_generic = _contains_generic_mt7981(tokens)
    has_identity = bool(tokens)
    if not has_identity:
        warns.append(
            "镜像没有提供 compatible/model/description 设备身份，无法核对 CMCC-A10 型号；"
            "只能按文件名/布局保守判断。"
        )
    if has_identity and not has_a10:
        if has_generic:
            warns.append("镜像只声明了通用的 mediatek,mt7981，没有明确 CMCC-A10 型号。")
        else:
            errors.append("镜像声明的设备不是 CMCC-A10：" + " / ".join(tokens[:6]))

    if image.layout != "unknown" and device.layout != "unknown" and image.layout != device.layout:
        errors.append(
            f"布局不匹配：镜像是 {LAYOUT_LABELS.get(image.layout, image.layout)}，"
            f"当前设备是 {LAYOUT_LABELS.get(device.layout, device.layout)}。"
        )
    elif image.layout == "unknown":
        warns.append("镜像没有声明 stock/default/ubootmod 布局，无法自动确认 NMBM/ubi 兼容性。")
    elif device.layout == "unknown":
        warns.append("当前设备布局未确认，无法核对镜像布局。")

    if image.layout == "stock" and device.layout in ("default", "ubootmod"):
        errors.append("stock 固件不能刷进 default/ubootmod 布局；NMBM 和 ubi 大小都不同。")
    if image.layout in ("default", "ubootmod") and device.layout == "stock":
        errors.append("default/ubootmod 固件不能刷进 stock 布局；不要只换 FIP/固件。")

    if image.layout in ("stock", "default") and device.nmbm is False:
        errors.append(f"{image.layout} 布局需要 NMBM，但当前设备检测为无 NMBM。")
    if image.layout == "ubootmod" and device.nmbm is True:
        errors.append("ubootmod 固件要求无 NMBM，但当前设备仍启用 NMBM。")
    if image.layout in ("stock", "default", "ubootmod") and device.nmbm is None:
        warns.append("当前设备是否启用 NMBM 未确认，无法完全核对布局；先看 dmesg 的 nmbm 行。")

    if device.ubi_size and image.size > device.ubi_size:
        errors.append(f"镜像 {image.size // 1024} KiB 大于当前 ubi {device.ubi_size // 1024} KiB。")
    elif device.ubi_size and image.size > device.ubi_size * 0.9:
        warns.append("镜像接近 ubi 容量上限；即使压缩后能放下，解压/写入也可能失败。")
    elif not device.ubi_size:
        warns.append("没有读到当前 ubi 分区大小，无法核对镜像是否放得下；先看 /proc/mtd 或 /sysinfo。")

    if image.kind in ("openwrt-factory", "ubi"):
        warns.append("factory/UBI 镜像不是普通 sysupgrade 升级包，不能直接用 sysupgrade 写入。")
    if image.kind == "openwrt-initramfs":
        warns.append("initramfs 只用于 TFTP/内存启动，不是永久固件。")

    if device.source == "ssh":
        if image.kind in ("openwrt-sysupgrade",):
            route = "sysupgrade"
        elif image.kind == "fit" and "sysupgrade" in os.path.basename(image.path).lower():
            route = "sysupgrade"
        elif image.kind == "openwrt-initramfs":
            route = "tftp"
        else:
            # factory/UBI 不能直接 sysupgrade。原实现把它们也标成 tftp，
            # 但 TFTP 窗口只会给出一条引用 initramfs-recovery.itb 的提示命令，
            # 用户手上未必有这个文件；这是一条假路线，改成不自动执行。
            route = "unknown"
            warns.append(
                "factory/UBI 不能直接 sysupgrade；要永久写入需先 TFTP 启动 "
                "initramfs-recovery.itb，再在临时 OpenWrt 里 sysupgrade。本工具未自动准备该 initramfs。"
            )
    elif device.source == "web":
        if image.kind in ("openwrt-sysupgrade", "openwrt-factory", "fit", "ubi"):
            route = "web"
        elif image.kind == "openwrt-initramfs":
            route = "tftp"
        else:
            route = "unknown"
    else:
        route = "unknown"

    if errors:
        return CompatibilityReport(
            level="red", route="unknown", summary="不能安全刷入",
            reasons=errors, warnings=warns,
        )
    if warns:
        return CompatibilityReport(
            level="yellow", route=route, summary="可以尝试，但需要你确认风险",
            reasons=warns,
        )
    return CompatibilityReport(
        level="green", route=route, summary="型号、布局和镜像类型匹配",
        reasons=["设备型号、镜像 metadata、布局与大小检查通过。"],
    )


def format_report(device, image, report):
    lines = []
    if device:
        lines.append("当前环境")
        lines.append(f"  来源：{device.source}")
        lines.append(f"  型号：{device.model or '未知'}")
        lines.append(f"  布局：{LAYOUT_LABELS.get(device.layout, device.layout)}")
        if device.ubi_size:
            lines.append(f"  ubi：{device.ubi_size // 1024 // 1024} MiB")
        if device.version:
            lines.append(f"  系统：{device.version}")
        if device.nmbm is not None:
            lines.append(f"  NMBM：{'是' if device.nmbm else '否'}")
    else:
        lines.append("当前环境：未检测")

    lines.append("")
    if image:
        lines.append("固件")
        lines.append(f"  文件：{os.path.basename(image.path)}")
        lines.append(f"  大小：{image.size // 1024} KiB")
        lines.append(f"  类型：{KIND_LABELS.get(image.kind, image.kind)}")
        lines.append(f"  布局：{LAYOUT_LABELS.get(image.layout, image.layout)}")
        lines.append(f"  设备：{image.device or '未声明'}")
        if image.supported:
            lines.append(f"  支持：{', '.join(image.supported[:8])}")
        if image.version:
            lines.append(f"  版本：{image.version}")
        for note in image.notes:
            lines.append(f"  注：{note}")
    else:
        lines.append("固件：未选择")

    lines.append("")
    lines.append(f"结论：{report.level.upper()} — {report.summary}")
    for reason in report.reasons:
        lines.append(f"  - {reason}")
    for warning in report.warnings:
        lines.append(f"  ! {warning}")
    route_label = {
        "sysupgrade": "OpenWrt 系统内 sysupgrade",
        "web": "U-Boot 网页 /upload firmware",
        "tftp": "TFTP / initramfs 救援",
        "unknown": "不自动执行",
    }.get(report.route, report.route)
    lines.append(f"推荐路线：{route_label}")
    return "\n".join(lines)
