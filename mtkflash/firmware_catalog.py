# -*- coding: utf-8 -*-
"""内置系统固件目录（只读）。

`images/firmware/manifest.json` 是唯一索引：
- 每个条目对应 `images/firmware/` 下的一个官方镜像；
- 载入前校验文件大小与 SHA256，避免压缩包损坏后把坏镜像刷进设备；
- 这里不判断“能不能刷”，兼容性仍由 `firmware.check_compatibility()` 负责。

BL2/FIP 仍走 `images/manifest.json` 和 `images.pick_images()`，两套清单
分开：系统固件不会混进 ② 的引导写入，内置固件也不会被 TFTP 目录自动选中。
"""
from dataclasses import dataclass, field
import hashlib
import json
import os
from typing import Dict, List

from .core import FlashError, IMAGE_DIR

FIRMWARE_DIR = os.path.join(IMAGE_DIR, "firmware")
CATALOG_PATH = os.path.join(FIRMWARE_DIR, "manifest.json")


@dataclass(frozen=True)
class BuiltinFirmware:
    id: str
    label: str
    file: str
    path: str
    layout: str
    kind: str
    role: str
    version: str
    release_date: str
    size: int
    sha256: str
    source_url: str
    note: str = ""
    recommended: bool = False


@dataclass
class FirmwareCatalog:
    distribution: str = ""
    release: str = ""
    release_date: str = ""
    source: str = ""
    note: str = ""
    layouts: Dict[str, dict] = field(default_factory=dict)
    images: List[BuiltinFirmware] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def choices(self):
        return [entry.label for entry in self.images]

    def by_label(self, label):
        for entry in self.images:
            if entry.label == label:
                return entry
        return None

    def by_layout(self, layout):
        return [entry for entry in self.images if entry.layout == layout]

    def recommended_for(self, layout):
        for entry in self.images:
            if entry.layout == layout and entry.recommended:
                return entry
        return None

    def layout_note(self, layout):
        meta = self.layouts.get(layout) or {}
        return str(meta.get("note") or "")

    def layout_available(self, layout):
        meta = self.layouts.get(layout)
        if not isinstance(meta, dict):
            return bool(self.by_layout(layout))
        return bool(meta.get("available", True))


def _inside_firmware_dir(name):
    if not isinstance(name, str) or not name:
        raise FlashError("内置固件清单里的文件名无效")
    root = os.path.realpath(FIRMWARE_DIR)
    path = os.path.realpath(os.path.join(root, name))
    try:
        inside = os.path.commonpath([root, path])
    except ValueError:
        inside = ""
    if os.path.normcase(inside) != os.path.normcase(root):
        raise FlashError(f"内置固件路径越出了 images/firmware：{name}")
    return path


def load_catalog(path=None):
    """读取内置固件索引。文件缺失/JSON 损坏抛 FlashError，由 UI 转成提示。"""
    path = path or CATALOG_PATH
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except OSError as e:
        raise FlashError(
            f"读取内置固件清单失败：{path}\n{e}\n"
            "确认压缩包完整解压，且 images/firmware/manifest.json 存在。"
        )
    except ValueError as e:
        raise FlashError(f"内置固件清单不是有效 JSON：{path}\n{e}")
    if not isinstance(raw, dict):
        raise FlashError("内置固件清单根节点必须是 JSON 对象")

    catalog = FirmwareCatalog(
        distribution=str(raw.get("distribution") or ""),
        release=str(raw.get("release") or ""),
        release_date=str(raw.get("release_date") or ""),
        source=str(raw.get("source") or ""),
        note=str(raw.get("note") or ""),
        layouts=raw.get("layouts") if isinstance(raw.get("layouts"), dict) else {},
    )
    items = raw.get("images")
    if not isinstance(items, list):
        raise FlashError("内置固件清单缺少 images 数组")

    for idx, item in enumerate(items):
        try:
            if not isinstance(item, dict):
                raise ValueError("条目不是对象")
            rel = item.get("file")
            path = _inside_firmware_dir(rel)
            sha = str(item.get("sha256") or "").lower()
            if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                raise ValueError(f"SHA256 无效：{sha!r}")
            size = int(item.get("size") or 0)
            if size <= 0:
                raise ValueError("size 必须大于 0")
            entry = BuiltinFirmware(
                id=str(item.get("id") or f"builtin-{idx}"),
                label=str(item.get("label") or os.path.basename(path)),
                file=str(rel),
                path=path,
                layout=str(item.get("layout") or "unknown"),
                kind=str(item.get("kind") or "unknown"),
                role=str(item.get("role") or "unknown"),
                version=str(item.get("version") or catalog.release),
                release_date=str(item.get("release_date") or catalog.release_date),
                size=size,
                sha256=sha,
                source_url=str(item.get("source_url") or ""),
                note=str(item.get("note") or ""),
                recommended=bool(item.get("recommended", False)),
            )
            catalog.images.append(entry)
        except (TypeError, ValueError, FlashError) as e:
            catalog.errors.append(f"第 {idx + 1} 条内置固件无效：{e}")

    return catalog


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
        raise FlashError(f"读取内置固件失败：{path}\n{e}")
    return h.hexdigest()


def resolve_builtin(entry):
    """校验并返回绝对路径；大小/SHA256 不对直接拒绝，不把坏文件交给解析器。"""
    if not os.path.isfile(entry.path):
        raise FlashError(
            f"内置固件文件缺失：{entry.path}\n"
            "压缩包可能没有完整解压；重新解压整个工具目录后再试。"
        )
    actual_size = os.path.getsize(entry.path)
    if actual_size != entry.size:
        raise FlashError(
            f"内置固件大小不对：{os.path.basename(entry.path)}\n"
            f"实际 {actual_size} 字节，清单登记 {entry.size} 字节。\n"
            "文件可能损坏/被替换；不要继续刷。"
        )
    actual_sha = sha256_file(entry.path)
    if actual_sha.lower() != entry.sha256:
        raise FlashError(
            f"内置固件 SHA256 校验失败：{os.path.basename(entry.path)}\n"
            f"实际 {actual_sha}\n应为 {entry.sha256}\n"
            "文件可能损坏/被替换；不要继续刷。"
        )
    return entry.path


def format_entry(entry):
    """给日志/窗口用的一行摘要。"""
    extra = " · 推荐" if entry.recommended else ""
    return (f"{entry.label}{extra}\n"
            f"  布局：{entry.layout} / 类型：{entry.kind} / 角色：{entry.role}\n"
            f"  大小：{entry.size} 字节 / SHA256：{entry.sha256}\n"
            f"  来源：{entry.source_url or '（清单未登记）'}")
