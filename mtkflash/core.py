# -*- coding: utf-8 -*-
"""核心层：常量、错误、设备/动作状态机（全工具唯一状态源）。"""
import os
from enum import Enum

APP_TITLE = "MT798x 刷机助手 — CMCC-A10"
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGE_DIR = os.path.join(BASE_DIR, "images")
UA = "MT798x-FlashTool/2.1.5"

BROM_HANDSHAKE = bytes([0xA0, 0x0A, 0x50, 0x05])
BROM_LOAD_ADDR = 0x201000

BL2_HS_REQ = b"mudl"
BL2_HS_RESP = b"TF-A"

PROFILES = {
    "default": {
        "label": "作者成品 default（SP2）",
        "note": "使用作者 2026.10.30 发布的 BL2/FIP，未做修改；default 布局（NMBM，112M ubi），刷完需重刷 default 布局固件。",
    },
    "ubootmod": {
        "label": "ubootmod FIT（自编，保留 OpenWrt 用）",
        "note": "按作者 build.sh 原样编译（VERSION=2025 VARIANT=ubootmod）；FIT + UBI 环境变量，配套 OpenWrt 的 ubootmod 固件。",
    },
}


class FlashError(Exception):
    pass


class State(Enum):
    IDLE = "idle"
    BOOTING = "booting"              # ① 串口载入中
    WEB_PROBING = "web_probing"      # 探测网页救援页
    UBOOT_READY = "uboot_ready"      # U-Boot 网页可用（串口或直连）
    WEB_FLASHING = "web_flashing"    # ② 写 BL2/FIP
    FW_FLASHING = "fw_flashing"      # 网页上传系统固件
    SSH_PROBING = "ssh_probing"      # ③ 检测系统
    SSH_READY = "ssh_ready"          # 系统内可写/可备份
    SSH_FLASHING = "ssh_flashing"    # ④ 系统内写
    UNLOCKING = "unlocking"          # 解锁 MTD 只读（mtd-rw）
    RESTORING = "restoring"          # 从备份恢复单个分区
    BACKUPING = "backuping"
    ENV_CHECKING = "env_checking"
    FW_INSPECTING = "fw_inspecting"      # 固件功能：检测当前设备环境
    FW_SYSUPGRADING = "fw_sysupgrading"  # 固件功能：sysupgrade
    INSTALLING = "installing"            # 整套安装 / 布局转换


class Action(Enum):
    BOOT = "boot"
    WEB_PROBE = "web_probe"
    WEB_FLASH = "web_flash"
    FW_UPLOAD = "fw_upload"
    SSH_PROBE = "ssh_probe"
    SSH_FLASH = "ssh_flash"
    UNLOCK = "unlock"
    RESTORE = "restore"
    BACKUP = "backup"
    ENV_CHECK = "env_check"
    FW_INSPECT = "fw_inspect"
    FW_SYSUPGRADE = "fw_sysupgrade"
    INSTALL = "install"


BUSY_STATES = {
    State.BOOTING, State.WEB_PROBING, State.WEB_FLASHING, State.FW_FLASHING,
    State.SSH_PROBING, State.SSH_FLASHING, State.UNLOCKING, State.RESTORING, State.BACKUPING, State.ENV_CHECKING,
    State.FW_INSPECTING, State.FW_SYSUPGRADING, State.INSTALLING,
}

ALLOWED = {
    State.IDLE: {Action.BOOT, Action.WEB_PROBE, Action.SSH_PROBE, Action.ENV_CHECK, Action.FW_INSPECT, Action.INSTALL},
    State.UBOOT_READY: {
        Action.BOOT, Action.WEB_PROBE, Action.WEB_FLASH, Action.FW_UPLOAD,
        Action.SSH_PROBE, Action.ENV_CHECK, Action.FW_INSPECT, Action.INSTALL,
    },
    State.SSH_READY: {
        Action.BOOT, Action.WEB_PROBE, Action.SSH_PROBE,
        Action.SSH_FLASH, Action.UNLOCK, Action.RESTORE, Action.BACKUP, Action.ENV_CHECK,
        Action.FW_INSPECT, Action.FW_SYSUPGRADE,
    },
}

START_STATE = {
    Action.BOOT: State.BOOTING,
    Action.WEB_PROBE: State.WEB_PROBING,
    Action.WEB_FLASH: State.WEB_FLASHING,
    Action.FW_UPLOAD: State.FW_FLASHING,
    Action.SSH_PROBE: State.SSH_PROBING,
    Action.SSH_FLASH: State.SSH_FLASHING,
    Action.UNLOCK: State.UNLOCKING,
    Action.RESTORE: State.RESTORING,
    Action.BACKUP: State.BACKUPING,
    Action.ENV_CHECK: State.ENV_CHECKING,
    Action.FW_INSPECT: State.FW_INSPECTING,
    Action.FW_SYSUPGRADE: State.FW_SYSUPGRADING,
    Action.INSTALL: State.INSTALLING,
}

OK_STATE = {
    Action.BOOT: State.UBOOT_READY,
    Action.WEB_PROBE: State.UBOOT_READY,
    # 写完 BL2/FIP 会重启，不能继续宣称网页在线；回到 IDLE 重新探测。
    Action.WEB_FLASH: State.IDLE,
    Action.FW_UPLOAD: State.IDLE,
    Action.SSH_PROBE: State.SSH_READY,
    Action.SSH_FLASH: State.IDLE,
    Action.UNLOCK: State.SSH_READY,
    Action.RESTORE: State.SSH_READY,
    Action.BACKUP: State.SSH_READY,
    Action.FW_SYSUPGRADE: State.IDLE,
    Action.INSTALL: State.IDLE,
}

FAIL_STATE = {
    Action.BOOT: State.IDLE,
    Action.WEB_PROBE: State.IDLE,
    Action.WEB_FLASH: State.IDLE,
    Action.FW_UPLOAD: State.IDLE,
    Action.SSH_PROBE: State.IDLE,
    # ④/恢复可能已经写了一部分；失败后不能继续宣称 SSH 仍可写，
    # 强制回到 IDLE 重新探测，避免用户在半写状态下继续操作。
    Action.SSH_FLASH: State.IDLE,
    Action.UNLOCK: State.SSH_READY,
    Action.RESTORE: State.IDLE,
    Action.BACKUP: State.SSH_READY,
    # sysupgrade 失败后设备可能已经重启/半刷，不能假装 SSH 还可写；退回 IDLE 重新探测。
    Action.FW_SYSUPGRADE: State.IDLE,
    Action.INSTALL: State.IDLE,
}


class StateMachine:
    """设备与操作状态机：按钮是否可用、能否自动接续，全部由这里决定。"""

    def __init__(self):
        self.state = State.IDLE
        self.last_error = ""
        self._resume = State.IDLE

    @property
    def busy(self):
        return self.state in BUSY_STATES

    def can(self, action):
        return action in ALLOWED.get(self.state, set())

    def begin(self, action):
        if not self.can(action):
            raise FlashError(f"当前状态 {self.state.value} 不能执行 {action.value}")
        if action is Action.ENV_CHECK:
            self._resume = self.state
        if action is Action.FW_INSPECT:
            self._resume = self.state
        self.state = START_STATE[action]

    def end(self, action, ok, error=""):
        self.last_error = "" if ok else (error or self.last_error)
        if action is Action.ENV_CHECK:
            self.state = self._resume
        elif action is Action.FW_INSPECT:
            self.state = self._resume
        elif ok:
            self.state = OK_STATE[action]
        else:
            self.state = FAIL_STATE[action]
