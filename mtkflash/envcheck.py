# -*- coding: utf-8 -*-
"""本机环境：依赖/串口/网卡/代理/防火墙检测，以及 DHCP 修复。"""
import json
import os
import platform
import re
import socket
import subprocess
import sys
import urllib.request

try:
    from serial.tools import list_ports
except ImportError:  # pragma: no cover
    list_ports = None


def _decode_console(raw):
    """Windows 控制台输出可能是 UTF-8，也可能是 OEM/ANSI 代码页。

    PowerShell 5.1 重定向时经常是本地代码页；直接按 UTF-8 解会把中文网卡名
    变成替换字符，后面按“适配器”判断时全部失效。按替换字符数量选解码。
    """
    if not raw:
        return ""
    encodings = ["utf-8-sig", "utf-8"]
    if os.name == "nt":
        encodings += ["mbcs", "gb18030"]
    else:
        encodings += ["gb18030"]
    best = None
    for enc in encodings:
        try:
            text = raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        score = text.count("\ufffd")
        if best is None or score < best[0]:
            best = (score, text)
            if score == 0:
                break
    if best is not None:
        return best[1]
    return raw.decode("utf-8", "replace")


def _run_cmd(args, timeout=8):
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout)
        raw = (p.stdout or b"") + (p.stderr or b"")
        return p.returncode, _decode_console(raw)
    except Exception as e:
        return -1, str(e)


def is_admin():
    if os.name != "nt":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def list_windows_ipv4():
    """返回 [{'alias','desc','ip','prefix','gw'}]，优先 PowerShell，失败退回 ipconfig。"""
    if os.name != "nt":
        return []
    ps = (
        "Get-NetIPConfiguration | Where-Object {$_.IPv4Address} | "
        "Select-Object InterfaceAlias,InterfaceDescription,"
        "@{n='ip';e={$_.IPv4Address.IPAddress}},"
        "@{n='prefix';e={$_.IPv4Address.PrefixLength}},"
        "@{n='gw';e={$_.IPv4DefaultGateway.NextHop}} | ConvertTo-Json -Depth 3"
    )
    rc, out = _run_cmd(["powershell", "-NoProfile", "-Command", ps], timeout=15)
    if rc == 0 and out.strip():
        try:
            data = json.loads(out.strip().lstrip("\ufeff"))
            if isinstance(data, dict):
                data = [data]
            result = []
            for d in data:
                ip = d.get("ip")
                if isinstance(ip, list):
                    ip = ip[0] if ip else None
                if not ip:
                    continue
                gw = d.get("gw")
                if isinstance(gw, list):
                    gw = gw[0] if gw else None
                result.append({
                    "alias": d.get("InterfaceAlias") or "",
                    "desc": d.get("InterfaceDescription") or "",
                    "ip": ip,
                    "prefix": d.get("prefix"),
                    "gw": gw or "",
                })
            if result:
                return result
        except Exception:
            pass

    # 退回 ipconfig 解析
    rc, out = _run_cmd(["ipconfig"], timeout=10)
    result = []
    alias = ""
    for line in out.splitlines():
        s = line.strip()
        if ("适配器" in s or "adapter" in s.lower()) and s.endswith(":"):
            alias = s.rstrip(":").split()[-1] if s else ""
        m = re.search(r"IPv4[^:]*:\s*([0-9.]+)", s, re.IGNORECASE)
        if m:
            result.append({"alias": alias, "desc": "", "ip": m.group(1), "prefix": None, "gw": ""})
    return result


def port80_open(ip, timeout=2):
    try:
        with socket.create_connection((ip, 80), timeout=timeout):
            return True
    except Exception:
        return False


def ping_host(ip, timeout_ms=800):
    if os.name == "nt":
        rc, out = _run_cmd(["ping", "-n", "1", "-w", str(timeout_ms), ip], timeout=5)
    else:
        rc, out = _run_cmd(["ping", "-c", "1", "-W", str(max(1, timeout_ms // 1000)), ip], timeout=5)
    return rc == 0


def apply_dhcp(alias):
    """把指定网卡 IPv4/DNS 设为自动获取。需要管理员。"""
    quoted_name = 'name="' + str(alias).replace('"', "") + '"'
    cmds = [
        ["netsh", "interface", "ip", "set", "address", quoted_name, "source=dhcp"],
        ["netsh", "interface", "ip", "set", "dns", quoted_name, "source=dhcp"],
    ]
    ok = True
    logs = []
    for c in cmds:
        rc, out = _run_cmd(c, 30)
        logs.append(f"> {' '.join(c)}\n{out.strip()}\n(exit={rc})")
        ok = ok and rc == 0
    return ok, "\n\n".join(logs)


def elevate_fix_dhcp(alias):
    """以管理员身份重新启动本脚本的 --fix-dhcp 模式。"""
    try:
        import ctypes
        # 入口是工具根目录的 flash_tool.py，不是本模块 envcheck.py
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = os.path.join(root, "flash_tool.py")
        params = subprocess.list2cmdline([script, "--fix-dhcp", alias])
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, params, root, 1
        )
        return rc > 32
    except Exception:
        return False


def collect_env_report():
    """返回 (lines, issues, hints)。lines: [(level, text)]，level 为 OK/WARN/ERR/INFO。"""
    lines = []
    issues = []
    hints = []

    def add(level, text):
        lines.append((level, text))
        if level in ("WARN", "ERR"):
            issues.append(text)

    add("INFO", f"系统：{platform.platform()}")
    add("INFO", f"Python：{platform.python_version()}（{'64' if sys.maxsize > 2 ** 32 else '32'} 位）")
    if os.name != "nt":
        add("WARN", "当前不是 Windows，串口/网卡检查只能部分工作")

    # 依赖
    try:
        import serial as _serial
        add("OK", f"pyserial {getattr(_serial, '__version__', '?')}")
    except Exception:
        add("ERR", "pyserial 未安装：pip install pyserial")
        hints.append('安装依赖：python -m pip install pyserial paramiko')
    try:
        import paramiko as _pk
        add("OK", f"paramiko {_pk.__version__}")
    except Exception:
        add("WARN", "paramiko 未安装：③④ SSH 直刷不可用（串口/网页仍可用）")
        hints.append('安装 SSH 依赖：python -m pip install paramiko')

    # 管理员
    if os.name == "nt":
        add("INFO", "管理员权限：有" if is_admin() else "管理员权限：没有（改网卡设置需要）")

    # 串口
    ports = []
    if list_ports:
        ports = list(list_ports.comports())
    if not ports:
        add("WARN", "没有发现任何串口（COM 口）")
        hints.append("插好 USB-TTL，装 CH340 或 CP2102 驱动，然后在设备管理器→端口 里确认出现 COMx")
        hints.append("CH340 驱动：https://www.wch.cn/downloads/CH341SER_EXE.html")
        hints.append("CP210x 驱动：https://www.silabs.com/developer-tools/usb-to-uart-bridge-vcp-drivers")
    else:
        for p in ports:
            desc = p.description or ""
            hwid = p.hwid or ""
            add("OK", f"串口 {p.device}：{desc} [{hwid}]")
            if not re.search(r"ch340|ch341|cp210|ft232|ftdi|usb-serial", desc + hwid, re.I):
                add("INFO", f"{p.device} 看起来不是常见 USB-TTL 芯片，确认一下驱动")

    # 网卡/IP
    ips = list_windows_ipv4() if os.name == "nt" else []
    if not ips and os.name != "nt":
        try:
            host = socket.gethostname()
            for ip in socket.gethostbyname_ex(host)[2]:
                if not ip.startswith("127."):
                    ips.append({"alias": host, "desc": "", "ip": ip, "prefix": None, "gw": ""})
        except Exception:
            pass
    target_adapters = []
    if not ips:
        add("WARN", "没读到本机 IPv4 地址")
        hints.append("确认网卡已启用、已连网线，并在“网络连接”里查看 IPv4 地址")
    for d in ips:
        ip = d["ip"]
        name = d["alias"] or d["desc"] or "?"
        add("INFO", f"网卡 {name}：{ip}/{d['prefix'] if d['prefix'] else '?'} 网关 {d['gw'] or '-'}")
        low = (d["alias"] + " " + d["desc"]).lower()
        if re.search(r"tap|wireguard|zerotier|openvpn|tailscale|vmware|hyper-v|virtualbox|vEthernet".lower(), low):
            add("WARN", f"{name} 是 VPN/虚拟网卡，可能抢走 192.168.1.1 的路由")
            hints.append("刷机时临时断开 VPN/虚拟网卡，或把它们的优先级调低")
        if ip.startswith("169.254."):
            add("WARN", f"{name} 是 169.254 自动地址，说明没拿到 DHCP")
            hints.append("把该网卡禁用再启用，或设为自动获取 IP")
        if ip.startswith("192.168.1.") or ip.startswith("192.168.10."):
            target_adapters.append(d)

    if target_adapters:
        add("OK", f"有 {len(target_adapters)} 块网卡在路由器网段（192.168.1.x / 192.168.10.x）")
        if len(target_adapters) > 1:
            add("WARN", "多块网卡在同一网段，可能抢路由，刷机时只留接路由器的那块")
    else:
        add("WARN", "没有网卡在 192.168.1.x 或 192.168.10.x 网段")
        hints.append('把接路由器的网卡设为自动获取 IP：netsh interface ip set address name="以太网" source=dhcp（管理员）')

    # 路由器连通性
    if ping_host("192.168.1.1"):
        add("OK", "192.168.1.1 能 ping 通")
        add("OK", "U-Boot 网页 80 端口可连" if port80_open("192.168.1.1") else "80 端口没开（U-Boot 可能还没起来）")
    else:
        add("WARN", "192.168.1.1 ping 不通（U-Boot 没启动、网线没接、或网段不对）")

    # 代理
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        proxies = {}
    if proxies.get("http") or proxies.get("https"):
        shown = re.sub(r"://[^/@]+@", "://***@", proxies.get("http") or proxies.get("https"))
        add("WARN", f"系统代理开着：{shown}")
        add("INFO", "工具已经对 192.168.1.1 绕过代理；浏览器打不开救援页时先关代理")
        hints.append("关掉系统代理/VPN 再试浏览器；工具本身已绕过代理")

    # 防火墙
    if os.name == "nt":
        rc, out = _run_cmd(["netsh", "advfirewall", "show", "allprofiles", "state"], timeout=8)
        if rc == 0:
            enabled = bool(re.search(r"\bON\b", out)) or ("启用" in out)
            add("INFO", f"Windows 防火墙：{'开启' if enabled else '关闭'}")
            if enabled:
                add("INFO", "防火墙一般只挡入站；如果浏览器打不开 192.168.1.1，临时关一下再试")
                hints.append("浏览器打不开救援页时，临时关闭防火墙或给 Python 放行")

    return lines, issues, hints
