# CMCC-A10 刷机工具

面向中国移动 **CMCC-A10（MT7981 + SPI-NAND）** 的 Windows 图形化刷机工具，目标是把原厂固件设备刷到 **OpenWrt / ImmortalWrt U-Boot layout（ubootmod）**，也支持已有 U-Boot 环境下的系统升级与救砖。

当前版本：**v2.1.5**

## 功能

- **串口 BROM 载入 U-Boot**：通过 USB-TTL 把 RAM BL2/FIP 载入内存，不写闪存，适合原厂 U-Boot 进不去或设备变砖。
- **D · 首刷/救砖到 ubootmod**：串口载入 RAM U-Boot → 网页写 BL2/FIP → 清 UBI → 启动 recovery → SSH sysupgrade。
- **只升级系统**：在已有 OpenWrt/ImmortalWrt 上安装或升级 sysupgrade 固件，先做布局与兼容性判断。
- **U-Boot 网页直连**：U-Boot 已运行时直接走网页写入，不重复载入。
- **TFTP 文件服务**：给 U-Boot 的 `tftpboot` 提供固件文件。
- **刷前备份 / 本机修复 / 串口终端**：备份确认是执行闸门；可检查串口、网卡、代理与 `192.168.1.1` 连通性。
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
4. 首次刷 ubootmod 建议严格按 [`D方案-操作流程-v2.1.5.md`](D方案-操作流程-v2.1.5.md) 执行。

## 安全须知

- **先确认 NAND 容量**：128M / 256M 必须按颗粒丝印、分区证据或 U-Boot 日志判断，不能猜。网页里的 `256 MiB` 是 DDR 容量，不是 NAND。
- **写 BL2/FIP 时绝对不能断电、拔网线或关闭窗口。**
- 备份确认是工具的执行闸门；工具不会检查备份文件是否真实可用，也不会替你自动备份。
- 保留作者 U-Boot 网页后台，不要用 ImmortalWrt 官方 U-Boot 替换。
- D 入口只能是串口 BROM 或在线 U-Boot 网页；运行中的 SSH 救援系统不是 D 的入口。
- 选错 FIP 会导致设备无法启动，操作前请阅读对应文档。

## 目录

```text
flash_tool.py                 程序入口
启动.bat                      Windows 启动脚本
mtkflash/                     界面、串口、HTTP、SSH、备份与安装逻辑
images/                       内置 BL2/FIP、recovery 与 ImmortalWrt 固件
tests/                        回归测试
使用说明.md                   完整使用说明
D方案-操作流程-v2.1.5.md      D 首刷/救砖流程
v2.1-D首刷.md                 D 方案设计说明
v2.0-整套安装.md              整套安装与布局转换
内置固件-v1.9.md              内置固件说明
架构说明.md                   架构与状态联动
功能地图.md                   功能到函数的索引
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

v2.1.5 本地回归：**102 项通过**。

## 致谢

- U-Boot： [Yuzhii0718/bl-mt798x-dhcpd](https://github.com/Yuzhii0718/bl-mt798x-dhcpd)
- 固件： [ImmortalWrt](https://github.com/immortalwrt/immortalwrt) 官方 CMCC-A10 构建

本仓库是刷机流程封装工具，不修改上述项目的 U-Boot 源码。刷机有风险，请确认设备型号、NAND 容量和备份后再执行。
