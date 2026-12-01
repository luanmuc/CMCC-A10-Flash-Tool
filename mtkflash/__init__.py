"""MT798x 刷机助手：分层实现。

core      状态机、常量、错误
transport 串口 BootROM/BL2、HTTP failsafe、SSH、MTD 只读解锁
envcheck  本机环境自检与网卡修复
images    固件清单与选片
tftp      只读 TFTP 服务（给 U-Boot tftpboot 送文件）
backup    备份索引（*-index.json）与文件核对
firmware  固件镜像解析、型号/布局/大小兼容性判断
inspect   当前设备检查（SSH / U-Boot 网页的单一解析入口）
ui_firmware 固件安装/升级窗口（UI + 本地分析）
app       Tk 主窗口/工具窗口 + 用例编排（组合根）
"""
__version__ = "2.1.5"
