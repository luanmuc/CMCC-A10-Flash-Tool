# -*- coding: utf-8 -*-
"""传输层：串口 BootROM/BL2、U-Boot HTTP failsafe、SSH。"""
import hashlib
import json
import os
import re
import shlex
import socket
import struct
import time
import urllib.error
import urllib.request
import uuid

from .core import (
    BROM_HANDSHAKE, BROM_LOAD_ADDR, BL2_HS_REQ, BL2_HS_RESP, UA, FlashError,
)

MTD_LINE_RE = re.compile(r'^(mtd\d+):\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+"([^"]+)"', re.M)


class SerialLink:
    def __init__(self, port, progress, cancel_check=None):
        self.p = port
        self.progress = progress
        self.cancel_check = cancel_check

    def _check_cancel(self):
        if self.cancel_check:
            self.cancel_check()

    def _read_exact(self, n, timeout):
        buf = bytearray()
        deadline = time.time() + timeout
        while len(buf) < n and time.time() < deadline:
            self._check_cancel()
            chunk = self.p.read(n - len(buf))
            if chunk:
                buf.extend(chunk)
        if len(buf) != n:
            raise FlashError(f"串口读取超时（需要 {n} 字节，收到 {len(buf)}）")
        return bytes(buf)

    def echo(self, data, timeout=3.0):
        self._check_cancel()
        self.p.write(data)
        self.p.flush()
        got = self._read_exact(len(data), timeout)
        if got != data:
            raise FlashError(f"串口回显不一致：发送 {data.hex()} 收到 {got.hex()}")

    def read_be16(self, timeout=3.0):
        return struct.unpack(">H", self._read_exact(2, timeout))[0]

    def read_be32(self, timeout=3.0):
        return struct.unpack(">I", self._read_exact(4, timeout))[0]

    # ---- BROM ----
    def brom_handshake(self, timeout=180):
        self.progress("等待 BootROM 握手……请给路由器重新上电（或按复位）", None)
        self.p.timeout = 0.01
        try:
            self.p.reset_input_buffer()
        except Exception:
            pass
        start = time.time()
        i = 0
        while i < len(BROM_HANDSHAKE):
            self._check_cancel()
            if time.time() - start > timeout:
                raise FlashError("BootROM 握手超时：请检查 TX/RX/GND 接线、串口是否选对、是否重新上电")
            self.p.write(bytes([BROM_HANDSHAKE[i]]))
            self.p.flush()
            rx = self.p.read(1)
            if rx and BROM_HANDSHAKE[i] == ((~rx[0]) & 0xFF):
                i += 1
            elif rx:
                i = 0
        time.sleep(0.2)
        self.p.reset_input_buffer()
        self.p.timeout = 2.0
        self.progress("BootROM 握手成功", 5)

    def brom_get_chip_info(self):
        self.echo(b"\xfd")
        hw_code = self.read_be16()
        ret = self.read_be16()
        if ret:
            raise FlashError(f"读取 HW code 失败：{ret:#x}")

        self.echo(b"\xfc")
        sub = self.read_be16()
        hw_ver = self.read_be16()
        sw_ver = self.read_be16()
        ret = self.read_be16()
        if ret:
            raise FlashError(f"读取 HW dict 失败：{ret:#x}")

        self.echo(b"\xd8")
        cfg = self.read_be32()
        ret = self.read_be16()
        if ret:
            raise FlashError(f"读取 Target config 失败：{ret:#x}")

        secure_boot = bool(cfg & 1)
        serial_auth = bool(cfg & 2)
        da_auth = bool(cfg & 4)
        self.progress(
            f"芯片 HW code=0x{hw_code:04x} sub=0x{sub:04x} hw=0x{hw_ver:04x} sw=0x{sw_ver:04x}",
            8,
        )
        if secure_boot:
            raise FlashError("设备开启了 Secure Boot，本工具无法加载未签名 BL2")
        if serial_auth or da_auth:
            raise FlashError("设备开启了串口/DA 授权校验，无法使用 UART 下载")
        return hw_code

    def brom_set_baud(self, baud):
        self.echo(b"\xdc")
        self.echo(struct.pack(">I", baud))
        ret = self.read_be16()
        if ret == 0:
            self.p.baudrate = baud
            time.sleep(0.05)
            try:
                self.p.reset_input_buffer()
            except Exception:
                pass
            return True
        if ret == 0x1D1D:
            raise FlashError(f"BootROM 不支持 {baud} 波特率")
        raise FlashError(f"设置波特率失败：{ret:#x}")

    def brom_send_da(self, payload):
        addr = BROM_LOAD_ADDR
        self.echo(b"\xd7")
        self.echo(struct.pack(">I", addr))
        self.echo(struct.pack(">I", len(payload)))
        self.echo(struct.pack(">I", 0))
        ret = self.read_be16()
        if ret:
            raise FlashError(f"send_da 命令失败：{ret:#x}")

        total = len(payload)
        if total <= 0:
            raise FlashError("BL2 文件为空，不能发送")
        chunk = 4096
        sent = 0
        while sent < total:
            self._check_cancel()
            self.p.write(payload[sent:sent + chunk])
            sent += chunk
            pct = 10 + int(20 * min(sent, total) / total)
            if sent % (chunk * 8) == 0 or sent >= total:
                self.progress(f"发送 BL2 到 0x{addr:x}…… {min(sent, total)}/{total}", pct)
        self.p.flush()
        while getattr(self.p, "out_waiting", 0):
            time.sleep(0.05)
        checksum = self.read_be16(timeout=10)
        ret = self.read_be16()
        if ret:
            raise FlashError(f"send_da 数据被拒绝：{ret:#x}")
        self.progress(f"BL2 发送完成，校验和 0x{checksum:04x}", 30)

    def brom_jump64(self):
        self.echo(b"\xde")
        self.echo(struct.pack(">I", BROM_LOAD_ADDR))
        self.echo(b"\x01")
        ret = self.read_be16()
        if ret:
            raise FlashError(f"jump_da64 失败：{ret:#x}")
        self.echo(b"\x64")
        ret = self.read_be16()
        if ret:
            raise FlashError(f"jump_da64 magic 失败：{ret:#x}")
        self.progress("已跳转到 BL2，等待 BL2 启动……", 32)

    def wait_for_text(self, needle, timeout=30):
        self.p.timeout = 0.5
        deadline = time.time() + timeout
        buf = ""
        while time.time() < deadline:
            self._check_cancel()
            chunk = self.p.read(256)
            if chunk:
                text = chunk.decode("utf-8", "replace")
                buf += text
                for line in text.replace("\r", "\n").split("\n"):
                    if line.strip():
                        self.progress("  " + line.strip(), None)
                if needle in buf:
                    break
        self.last_text = buf
        return needle in buf

    # ---- BL2 UART download ----
    def bl2_handshake(self, timeout=30):
        self.p.timeout = 0.5
        deadline = time.time() + timeout
        i = 0
        while i < 4:
            self._check_cancel()
            if time.time() > deadline:
                raise FlashError("BL2 握手超时（没等到 \"Starting UART download handshake\"）")
            self.p.write(bytes([BL2_HS_REQ[i]]))
            self.p.flush()
            rx = self.p.read(1)
            if rx and rx[0] == BL2_HS_RESP[i]:
                i += 1
            elif rx:
                # BL2 的 handshake 收到错误字节会从头开始；主机也必须同步
                # 重置，否则发错一位后会一直等不到 4 字节响应。
                i = 0
        time.sleep(0.2)
        self.p.reset_input_buffer()
        self.p.timeout = 3.0
        self.progress("BL2 UART 下载握手成功", 38)

    def bl2_version(self):
        self.echo(b"\x01")
        return self._read_exact(1, 3.0)[0]

    def bl2_set_baud(self, baud):
        self.echo(b"\x02")
        self.echo(struct.pack(">I", baud))
        self.p.baudrate = baud
        time.sleep(0.05)
        try:
            self.p.reset_input_buffer()
        except Exception:
            pass

    @staticmethod
    def fip_checksum(data):
        csum = 0
        p = 0
        while len(data) - p > 1:
            csum += struct.unpack(">H", data[p:p + 2])[0]
            p += 2
        if len(data) != p:
            csum += data[-1] << 8
        while csum >> 16:
            csum = ((csum >> 16) & 0xFFFF) + (csum & 0xFFFF)
        return csum & 0xFFFF

    def bl2_send_fip_packet(self, idx, packet):
        self._check_cancel()
        self.echo(struct.pack(">I", idx))
        self.echo(struct.pack(">H", len(packet)))
        csum = self.fip_checksum(packet)
        self.echo(struct.pack(">H", csum))
        self.p.write(packet)
        self.p.flush()
        while getattr(self.p, "out_waiting", 0):
            time.sleep(0.02)
        got_idx = self.read_be32(timeout=10)
        got_csum = self.read_be16(timeout=10)
        if got_idx != idx:
            self.progress(f"BL2 返回序号 {got_idx} != {idx}，重发……", None)
            return False
        if got_csum != csum:
            self.progress(f"BL2 校验和 {got_csum:#x} != {csum:#x}，重发……", None)
            return False
        return True

    def bl2_go(self):
        """DLCMD_GO：BL2 收完 FIP 后仍在命令循环里，必须发 0x04 才会真正启动。"""
        self._check_cancel()
        self.echo(b"\x04")
        self.progress("已通知 BL2 启动", 44)

    def bl2_send_fip(self, fip):
        self.p.timeout = 5.0
        self.echo(b"\x03")
        total = len(fip)
        if total <= 0:
            raise FlashError("FIP 文件为空，不能发送")
        self.echo(struct.pack(">I", total))
        idx = 0
        pkt_len = 128
        p = 0
        # 按剩余长度取 min()，不能先 while 再补一发空包：
        # FIP 大小恰好是 pkt_len 的整数倍时，原实现会多发一个 0 字节包，
        # BL2 的 receive_data() 在收满后立即退出，主机等 ACK 会超时。
        while p < total:
            self._check_cancel()
            n = min(pkt_len, total - p)
            attempts = 0
            while not self.bl2_send_fip_packet(idx, fip[p:p + n]):
                attempts += 1
                self._check_cancel()
                if attempts >= 8:
                    raise FlashError(
                        f"FIP 第 {idx} 包连续 8 次校验失败，已停止；检查串口线/降低波特率后重试"
                    )
            idx += 1
            p += n
            if pkt_len < 32768:
                pkt_len *= 2
            elif pkt_len < 65536 - 1024:
                pkt_len += 1024
            pct = 42 + int(46 * p / total)
            self.progress(f"传输 FIP…… {p}/{total}", pct)
        self.progress(f"FIP 传输完成（{total} 字节）", 90)



def read_flash_md5(target, size, host="192.168.1.1", timeout=60, cancel_check=None):
    """通过作者 U-Boot 的 /flash/read 回读 mtd 分区，返回 (md5, 状态)。

    状态：
      - "ok"：完整回读并算出 MD5
      - "no-endpoint"：U-Boot 没有 /flash/read（未开启 Flash Editor）
    读回长度与请求不一致、HTTP 失败、JSON 失败都抛 FlashError。
    分块 256 KiB，避免一次性 hex 撑爆 U-Boot 堆。
    """
    if not isinstance(size, int) or size <= 0:
        raise FlashError(f"回读长度无效：{size}")
    chunk = 256 * 1024
    total = (size + chunk - 1) // chunk
    h = hashlib.md5()
    for i in range(total):
        if cancel_check:
            cancel_check()
        code, body = http_post_form(
            f"http://{host}/flash/read",
            {
                "storage": "mtd",
                "target": target,
                "start": "0x0",
                "end": hex(size),
                "chunk": str(i),
            },
            timeout=timeout,
        )
        if code == 404:
            return None, "no-endpoint"
        text = body.decode("utf-8", "replace").strip()
        if code != 200:
            raise FlashError(f"回读 {target} 失败：HTTP {code} {text[:200]}")
        try:
            payload = json.loads(text)
        except ValueError as e:
            raise FlashError(f"回读 {target} 返回不是 JSON：{e}：{text[:200]}")
        if not isinstance(payload, dict) or not payload.get("ok"):
            raise FlashError(f"回读 {target} 失败：{text[:300]}")
        hexdata = payload.get("data") or ""
        try:
            raw = bytes.fromhex(str(hexdata))
        except ValueError as e:
            raise FlashError(f"回读 {target} 的 hex 数据无效：{e}")
        expected = min(chunk, size - i * chunk)
        if len(raw) != expected:
            raise FlashError(
                f"回读 {target} 第 {i} 块长度不一致：设备 {len(raw)}，期望 {expected}"
            )
        h.update(raw)
    return h.hexdigest(), "ok"


def read_web_env(name, host="192.168.1.1", timeout=10):
    """读作者 U-Boot /env/list，返回变量值；读不到返回 None。"""
    code, body = http_request(f"http://{host}/env/list", timeout=timeout)
    if code != 200:
        return None
    for line in body.decode("utf-8", "replace").splitlines():
        if line.startswith(str(name) + "="):
            return line.split("=", 1)[1]
    return None

def http_request(url, method="GET", data=None, headers=None, timeout=20):
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", UA)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    # 局域网设备直连，显式绕过系统代理/VPN 的 HTTP 代理设置
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        raise FlashError(f"HTTP 请求失败：{e}")


def _multipart_text(value):
    """表单字段/文件名只允许单行文本，避免破坏 multipart 头。"""
    return str(value).replace("\r", " ").replace("\n", " ").replace('"', "'")


def http_post_multipart(url, field, filename, payload, timeout=180, extra_fields=None):
    boundary = "----MTKFlash" + uuid.uuid4().hex
    body = bytearray()
    for k, v in (extra_fields or {}).items():
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="{_multipart_text(k)}"\r\n\r\n'.encode()
        body += str(v).encode()
        body += b"\r\n"
    body += f"--{boundary}\r\n".encode()
    body += (f'Content-Disposition: form-data; name="{_multipart_text(field)}"; '
              f'filename="{_multipart_text(filename)}"\r\n').encode()
    body += b"Content-Type: application/octet-stream\r\n\r\n"
    body += payload
    body += f"\r\n--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    return http_request(url, "POST", bytes(body), headers, timeout)


def http_post_empty(url, timeout=20):
    """POST 空 body。

    urllib 在 data=b"" 时会自动加
    Content-Type: application/x-www-form-urlencoded；作者 U-Boot 的
    httpd 对 POST 只要看到 Content-Type 就要求 multipart boundary，
    于是 /result 会先返回 400，result_handler 根本不会执行。
    这里必须用 data=None，并显式带 Content-Length: 0。
    """
    return http_request(
        url, "POST", None, {"Content-Length": "0"}, timeout=timeout,
    )


def post_result(host="192.168.1.1", timeout=300):
    """触发 U-Boot 执行已上传镜像的 /result。"""
    return http_post_empty(f"http://{host}/result", timeout=timeout)


def http_post_form(url, fields, timeout=20):
    boundary = "----MTKFlash" + uuid.uuid4().hex
    body = bytearray()
    for k, v in fields.items():
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="{_multipart_text(k)}"\r\n\r\n'.encode()
        body += str(v).encode()
        body += b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    return http_request(url, "POST", bytes(body), headers, timeout)

def wait_http_ready(timeout=90, cancel_check=None, host="192.168.1.1"):
    """轮询 U-Boot failsafe 的 /version，直到 200 或超时。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        if cancel_check:
            cancel_check()
        try:
            code, body = http_request(f"http://{host}/version", timeout=3)
            if code == 200:
                return body.decode("utf-8", "replace").strip()
            # 老一些的 failsafe 没有 /version；/sysinfo 能返回 200 也说明
            # U-Boot 网页已经在监听，不要仅因缺这个端点就判定没起来。
            code2, _ = http_request(f"http://{host}/sysinfo", timeout=3)
            if code2 == 200:
                return "U-Boot failsafe（无 /version）"
        except Exception as e:
            last = e
        time.sleep(1)
    raise FlashError(
        f"连不上 {host}。请确认：\n"
        "1) 网线接在路由器的 LAN 口\n"
        "2) 电脑网卡设置为自动获取 IP（DHCP）\n"
        f"最后错误：{last or '两个端点都没有返回 HTTP 200'}"
    )


def wait_http_down(timeout=20, cancel_check=None, host="192.168.1.1"):
    """等 U-Boot 网页真正断开，避免 /reboot 后立刻抓到旧网页又继续写系统。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cancel_check:
            cancel_check()
        try:
            code, _ = http_request(f"http://{host}/version", timeout=2)
            if code == 200:
                time.sleep(0.5)
                continue
            code2, _ = http_request(f"http://{host}/sysinfo", timeout=2)
            if code2 == 200:
                time.sleep(0.5)
                continue
            return True
        except Exception:
            # 连接拒绝/超时/重置都说明网页已经不在监听。
            return True
    raise FlashError(
        f"{timeout} 秒内 U-Boot 网页一直没有断开：重启请求可能没执行。\n"
        "先看串口/电源，不要继续写系统。"
    )


def detect_nand_from_mtd_list(log=None, host="192.168.1.1"):
    """用 U-Boot 网页终端执行 mtd list，按分区结束地址判 128/256 MiB。"""
    try:
        http_post_form(f"http://{host}/console/exec", {"cmd": "mtd list"}, timeout=15)
        code, body = http_post_form(f"http://{host}/console/poll", {}, timeout=10)
        text = json.loads(body.decode("utf-8", "replace")).get("data", "")
    except Exception as e:
        if log:
            log(f"mtd list 检测失败：{e}\n")
        return None

    if not isinstance(text, str):
        text = "" if text is None else str(text)
    ends = [int(m.group(2), 16) for m in re.finditer(
        r"0x([0-9a-fA-F]{8,16})-0x([0-9a-fA-F]{8,16})", text)]
    if not ends:
        return None
    top = max(ends)
    if 100 * 1024 * 1024 <= top <= 200 * 1024 * 1024:
        return 128
    if 200 * 1024 * 1024 < top <= 300 * 1024 * 1024:
        return 256
    return None


def select_part(parts, text, names):
    """按界面下拉文本（mtdN / 名字）选分区；文本为空时按名字兜底。"""
    text = (text or "").strip()
    m = re.match(r"(mtd\d+)", text)
    if m:
        for p in parts or []:
            if p["dev"] == m.group(1):
                return p
    return find_part(parts or [], names)


def parse_mtd_table(text):
    parts = []
    offset = 0
    for m in MTD_LINE_RE.finditer(text):
        size = int(m.group(2), 16)
        parts.append({
            "dev": m.group(1),
            "size": size,
            "erase": int(m.group(3), 16),
            "name": m.group(4),
            "offset": offset,
        })
        offset += size
    return parts, offset


def find_part(parts, names):
    wanted = {n.lower() for n in names}
    for p in parts:
        if p["name"].strip().lower() in wanted:
            return p
    return None


def detect_layout_hint(parts):
    """按 ubi 分区大小给 default/ubootmod 一个提示，不替用户做决定。

    default 固定 ubi：128M→114688k(112MiB)，256M→235520k(230MiB)。
    ubootmod 用剩余空间：128M 约 122MiB，256M 约 250MiB。
    返回 (layout_key 或 None, 说明)。
    """
    ubi = find_part(parts or [], ["ubi"])
    if not ubi:
        return None, "没有 ubi 分区，无法按分区大小判断"
    mib = ubi["size"] / 1024 / 1024
    if 100 <= mib <= 118:
        return "default", f"ubi {mib:.1f} MiB，接近 default 固定 112 MiB"
    if 118 < mib <= 126:
        return "ubootmod", f"ubi {mib:.1f} MiB，接近 ubootmod 剩余空间"
    if 220 <= mib <= 240:
        return "default", f"ubi {mib:.1f} MiB，接近 default 固定 230 MiB"
    if 240 < mib <= 256:
        return "ubootmod", f"ubi {mib:.1f} MiB，接近 ubootmod 剩余空间"
    return None, f"ubi {mib:.1f} MiB，不在已知 default/ubootmod 范围"


def part_label(p):
    return f"{p['dev']} / {p['name']} ({p['size'] // 1024} KiB)"


# Linux MTD 的 flags 位：0x400 = MTD_WRITEABLE。OpenWrt 的 BL2/FIP 在 DTS 里
# 常标成 read-only，必须先用 kmod-mtd-rw 解锁，否则 mtd write 会 Permission denied。
MTD_WRITEABLE = 0x400


def mtd_part_writable(s, part):
    """读 /sys/class/mtd/mtdN/flags；True/False，读不到返回 None（不阻止尝试）。"""
    rc, out, _ = s.run(f"cat /sys/class/mtd/{part['dev']}/flags 2>/dev/null")
    if rc != 0:
        return None
    raw = out.strip().splitlines()[0].strip() if out.strip() else ""
    if not raw:
        return None
    try:
        flags = int(raw, 16)
    except ValueError:
        return None
    return bool(flags & MTD_WRITEABLE)


def ensure_parts_writable(s, parts):
    """写 BL2/FIP/恢复分区前检查只读标志，避免 mtd write 直接撞 Permission denied。"""
    rc, _, _ = s.run("command -v mtd 2>/dev/null")
    if rc != 0:
        raise FlashError(
            "系统里没有 mtd 命令，无法执行 mtd write。\n"
            "先在 OpenWrt 安装 mtd（通常 busybox/内置），或用 ①/② 网页救援页刷写。"
        )
    ro = []
    for p in parts or []:
        if p and mtd_part_writable(s, p) is False:
            ro.append(p)
    if ro:
        names = "、".join(f"{p['name']}({p['dev']})" for p in ro)
        raise FlashError(
            f"以下分区在 OpenWrt DTS 里是 read-only：{names}\n"
            "这不是 SSH 密码/权限问题，是 MTD 写保护。\n"
            "先点“解锁 MTD 只读（mtd-rw）”，或手动执行：\n"
            "  apk add kmod-mtd-rw    （或 opkg install kmod-mtd-rw）\n"
            "  insmod mtd-rw i_want_a_brick=1\n"
            "解锁只到下次重启；装不上模块就只能走 ①/② 或 TFTP。"
        )


def _mtd_rw_loaded(s):
    rc, out, _ = s.run("grep -q '^mtd_rw ' /proc/modules && echo yes || echo no")
    return out.strip() == "yes"


def _find_mtd_rw_module(s):
    rc, out, _ = s.run(
        "find /lib/modules/$(uname -r) -name 'mtd-rw.ko*' 2>/dev/null | head -n 1"
    )
    return out.strip().splitlines()[0] if out.strip() else ""


def unlock_mtd_write(s, parts=None, log=None):
    """在运行中的 OpenWrt 上加载 kmod-mtd-rw，解除 BL2/FIP 的只读。

    只改内核模块状态，不写闪存；重启后失效。需要 root、mtd 命令，
    以及设备能联网安装 kmod-mtd-rw（或模块已经存在）。
    """
    def emit(msg):
        if log:
            log(msg + "\n")

    rc, out, _ = s.run("id -u")
    if rc != 0 or out.strip() != "0":
        raise FlashError("当前 SSH 不是 root，OpenWrt 下需要 root 才能 mtd write / insmod。")
    rc, out, _ = s.run("command -v mtd")
    if rc != 0:
        raise FlashError("系统里没有 mtd 命令，无法从 OpenWrt 内写分区。")

    if _mtd_rw_loaded(s):
        emit("mtd_rw 模块已加载")
    else:
        mod = _find_mtd_rw_module(s)
        if not mod:
            emit("没有找到 mtd-rw.ko，尝试联网安装 kmod-mtd-rw ……")
            rc, out, err = s.run(
                "if command -v apk >/dev/null 2>&1; then apk update && apk add kmod-mtd-rw; "
                "elif command -v opkg >/dev/null 2>&1; then opkg update && opkg install kmod-mtd-rw; "
                "else echo 'no apk/opkg'; exit 1; fi",
                timeout=300,
            )
            emit((out + err).strip()[-800:])
            mod = _find_mtd_rw_module(s)
        if mod:
            emit(f"加载模块：{mod}")
            rc, out, err = s.run(f"insmod {mod} i_want_a_brick=1 2>&1", timeout=30)
            emit((out + err).strip())
            if rc != 0 and "File exists" not in (out + err):
                raise FlashError(f"insmod mtd-rw 失败：{(out + err).strip()[:300]}")
        else:
            # 有些系统没有模块文件但模块已内建/可由 insmod 按名字找到
            rc, out, err = s.run("insmod mtd-rw i_want_a_brick=1 2>&1", timeout=30)
            emit((out + err).strip())
            if rc != 0 and "File exists" not in (out + err):
                raise FlashError(
                    "设备上没有 kmod-mtd-rw，且联网安装失败。\n"
                    "先在 OpenWrt 里装 kmod-mtd-rw，或改走 ①/② / TFTP。"
                )
        if not _mtd_rw_loaded(s):
            raise FlashError(
                "mtd-rw 没有成功加载。检查内核版本与 kmod-mtd-rw 是否匹配；"
                "装不上就只能走 ①/② 或 TFTP。"
            )

    if parts:
        ro = [p for p in parts if p and mtd_part_writable(s, p) is False]
        if ro:
            names = "、".join(f"{p['name']}({p['dev']})" for p in ro)
            raise FlashError(
                f"mtd-rw 已加载，但 {names} 的 MTD_WRITEABLE 仍没置位。\n"
                "可能内核/分区表不接受这个模块；不要继续写，改走 ①/② 或 TFTP。"
            )
    emit("MTD 写保护已解除（重启后失效）")


class SshSession:
    def __init__(self, host, port, user, password):
        try:
            import paramiko
        except ImportError:
            raise FlashError("未安装 paramiko，请先执行：pip install paramiko")
        self.cli = paramiko.SSHClient()
        self.host_key_note = ""
        known_hosts = os.path.expanduser("~/.mtkflash/known_hosts")
        try:
            os.makedirs(os.path.dirname(known_hosts), mode=0o700, exist_ok=True)
            if os.path.isfile(known_hosts):
                self.cli.load_host_keys(known_hosts)
        except OSError as e:
            raise FlashError(f"读取 SSH known_hosts 失败：{e}") from e

        class _TofuPolicy(paramiko.MissingHostKeyPolicy):
            """首次连接保存主机密钥，之后必须完全匹配；不静默接受变化。"""

            def missing_host_key(inner_self, client, hostname, key):
                client.get_host_keys().add(hostname, key.get_name(), key)
                try:
                    with open(known_hosts, "a", encoding="utf-8") as f:
                        f.write(f"{hostname} {key.get_name()} {key.get_base64()}\n")
                    try:
                        os.chmod(known_hosts, 0o600)
                    except OSError:
                        pass
                except OSError as e:
                    raise FlashError(
                        f"首次连接无法保存 SSH 主机密钥：{e}；"
                        "为避免无法校验主机身份，已拒绝连接。"
                    ) from e

        self.cli.set_missing_host_key_policy(_TofuPolicy())
        try:
            self.cli.connect(
                host, port=port, username=user, password=password,
                timeout=12, banner_timeout=20, auth_timeout=20,
                look_for_keys=False, allow_agent=False,
            )
        except Exception as e:
            raise FlashError(f"SSH 连接失败：{e}")

    def run(self, cmd, timeout=60):
        try:
            _, out, err = self.cli.exec_command(cmd, timeout=timeout)
            text = out.read().decode("utf-8", "replace")
            etext = err.read().decode("utf-8", "replace")
            rc = out.channel.recv_exit_status()
        except Exception as e:
            raise FlashError(f"执行命令失败：{cmd}（{e}）")
        return rc, text, etext

    def put(self, local, remote):
        # 不用 SFTP：OpenWrt 的 dropbear 不一定带 sftp-server，直接走 cat 更稳
        try:
            with open(local, "rb") as f:
                payload = f.read()
            stdin, out, err = self.cli.exec_command(
                f"cat > {shlex.quote(remote)}", timeout=180
            )
            stdin.write(payload)
            stdin.flush()
            stdin.channel.shutdown_write()
            rc = out.channel.recv_exit_status()
            etext = err.read().decode("utf-8", "replace")
        except Exception as e:
            raise FlashError(f"上传 {local} 失败：{e}")
        if rc != 0:
            raise FlashError(f"上传 {local} 失败：{etext.strip()[:200]}")

    def get_bytes(self, cmd, timeout=300, cancel_check=None):
        """按块读命令输出，允许用户中止大分区备份，避免只能等整块读完。"""
        try:
            _, out, err = self.cli.exec_command(cmd, timeout=timeout)
            chan = out.channel
            chan.settimeout(1.0)
            data = bytearray()
            deadline = time.time() + timeout
            while True:
                if cancel_check:
                    cancel_check()
                if time.time() > deadline:
                    raise FlashError(f"读取超时：{cmd}")
                try:
                    chunk = chan.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                data.extend(chunk)
            rc = chan.recv_exit_status()
            etext = err.read().decode("utf-8", "replace")
        except FlashError:
            raise
        except Exception as e:
            raise FlashError(f"执行命令失败：{cmd}（{e}）")
        if rc != 0:
            raise FlashError(f"读取失败：{etext.strip()[:200]}")
        return bytes(data)

    def close(self):
        try:
            self.cli.close()
        except Exception:
            pass
