"""自动清理流程编排：单活跃 AutoRun 状态机 + 独立清理任务队列。

状态机：scanning → scanned → cleaning → done | cancelled | failed。
- 扫描复用 ScanManager 通道（永远全量新鲜），扫描完成经 on_scan_finished 钩子
  装入命中清单，进入 scanned（待确认，不占模式锁）；
- 清理提交到独立的 TaskManager 实例（复用现有类与 SSE 协议），终态经
  on_task_finished 钩子推进相位；
- scanning/cleaning 期间禁止发起新流程（409）；scanned/终态可发起新流程
  （旧流程清空私钥后进历史）。
"""

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

from sdk.runner_core import resolve_env_name
from web.task_manager import Task, TaskManager, _load_regions_for_env

# 自动流程相位
PHASES = ("scanning", "scanned", "cleaning", "done", "cancelled", "failed")

# 禁止发起新流程的相位（运行中）
_ACTIVE_PHASES = ("scanning", "cleaning")


class AutoConflictError(Exception):
    """流程运行中冲突（HTTP 409）。"""


class AutoStateError(Exception):
    """相位不允许的操作（HTTP 400）。"""


class AutoScopeError(Exception):
    """清理范围越界（HTTP 400）。"""


@dataclass
class AutoRun:
    run_id: str
    account_id: str
    account_name: str
    env_name: str
    api_url: str = ""
    public_key: str = ""
    private_key: str = ""  # 终态或被取代时清空
    project_id: str = ""
    project_name: str = ""  # 展示用项目名（来自前端项目列表）
    phase: str = "scanning"  # scanning | scanned | cleaning | done | cancelled | failed
    scan_id: Optional[str] = None
    task_id: Optional[str] = None
    hit_regions: Set[str] = field(default_factory=set)
    hit_resources: Set[str] = field(default_factory=set)
    hit_counts: Dict[str, dict] = field(default_factory=lambda: {"regions": {}, "resources": {}})
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    error: str = ""

    def to_public_dict(self) -> dict:
        """脱敏视图：不含 private_key。"""
        return {
            "run_id": self.run_id,
            "account_id": self.account_id,
            "account_name": self.account_name,
            "env_name": self.env_name,
            "project_id": self.project_id,
            "project_name": self.project_name,
            "phase": self.phase,
            "scan_id": self.scan_id,
            "task_id": self.task_id,
            "hit_regions": sorted(self.hit_regions),
            "hit_resources": sorted(self.hit_resources),
            "hit_counts": self.hit_counts,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
        }


class AutoCleanupManager:
    """单活跃自动流程 + 独立清理任务队列。"""

    def __init__(self, scan_manager, task_manager: Optional[TaskManager] = None):
        self.scan_manager = scan_manager
        # 独立于手动 TaskManager 的清理通道（复用 TaskManager 类）
        self.task_manager = task_manager or TaskManager(autostart=True)
        self.task_manager.on_task_finished = self._on_task_finished
        self._run: Optional[AutoRun] = None
        self._history: deque = deque(maxlen=10)
        self._lock = threading.Lock()

    # ---------- 状态查询 ----------

    def active(self) -> Optional[AutoRun]:
        return self._run

    def active_phase(self) -> Optional[str]:
        run = self._run
        return run.phase if run else None

    def get(self, run_id: str) -> Optional[AutoRun]:
        with self._lock:
            if self._run and self._run.run_id == run_id:
                return self._run
            for r in self._history:
                if r.run_id == run_id:
                    return r
        return None

    def history(self) -> List[AutoRun]:
        with self._lock:
            return list(self._history)

    # ---------- 流程编排 ----------

    def start_scan(self, account: dict, project_id: str, project_name: str = "") -> AutoRun:
        """发起新自动流程（扫描阶段）。运行中（scanning/cleaning）→ 409。"""
        with self._lock:
            if self._run and self._run.phase in _ACTIVE_PHASES:
                raise AutoConflictError("自动清理进行中")
            if self._run:
                # 旧流程（scanned 或终态）被取代：清空私钥后进历史
                self._run.private_key = ""
                self._history.append(self._run)
            # scan_id 提前生成并写入 run：on_scan_finished 钩子守卫依赖它，
            # 扫描线程可能抢占完成（钩子先于本函数返回触发）
            scan_id = uuid.uuid4().hex[:8]
            run = AutoRun(
                run_id=uuid.uuid4().hex[:8],
                account_id=account["id"],
                account_name=account.get("name", ""),
                env_name=resolve_env_name(account.get("base_url") or ""),
                api_url=account.get("base_url") or "",
                public_key=account["public_key"],
                private_key=account["private_key"],
                project_id=project_id,
                project_name=project_name,
                scan_id=scan_id,
            )
            self._run = run
        scan = self.scan_manager.start_scan(
            account, [project_id], env_name=run.env_name,
            scan_id=scan_id, project_name=project_name,
        )
        return run

    def cancel(self, run_id: str) -> bool:
        run = self.get(run_id)
        if not run or run.phase in ("done", "cancelled", "failed"):
            return False
        if run.phase == "scanning" and run.scan_id:
            return self.scan_manager.cancel(run.scan_id)
        if run.phase == "cleaning" and run.task_id:
            return self.task_manager.stop(run.task_id)
        return False

    def start_cleanup(self, run_id: str, selected_resources: List[str],
                      cleanup_mode: str = "parallel", time_filter=None) -> str:
        """提交清理任务（返回 task_id）。相位/范围校验与相位迁移在同一锁内（原子），
        防止并发提交双删；task_id/phase 先于入队就位，worker 抢占完成时钩子不空转。"""
        if not selected_resources:
            raise AutoStateError("selected_resources 不能为空")
        with self._lock:
            run = None
            if self._run and self._run.run_id == run_id:
                run = self._run
            else:
                for r in self._history:
                    if r.run_id == run_id:
                        run = r
                        break
            if not run or run.phase != "scanned":
                raise AutoStateError("扫描完成并确认后才能开始清理")
            outside = set(selected_resources) - run.hit_resources
            if outside:
                raise AutoScopeError(f"未命中的资源类型: {sorted(outside)}")

            regions_dict = _load_regions_for_env(run.env_name)
            selected_regions = self._map_regions(regions_dict, run)
            task = Task(
                task_id=uuid.uuid4().hex[:8],
                account_id=run.account_id,
                account_name=run.account_name,
                env_name=run.env_name,
                api_url=run.api_url,
                public_key=run.public_key,
                private_key=run.private_key,
                project_ids=[run.project_id],
                selected_regions=selected_regions,
                selected_resources=list(selected_resources),
                time_filter=time_filter,
                cleanup_mode=cleanup_mode,
            )
            run.task_id = task.task_id
            run.phase = "cleaning"
            self.task_manager.submit(task)
        return task.task_id

    # ---------- 钩子 ----------
    # 注意：两个钩子内部会经 _archive 获取 self._lock，必须由独立线程
    # （扫描/任务 worker 的终态路径）调用，禁止在持有 self._lock 时同步调用。

    def on_scan_finished(self, scan) -> None:
        run = self._run
        if not run or run.scan_id != scan.scan_id or run.phase != "scanning":
            return
        if scan.state == "cancelled":
            run.phase = "cancelled"
            run.finished_at = time.time()
            run.private_key = ""
            self._archive(run)
            return
        run.hit_regions = set(scan.hit_regions)
        run.hit_resources = set(scan.hit_resources)
        run.hit_counts = scan.hit_counts
        run.phase = "scanned"

    def _on_task_finished(self, task: Task) -> None:
        run = self._run
        if not run or run.task_id != task.task_id or run.phase != "cleaning":
            return
        if task.state == "succeeded":
            run.phase = "done"
        elif task.state == "failed":
            run.phase = "failed"
            err_lines = [it["line"] for it in task.log_buffer if it.get("level") == "ERROR"]
            run.error = err_lines[-1] if err_lines else f"清理任务 {task.task_id} 失败"
        else:  # stopped
            run.phase = "cancelled"
        run.finished_at = time.time()
        run.private_key = ""
        self._archive(run)

    # ---------- 内部 ----------

    def _archive(self, run: AutoRun) -> None:
        with self._lock:
            if self._run is run:
                self._run = None
            self._history.append(run)

    def _map_regions(self, regions_dict: dict, run: AutoRun) -> List[str]:
        """命中 Region → 该 Region 的全部 LocalName（保持文件顺序）。

        纯全局命中（命中地域为空）→ 环境第一个可用区作为唯一载体：
        全局资源删除与地域无关，恰好执行一遍，避免全可用区无意义扇出。
        """
        names = [name for name, v in regions_dict.items() if v["Region"] in run.hit_regions]
        if not names:
            first = next(iter(regions_dict), None)
            return [first] if first else []
        return names
