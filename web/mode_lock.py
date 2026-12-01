"""模式级互斥锁：同一时间只允许一种清理模式运行。

只做状态查询（鸭子类型访问两个 manager），不做状态变更——
manual_busy 来自手动 TaskManager 的队列快照，auto_active 来自
AutoCleanupManager 的活跃流程相位。前端禁用靠它驱动，后端 409 靠它兜底。
"""

from typing import Optional

# 占据「自动模式运行中」的相位：扫描与清理都算运行，scanned（待确认）不算
_AUTO_ACTIVE_PHASES = ("scanning", "cleaning")


class ModeLock:
    def __init__(self, manual_manager, auto_manager):
        self._manual = manual_manager
        self._auto = auto_manager

    def manual_busy(self) -> bool:
        """手动队列有运行中或排队中的任务。"""
        snapshot = self._manual.snapshot() or {}
        return bool(snapshot.get("running") or snapshot.get("pending"))

    def auto_active(self) -> bool:
        """自动流程正在扫描或清理（scanned 待确认不占锁）。"""
        return self.auto_phase() in _AUTO_ACTIVE_PHASES

    def auto_phase(self) -> Optional[str]:
        return self._auto.active_phase()

    def as_dict(self) -> dict:
        return {
            "manual_busy": self.manual_busy(),
            "auto_active": self.auto_active(),
            "auto_phase": self.auto_phase(),
        }
