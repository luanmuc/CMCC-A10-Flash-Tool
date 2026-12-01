# -*- coding: utf-8 -*-
"""TFTP 只读服务端：给 U-Boot 的 tftpboot 提供文件。

只实现 RRQ（读），不支持写入；写入仍由 U-Boot 的 mtd/网页接口完成。
默认 512 字节块，支持 blksize/tsize/timeout 选项协商。
"""
import os
import socket
import struct
import threading
import time

OP_RRQ = 1
OP_WRQ = 2
OP_DATA = 3
OP_ACK = 4
OP_ERROR = 5
OP_OACK = 6

ERR_NOT_FOUND = 1
ERR_ACCESS = 2
ERR_ILLEGAL = 4
ERR_UNKNOWN_TID = 5
ERR_EXISTS = 6


def _pack(op, block=0, payload=b""):
    return struct.pack("!HH", op, block) + payload


def _parse_opts(payload):
    parts = payload.split(b"\x00")
    # filename, mode, then key/value pairs
    if len(parts) < 2:
        return None, None, {}
    name = parts[0].decode("utf-8", "replace")
    mode = parts[1].decode("ascii", "replace").lower()
    opts = {}
    rest = parts[2:]
    for i in range(0, len(rest) - 1, 2):
        k = rest[i].decode("ascii", "replace").lower()
        v = rest[i + 1].decode("ascii", "replace")
        if k:
            opts[k] = v
    return name, mode, opts


class TftpServer:
    def __init__(self, root, host="0.0.0.0", port=69, log=None):
        self.root = os.path.abspath(root)
        self.host = host
        self.port = int(port)
        self.log = log or (lambda s: None)
        self._sock = None
        self._thread = None
        self._stop = threading.Event()
        self._workers = []
        self._lock = threading.Lock()

    @property
    def running(self):
        return self._sock is not None and not self._stop.is_set()

    def start(self):
        if self.running:
            return self.port
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self.host, self.port))
        except Exception:
            sock.close()
            raise
        self._sock = sock
        self.port = sock.getsockname()[1]
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        self.log(f"TFTP 服务已启动：{self.host}:{self.port}，目录 {self.root}\n")
        return self.port

    def stop(self):
        if not self._sock:
            return
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass
        self._sock = None
        self.log("TFTP 服务已停止\n")

    def _serve(self):
        sock = self._sock
        while not self._stop.is_set() and sock:
            try:
                data, addr = sock.recvfrom(2048)
            except OSError:
                break
            except Exception as e:
                self.log(f"TFTP 收包失败：{e}\n")
                continue
            if len(data) < 2:
                continue
            op = struct.unpack("!H", data[:2])[0]
            if op == OP_RRQ:
                t = threading.Thread(target=self._handle_rrq, args=(sock, data, addr), daemon=True)
                t.start()
                with self._lock:
                    self._workers = [w for w in self._workers if w.is_alive()] + [t]
            elif op == OP_WRQ:
                self._send_error(sock, addr, ERR_ACCESS, "read-only server")
            else:
                self._send_error(sock, addr, ERR_ILLEGAL, "unsupported opcode")

    def _send_error(self, sock, addr, code, msg):
        try:
            sock.sendto(struct.pack("!HH", OP_ERROR, code) + msg.encode() + b"\x00", addr)
        except Exception:
            pass

    def _handle_rrq(self, sock, data, addr):
        # 每个请求用独立 UDP 端口（TFTP 的 server TID），避免多个请求
        # 共用 settimeout 互相干扰；客户端会按 RFC 1350 接受新端口。
        tsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            tsock.bind(("0.0.0.0" if self.host in ("", "0.0.0.0") else self.host, 0))
        except Exception as e:
            tsock.close()
            self.log(f"TFTP 建立会话失败：{e}\n")
            return
        try:
            self._handle_rrq_on(tsock, data, addr)
        finally:
            tsock.close()

    def _handle_rrq_on(self, sock, data, addr):
        name, mode, opts = _parse_opts(data[2:])
        if not name or mode not in ("octet", "netascii"):
            self._send_error(sock, addr, ERR_ILLEGAL, "bad request")
            return
        # 只允许当前目录下的文件名，防止 ../ 穿越
        base = os.path.basename(name)
        path = os.path.join(self.root, base)
        root_real = os.path.realpath(self.root)
        path_real = os.path.realpath(path)
        try:
            inside = os.path.commonpath([root_real, path_real])
        except ValueError:
            inside = ""
        if (base != name or os.path.normcase(inside) != os.path.normcase(root_real)
                or not os.path.isfile(path_real)):
            self._send_error(sock, addr, ERR_NOT_FOUND, "file not found")
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            self._send_error(sock, addr, ERR_NOT_FOUND, "file not found")
            return

        blksize = 512
        timeout = 3.0
        oack = {}
        if "blksize" in opts:
            try:
                wanted = int(opts["blksize"])
                if 8 <= wanted <= 65464:
                    blksize = min(wanted, 1468)
                    oack["blksize"] = str(blksize)
            except ValueError:
                pass
        if "timeout" in opts:
            try:
                wanted = int(opts["timeout"])
                if 1 <= wanted <= 255:
                    timeout = float(wanted)
                    oack["timeout"] = str(wanted)
            except ValueError:
                pass
        if "tsize" in opts:
            oack["tsize"] = str(size)

        if oack:
            payload = b"".join(
                f"{k}\x00{v}\x00".encode() for k, v in oack.items()
            )
            if not self._send_and_wait_ack(sock, addr, _pack(OP_OACK, 0, payload), 0, timeout):
                return

        try:
            with open(path, "rb") as f:
                block = 1
                while True:
                    chunk = f.read(blksize)
                    if not chunk:
                        # 文件恰好是块大小整数倍时，补一个空块
                        if size % blksize == 0:
                            if not self._send_and_wait_ack(sock, addr, _pack(OP_DATA, block, b""), block, timeout):
                                return
                        break
                    pkt = _pack(OP_DATA, block, chunk)
                    if not self._send_and_wait_ack(sock, addr, pkt, block, timeout):
                        return
                    # RFC 1350 的块号 0 是合法回绕值；不能跳过 0，
                    # 否则超过 65535 个块的文件会在回绕处卡死。
                    block = (block + 1) & 0xFFFF
        except Exception as e:
            self.log(f"TFTP 发送失败：{e}\n")
            self._send_error(sock, addr, ERR_ACCESS, "read error")

    def _send_and_wait_ack(self, sock, addr, pkt, block, timeout):
        """发一个包并等待对应 ACK；超时重发。"""
        for _ in range(6):
            try:
                sock.sendto(pkt, addr)
            except Exception:
                return False
            deadline = time.time() + timeout
            while time.time() < deadline and not self._stop.is_set():
                try:
                    sock.settimeout(max(0.05, deadline - time.time()))
                    data, peer = sock.recvfrom(2048)
                except socket.timeout:
                    break
                except OSError:
                    return False
                if peer != addr or len(data) < 4:
                    continue
                op, ack = struct.unpack("!HH", data[:4])
                if op == OP_ACK and ack == (block & 0xFFFF):
                    return True
                if op == OP_ERROR:
                    return False
        return False
