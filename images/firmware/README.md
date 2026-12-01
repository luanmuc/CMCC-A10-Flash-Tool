# 内置系统固件：ImmortalWrt 24.10.7 / 25.12.2（CMCC-A10）

这是 `images/firmware/`，只放**系统固件**；BL2/FIP 在上一层 `images/`，由
`images/manifest.json` 管理，两者不要混。

## 版本与来源

- 发行版：ImmortalWrt
- 24.10.7：24.10 系列最后一版（old stable），发布日 2026-11-22
- 25.12.2：当前 stable，发布日 2026-09-06
- 官方目录：
  - <https://downloads.immortalwrt.org/releases/24.10.7/targets/mediatek/filogic/>
  - <https://downloads.immortalwrt.org/releases/25.12.2/targets/mediatek/filogic/>
- 官方校验和：各目录 `sha256sums`
- 许可证：ImmortalWrt 官方镜像（GPL-2.0；镜像内含各组件的许可证，详见官方发布页）

## 已内置的 6 个文件

| 版本 | 布局 | 用途 | 文件 |
|---|---|---|---|
| 24.10.7 | stock | SSH `sysupgrade`（推荐） | `immortalwrt-24.10.7-mediatek-filogic-cmcc_a10-stock-squashfs-sysupgrade.bin` |
| 24.10.7 | stock | U-Boot 网页 `/upload firmware`（factory/UBI） | `immortalwrt-24.10.7-mediatek-filogic-cmcc_a10-stock-squashfs-factory.bin` |
| 24.10.7 | stock | TFTP 内存启动（initramfs） | `immortalwrt-24.10.7-mediatek-filogic-cmcc_a10-stock-initramfs-kernel.bin` |
| 24.10.7 | ubootmod | SSH `sysupgrade`（默认基线） | `immortalwrt-24.10.7-mediatek-filogic-cmcc_a10-ubootmod-squashfs-sysupgrade.itb` |
| 24.10.7 | ubootmod | TFTP 内存启动（D 的 recovery） | `immortalwrt-24.10.7-mediatek-filogic-cmcc_a10-ubootmod-initramfs-recovery.itb` |
| 25.12.2 | ubootmod | SSH `sysupgrade`（D 可选新系统） | `immortalwrt-25.12.2-mediatek-filogic-cmcc_a10-ubootmod-squashfs-sysupgrade.itb` |

`manifest.json` 登记了每个文件的布局、类型、角色、大小和 SHA256；
`SHA256SUMS` 是这 6 个文件的校验和。工具载入内置固件时会再次校验，
大小或哈希不对会直接拒绝，不把坏文件交给解析器。

> ubootmod 首刷用的官方 `cmcc_a10-ubootmod-preloader.bin` 是 **BL2**，不属于系统固件，
> 放在上一层 `images/`，由 `images/manifest.json` 和 D 方案引用；不要把它当 sysupgrade。
> D 默认只写官方 **24.10.7** preloader；25.12.2 的 preloader 没有内置。

## D 的系统怎么选

- **默认**：24.10.7 ubootmod sysupgrade，保持原已验证基线。
- **可选**：25.12.2 ubootmod sysupgrade；只替换 D 的最终系统层，BL2/FIP/recovery 不动。
- **自定义…**：仍然可以选本地文件；选内置项时会清掉自定义文件覆盖。
- **只升级系统**：因为固件清单多了一个 25.12.2 条目，窗口里也会自然多一个可选系统。

> 从 24.10.7 系统升到 25.12.2，只是 rootfs/kernel 的 sysupgrade，不会重写 BL2；
> 不需要为了换系统先切 25.12.2 的 preloader。若要走“官方 25 全套引导”，
> 那是另一条路：25.12.2 preloader + 官方 25.12.2 FIP，会丢掉作者 U-Boot 网页后台。

## default 布局为什么没有内置

ImmortalWrt 24.10.7 / 25.12.2 官方都只提供 `cmcc_a10-stock` 和
`cmcc_a10-ubootmod` 两套，**没有 `cmcc_a10-default` 变体**。

作者 `default` 布局是 NMBM、ubi 128M 112 MiB / 256M 230 MiB；官方 stock 是 64 MiB，
ubootmod 是 122/250 MiB。三者分区/NMBM 都不同，不能互相冒充。
因此：

- 当前设备是 **stock**：用 stock 三件套；
- 当前设备是 **ubootmod**：用 ubootmod 的 sysupgrade/recovery，D 还可选 25.12.2；
- 当前设备是 **default**：不要用这里的 stock/ubootmod 硬刷；要么自备按
  default DTS 构建的固件，要么先按官方顺序切到 stock/ubootmod 布局。

## 注意

- 这些是**系统固件**，不是 BL2/FIP；写引导仍走主界面的 ①/②/④。
- `initramfs`/`recovery` 只用于 TFTP 临时启动，不能当永久固件。
- `factory` 是 UBI 原始镜像，不能直接 `sysupgrade`；它对应 U-Boot 网页的
  `/upload firmware` 路线。
- 真正刷写前仍以“固件安装 / 升级”窗口的布局/NMBM/ubi/型号结论为准。
