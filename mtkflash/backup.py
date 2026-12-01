# -*- coding: utf-8 -*-
"""备份索引：把一次备份的分区名、mtdN、大小、MD5、文件名记在一起。

只做文件格式与查找，不碰 SSH / 界面；恢复时用索引核对文件，避免拿错分区的 bin。
"""
import glob
import json
import os

from .core import FlashError


def write_index(path, payload):
    """原子写 JSON，避免写到一半断电留下半个索引。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_index(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        raise FlashError(f"读不了备份索引：{path}\n{e}")
    if not isinstance(data, dict) or not isinstance(data.get("partitions"), list):
        raise FlashError(f"备份索引格式不对：{path}")
    for entry in data["partitions"]:
        if not isinstance(entry, dict):
            raise FlashError(f"备份索引里有非对象条目：{path}")
        if not isinstance(entry.get("name"), str) or not isinstance(entry.get("dev"), str):
            raise FlashError(f"备份索引条目的 name/dev 不是字符串：{path}")
        if not entry.get("name") or not entry.get("dev"):
            raise FlashError(f"备份索引条目缺少 name/dev：{path}")
        md5 = entry.get("md5")
        if md5 is not None and not isinstance(md5, str):
            raise FlashError(f"备份索引条目的 md5 不是字符串：{path}")
        size = entry.get("size")
        if size is not None and not isinstance(size, int):
            raise FlashError(f"备份索引条目的 size 不是整数：{path}")
    return data


def find_entry_for_file(file_path):
    """在同一个目录里的 *-index.json 中找这个文件对应的条目。

    返回 (index_path, entry) 或 (None, None)。找不到索引不算错误。
    """
    directory = os.path.dirname(os.path.abspath(file_path))
    base = os.path.basename(file_path)
    for idx_path in sorted(glob.glob(os.path.join(directory, "*-index.json"))):
        try:
            idx = load_index(idx_path)
        except FlashError:
            continue
        for entry in idx["partitions"]:
            if entry.get("file") == base:
                return idx_path, entry
    return None, None


def resolve_entry_file(index_path, entry):
    directory = os.path.dirname(os.path.abspath(index_path))
    name = entry.get("file") or ""
    if not isinstance(name, str) or not name:
        raise FlashError(f"索引里的条目没有合法的 file 字段：{entry}")
    # 索引是本地 JSON，可能被手改/复制；file 只能是索引同目录下的文件名，
    # 不允许 ../、绝对路径或符号链接把读取/上传带到目录外。
    root = os.path.realpath(directory)
    path = os.path.realpath(os.path.join(root, name))
    try:
        inside = os.path.commonpath([root, path])
    except ValueError:
        inside = ""
    if os.path.normcase(inside) != os.path.normcase(root):
        raise FlashError(f"索引里的 file 越出了备份目录：{name}")
    if not os.path.isfile(path):
        raise FlashError(f"索引指向的备份文件不存在：{path}")
    return path
