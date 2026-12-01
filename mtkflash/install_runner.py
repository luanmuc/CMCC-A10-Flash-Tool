# -*- coding: utf-8 -*-
"""整套安装执行器（只做顺序、记录、失败语义）。

真正的串口/网页/SSH 写入仍由 FlashApp 的 host 方法完成；这样：
- 计划解析可以脱离硬件单测；
- 执行顺序只有这一份；
- 任一步失败都记录“停在哪”，不自动重试、不假装成功。
"""
from dataclasses import asdict
from datetime import datetime
import json
import os
import traceback

from .core import BASE_DIR, FlashError


class InstallRunner:
    def __init__(self, host, plan, progress=None):
        self.host = host
        self.plan = plan
        self.progress = progress or (lambda text, percent=None: None)
        self.step_results = []
        self.record_dir = os.path.join(
            BASE_DIR, "backup", "install-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        )
        self._record_ready = False

    def _ensure_record(self):
        if self._record_ready:
            return
        try:
            os.makedirs(self.record_dir, exist_ok=True)
            self._record_ready = True
        except OSError:
            self._record_ready = False
            self.host.log(f"无法创建安装记录目录：{self.record_dir}\n")

    def _write(self, name, payload):
        if not self._record_ready:
            return
        path = os.path.join(self.record_dir, name)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError as e:
            self.host.log(f"写安装记录失败：{path}\n{e}\n")

    def _plan_payload(self):
        payload = {
            "plan_id": self.plan.plan_id,
            "label": self.plan.label,
            "mode": self.plan.mode,
            "source_layout": self.plan.source_layout,
            "target_layout": self.plan.target_layout,
            "target_nmbm": self.plan.target_nmbm,
            "target_ubi_mib": self.plan.target_ubi_mib,
            "capacity": self.plan.capacity,
            "boot": asdict(self.plan.boot) if self.plan.boot else None,
            "system": asdict(self.plan.system) if self.plan.system else None,
            "recovery_image": asdict(self.plan.recovery_image) if self.plan.recovery_image else None,
            "first_install": self.plan.first_install,
            "ssh_host": self.plan.ssh_host,
            "env_updates": self.plan.env_updates,
            "blockers": self.plan.blockers,
            "warnings": self.plan.warnings,
            "steps": [asdict(s) for s in self.plan.steps],
        }
        return payload

    def _step_event(self, step, status, detail=""):
        self.host.install_step_event(step, status, detail)
        self._write("steps.json", {
            "plan": self._plan_payload(),
            "steps": self.step_results,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })

    def run(self):
        if self.plan.blockers:
            raise FlashError("安装计划有阻断项，拒绝执行：\n" + "\n".join(self.plan.blockers))
        self._ensure_record()
        self._write("plan.json", self._plan_payload())
        self.host.log(
            f"\n=== 整套安装 ===\n{self.plan.label}\n"
            f"目标：{self.plan.target_layout} / {self.plan.capacity}M / "
            f"ubi {self.plan.target_ubi_mib} MiB\n"
            f"记录：{self.record_dir if self._record_ready else '（未能创建）'}\n"
        )

        total = max(1, len(self.plan.steps))
        for idx, step in enumerate(self.plan.steps, 1):
            self.host.check_cancel()
            base = int((idx - 1) * 100 / total)
            self.progress(f"{idx}/{total} {step.title}", base)
            result = {
                "key": step.key,
                "title": step.title,
                "status": "running",
                "detail": "",
                "started_at": datetime.now().isoformat(timespec="seconds"),
            }
            self.step_results.append(result)
            self._step_event(step, "running", "")

            try:
                detail = self._dispatch(step)
                text = detail or ""
                unconfirmed = any(
                    x in text for x in (
                        "未自动验证", "未能自动验证", "未完成", "未确认",
                        "版本未读到", "无法证明", "没有提供 SSH",
                    )
                )
                status = "unconfirmed" if unconfirmed else "ok"
                result.update({
                    "status": status,
                    "detail": text,
                    "finished_at": datetime.now().isoformat(timespec="seconds"),
                })
                self._step_event(step, status, text)
                self.progress(
                    f"{idx}/{total} {step.title}：" + ("完成但未确认" if unconfirmed else "完成"),
                    int(idx * 100 / total),
                )
            except FlashError as e:
                result.update({
                    "status": "failed",
                    "detail": str(e),
                    "finished_at": datetime.now().isoformat(timespec="seconds"),
                })
                self._step_event(step, "failed", str(e))
                self._write("steps.json", {
                    "plan": self._plan_payload(),
                    "steps": self.step_results,
                    "failed_step": step.key,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                })
                raise
            except Exception as e:
                tb = traceback.format_exc()
                result.update({
                    "status": "error",
                    "detail": f"{type(e).__name__}: {e}",
                    "finished_at": datetime.now().isoformat(timespec="seconds"),
                })
                self._step_event(step, "error", str(e))
                self._write("steps.json", {
                    "plan": self._plan_payload(),
                    "steps": self.step_results,
                    "failed_step": step.key,
                    "traceback": tb,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                })
                raise FlashError(f"{step.title} 异常：{e}\n详见安装记录。") from e

        self._write("steps.json", {
            "plan": self._plan_payload(),
            "steps": self.step_results,
            "finished_at": datetime.now().isoformat(timespec="seconds"),
        })
        unconfirmed = [
            r for r in self.step_results if r.get("status") == "unconfirmed"
        ]
        if unconfirmed:
            self.host.log(
                "\n整套安装步骤已执行完，但有未确认步骤："
                + "、".join(r.get("title", r.get("key", "")) for r in unconfirmed)
                + "。请按上面的提示人工确认，不能当作全部成功。\n"
            )
        else:
            self.host.log("\n整套安装全部步骤已执行并确认完成。\n")

    def _dispatch(self, step):
        key = step.key
        if key == "preflight":
            return self.host.install_preflight(self.plan, self.progress)
        if key == "backup":
            return self.host.install_backup(self.plan, self.progress)
        if key == "boot":
            return self.host.install_boot(self.plan, self.progress)
        if key == "write_boot":
            return self.host.install_write_boot(self.plan, self.progress)
        if key == "env":
            return self.host.install_set_env(self.plan, self.progress)
        if key == "reboot":
            return self.host.install_reboot(self.plan, self.progress)
        if key == "recovery":
            return self.host.install_recovery(self.plan, self.progress)
        if key == "erase_ubi":
            return self.host.install_erase_ubi(self.plan, self.progress)
        if key == "system":
            return self.host.install_write_system(self.plan, self.progress)
        if key == "verify":
            return self.host.install_verify(self.plan, self.progress)
        raise FlashError(f"安装计划里有未知步骤：{key}")
