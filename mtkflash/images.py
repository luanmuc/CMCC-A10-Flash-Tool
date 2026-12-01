# -*- coding: utf-8 -*-
"""固件层：manifest 读取与按 变体 × 容量 × DDR 选片。"""
import hashlib
import json
import os

from .core import FlashError, IMAGE_DIR


def load_manifest(path=None):
    path = path or os.path.join(IMAGE_DIR, "manifest.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def md5_data(data):
    return hashlib.md5(data).hexdigest()


def read_image(path, expect_md5=None):
    """读入镜像并算 MD5；expect_md5 不为空时校验，返回 (data, md5)。"""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        raise FlashError(f"读取镜像失败：{path}\n{e}")
    md5 = md5_data(data)
    if expect_md5 and expect_md5.lower() != md5:
        raise FlashError(
            f"{os.path.basename(path)} 的 MD5 与作者发布不一致：\n"
            f"本地 {md5}\n应为 {expect_md5}\n文件可能下载不完整。"
        )
    return data, md5


def _inside_image_dir(image_dir, name):
    """manifest 里的文件名只能是 images/ 下的相对文件名，防止被手改成 ../ 越界。"""
    if not isinstance(name, str) or not name:
        raise FlashError("manifest 里的镜像文件名无效")
    root = os.path.realpath(image_dir)
    path = os.path.realpath(os.path.join(root, name))
    try:
        inside = os.path.commonpath([root, path])
    except ValueError:
        inside = ""
    if os.path.normcase(inside) != os.path.normcase(root):
        raise FlashError(f"manifest 里的镜像文件越出了 images 目录：{name}")
    return path


def pick_images(manifest, variant_key, model, ddr, image_dir=None):
    """返回 dict：bl2_ram / bl2_flash / fip / write_bl2 / md5 / paths。

    ddr 取值 'ddr3-bga' 或 'ddr4'。
    """
    image_dir = image_dir or IMAGE_DIR
    if not isinstance(manifest, dict):
        manifest = {}
    variants = manifest.get("variants")
    if not isinstance(variants, dict):
        variants = {}
    variant = variants.get(variant_key)
    if not isinstance(variant, dict):
        variant = {}
    entry = variant.get(model)
    if not isinstance(entry, dict):
        raise FlashError(
            f"images/manifest.json 里没有 {variant_key}/{model} 的条目。\n"
            "请先运行构建脚本，或手动放入固件并在 manifest.json 中登记。"
        )

    try:
        ram_map = entry["bl2_ram"]
        ram_name = ram_map[ddr]
        fip_name = entry["fip"]
        write_bl2 = bool(variant.get("write_bl2", True))
        bl2_name = entry.get("bl2_flash") if write_bl2 else None
        if not ram_name or not fip_name or (write_bl2 and not bl2_name):
            raise KeyError("manifest 字段为空")
    except (KeyError, TypeError, IndexError) as e:
        raise FlashError(
            f"images/manifest.json 的 {variant_key}/{model} 条目字段不完整：{e}"
        )

    bl2_ram = _inside_image_dir(image_dir, ram_name)
    fip = _inside_image_dir(image_dir, fip_name)
    bl2_flash = _inside_image_dir(image_dir, bl2_name) if write_bl2 else None

    paths = [bl2_ram, fip] + ([bl2_flash] if bl2_flash else [])
    for p in paths:
        if not os.path.isfile(p):
            raise FlashError(f"缺少固件文件：{p}")

    md5 = entry.get("md5")
    if not isinstance(md5, dict):
        md5 = {}
    return {
        "bl2_ram": bl2_ram,
        "bl2_flash": bl2_flash,
        "fip": fip,
        "write_bl2": write_bl2,
        "md5": {
            bl2_ram: md5.get(f"bl2_ram.{ddr}"),
            fip: md5.get("fip"),
            **({bl2_flash: md5.get("bl2_flash")} if bl2_flash else {}),
        },
    }
