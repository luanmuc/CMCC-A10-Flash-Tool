# CMCC-A10 刷机工具

面向中国移动 **CMCC-A10（MT7981 + SPI-NAND）** 的 Windows 图形化刷机工具。目标是把原厂固件设备刷到 **OpenWrt / ImmortalWrt U-Boot layout（ubootmod）**，也支持已有 U-Boot 环境下的系统升级与救砖。

当前版本：**v2.1.5**

## 功能

- **串口 BROM 载入 U-Boot**：通过 USB-TTL 把 RAM BL2/FIP 载入内存，不写闪存，适合原厂 U-Boot 进不去或设备变砖。
- **D · 首刷/救砖到 ubootmod**：串口载入 RAM U-Boot → 网页写 BL2/FIP → 清 UBI → 启动 recovery → SSH sysupgrade。
- **只升级系统**：在已有 OpenWrt/ImmortalWrt 上安装或升级 sysupgrade 固件，先做布局与兼容性判断。
- **U-Boot 网页直连**：U-Boot 已运行时直接走网页写入。
- **TFTP 文件服务**：给 U-Boot 的 `tftpboot` 提供固件文件。
- **刷前备份 / 本机修复 / 串口终端**：检查串口、网卡、代理与 `192.168.1.1` 连通性。
- **全窗口自适应**：主界面与各功能窗口支持缩放、滚动，底部操作栏固定，适配 1366×768 和高 DPI。

## v2.1.5 修复

修复 D 方案写 BL2 时的 `HTTP 400 Bad Request`：

- 旧版 `/result` 的空 POST 被 Python `urllib` 自动加上了 `Content-Type: application/x-www-form-urlencoded`；
- 作者 U-Boot 的 `mtk_httpd.c` 对带 `Content-Type` 的非 multipart POST 直接返回 400，导致 `result_handler` 未执行；
- 表现为 BL2 只在 RAM 上传成功，实际没有写进 flash，FIP 也没有写；
- v2.1.5 改用 `data=None` 且显式 `Content-Length: 0` 的空 POST，不带 `Content-Type`；`/result` 与 `/reboot` 都已修复。

**不要再用 v2.1.4 或更早版本继续写 BL2/FIP。**

## 环境要求

- Windows 10/11
- Python 3.9+，安装时勾选 **Add Python to PATH** 和 **tcl/tk and IDLE**
- USB-TTL 串口线（CH340/CP2102 等，**3.3V 电平**）
- 网线、十字螺丝刀、杜邦线（CMCC-A10 需要拆机接串口）

依赖：

```bat
python -m pip install -r requirements.txt
```

也可以直接双击 `启动.bat`，脚本会检查 Python/tkinter 并自动安装 `pyserial`、`paramiko`。

## 快速开始

1. 解压发布包，双击 `启动.bat`。
2. 先点右上角 **环境自检**，确认 COM 口、网卡和 `192.168.1.1` 连通性。
3. 按设备当前状态选择入口：
   - 原厂 U-Boot / 设备变砖：先 **① 串口载入 U-Boot**，再进入 **整套安装 / 布局转换**；
   - U-Boot 已在运行：直接走网页写入；
   - 已有 OpenWrt/ImmortalWrt：可走 SSH 或 **只升级系统**。

## D 首刷/救砖流程

适用条件：BROM 能正常握手，但当前 U-Boot 网页进不去，或需要首次切到 ubootmod 布局。

### 准备

- TTL 接线：`GND→GND`、`TX→路由器 RX`、`RX→路由器 TX`，**VCC 不接**。
- 网线接路由器 LAN 口，电脑网卡设为自动获取 IP 或 `192.168.1.x`。
- 关闭代理、VPN 和会抢占 `192.168.1.1` 的虚拟网卡。
- 按 NAND 颗粒丝印或路由器标签确认 **128M / 256M**；不确定时不要执行 D。

### 第一阶段：串口载入 RAM U-Boot

1. 路由器断电，打开工具，选择正确的 COM 口。
2. 按实物选择 128M 或 256M。
3. **不要勾选**“成功后自动执行 ② 写入闪存”。
4. 点击 **① 串口载入 U-Boot**，确认后立刻给路由器上电。
5. 等待日志出现 BROM 握手、RAM BL2、FIP 和 U-Boot 启动。
6. 浏览器打开 `http://192.168.1.1`，确认 U-Boot 网页能正常显示。

如果卡在 BROM 握手、RAM 载入失败或网页打不开，不要进入第二阶段，先检查 TX/RX、COM 口、GND、上电时机、网线和 DDR 类型。

### 第二阶段：从 D 网页入口写入

保持供电、串口和网线连接：

1. 回到工具主界面，点击 **整套安装 / 布局转换**。
2. 方案选择 **D · 首刷/救砖到 ubootmod**。
3. 选择 NAND 容量，确认三项风险提示。
4. 执行后等待写入 BL2/FIP、清 UBI、启动 recovery 和 SSH sysupgrade 完成。

**写引导期间绝对不能断电、拔网线或关闭窗口。** 选错 NAND 容量或 FIP 会导致设备无法启动。

## NAND 容量

- 128M / 256M 必须按颗粒丝印、分区证据或 U-Boot 日志判断，不能猜。
- 网页里的 `256 MiB` 是 DDR 容量，不是 NAND。
- `stock` 的 ubi 固定 64 MiB，不能反向推断物理容量。
- `default` / `ubootmod` 能读到 ubi 时，工具才会自动判断容量。

## 内置固件

`images/firmware/` 内置 ImmortalWrt 官方 CMCC-A10 固件：

| 版本 | 布局 | 用途 |
|---|---|---|
| 24.10.7 | stock | sysupgrade、factory/UBI、initramfs |
| 24.10.7 | ubootmod | sysupgrade、recovery |
| 25.12.2 | ubootmod | sysupgrade |

官方没有 `cmcc_a10-default` 变体；default 布局不能拿 stock/ubootmod 冒充。`images/firmware/manifest.json` 和 `SHA256SUMS` 记录了每个固件的布局、角色、大小和哈希，工具载入时会再次校验。

## 目录

```text
flash_tool.py                 程序入口
启动.bat                      Windows 启动脚本
mtkflash/                     界面、串口、HTTP、SSH、备份与安装逻辑
images/                       内置 BL2/FIP、recovery 与 ImmortalWrt 固件
tests/                        102 项回归测试
requirements.txt              Python 依赖
README.md                     本说明
```

## 测试

```bash
PYTHONPATH=. python3 -m unittest \
  tests.test_audit_regressions \
  tests.test_builtin_firmware \
  tests.test_install_plan \
  tests.test_v211_fixes \
  tests.test_v213_fixes \
  tests.test_v214_ui \
  tests.test_v215_result \
  tests.test_v215_ui
```

v2.1.5 本地回归：**102 项通过**。测试文件是可执行代码，不是审计报告；保留它们是为了让“102 项通过”可以复现。

## 安全须知

- 备份确认是工具的执行闸门；工具不会检查备份文件是否真实可用，也不会替你自动备份。
- 保留作者 U-Boot 网页后台，不要用 ImmortalWrt 官方 U-Boot 替换。
- D 入口只能是串口 BROM 或在线 U-Boot 网页；运行中的 SSH 救援系统不是 D 的入口。
- 刷机有风险，请确认设备型号、NAND 容量和备份后再执行。

## 致谢

- U-Boot：[Yuzhii0718/bl-mt798x-dhcpd](https://github.com/Yuzhii0718/bl-mt798x-dhcpd)
- 固件：[ImmortalWrt](https://github.com/immortalwrt/immortalwrt) 官方 CMCC-A10 构建

本仓库是刷机流程封装工具，不修改上述项目的 U-Boot 源码。
