"""资源扫描任务管理：独立于 TaskManager 的扫描通道（SSE 进度 + 文本日志）。

与清理任务队列互不阻塞：扫描跑在自己的后台线程里，同一时间最多一个活跃扫描，
新扫描会取代（取消）旧扫描。扫描永远全量新鲜（无任何会话缓存），每个进度事件
派生一条文本日志行，SSE snapshot 携带最近日志用于重连回放。
"""

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

from sdk.resource_scan import (
    GLOBAL_SCAN_OPERATIONS,
    REGION_SCAN_OPERATIONS,
    scan_project_resources,
)
from web.task_manager import _load_regions_for_env

# 日志行格式（扫描阶段运行日志，与清理任务日志同构）
LOG_HIT = "✓ {region} {resource} 命中 {count} 个"
LOG_EMPTY = "- {region} {resource} 无资源"
LOG_UNAVAILABLE = "⏭ {region} {resource} 跳过（服务未部署）"
LOG_SKIPPED = "⏭ {region} {resource} 跳过（已缓存）"
LOG_ERROR = "✗ {region} {resource} 错误: {message}"


@dataclass
class Scan:
    scan_id: str
    account_id: str
    env_name: str = "正式环境"
    public_key: str = ""
    private_key: str = ""  # 进终态后由 ScanManager 立刻置空
    base_url: str = ""
    project_ids: List[str] = field(default_factory=list)
    project_name: str = ""  # 展示用项目名（来自前端项目列表），用于扫描完成日志行
    state: str = "running"  # running | done | cancelled
    done: int = 0
    total: int = 0
    errors: int = 0
    hit_regions: Set[str] = field(default_factory=set)
    hit_resources: Set[str] = field(default_factory=set)
    hit_counts: Dict[str, dict] = field(
        default_factory=lambda: {"regions": {}, "resources": {}}
    )
    result: Optional[dict] = None  # 终态时持有 scan_project_resources 完整返回
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    event_buffer: deque = field(default_factory=lambda: deque(maxlen=2000))
    cond: threading.Condition = field(default_factory=threading.Condition)
    stop_event: threading.Event = field(default_factory=threading.Event)
    subscribers: int = 0

    def append_event(self, event: str, data: dict) -> None:
        with self.cond:
            self.event_buffer.append((event, data))
            self.cond.notify_all()

    def append_log(self, line: str) -> None:
        self.append_event("log", {"line": line, "ts": time.time()})

    def to_public_dict(self) -> dict:
        with self.cond:
            return {
                "scan_id": self.scan_id,
                "state": self.state,
                "done": self.done,
                "total": self.total,
                "errors": self.errors,
                "regions": sorted(self.hit_regions),
                "resources": sorted(self.hit_resources),
                "counts": self.hit_counts,
                "project_ids": list(self.project_ids),
                "started_at": self.started_at,
                "finished_at": self.finished_at,
            }


class ScanManager:
    """单活跃扫描通道（无缓存）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._active: Optional[Scan] = None
        self._history: deque = deque(maxlen=10)
        # 扫描终态回调（AutoCleanupManager 挂接流程推进），worker finally 中调用
        self.on_scan_finished = None

    def start_scan(self, account: dict, project_ids: List[str], env_name: str,
                   scan_id: Optional[str] = None, project_name: str = "") -> Scan:
        """发起一次全量新鲜扫描；新扫描取代（取消）旧扫描。

        scan_id 可由调用方预生成（AutoCleanupManager 在启动线程前写入 run，
        保证终态钩子守卫不空转）。
        """
        scan = Scan(
            scan_id=scan_id or uuid.uuid4().hex[:8],
            account_id=account["id"],
            env_name=env_name,
            public_key=account["public_key"],
            private_key=account["private_key"],
            base_url=account.get("base_url") or "",
            project_ids=list(project_ids),
            project_name=project_name,
        )
        with self._lock:
            if self._active:
                self._active.stop_event.set()  # 新扫描取代旧扫描
            self._active = scan
        t = threading.Thread(target=self._run, args=(scan,), daemon=True)
        t.start()
        return scan

    def get(self, scan_id: str) -> Optional[Scan]:
        with self._lock:
            if self._active and self._active.scan_id == scan_id:
                return self._active
            for s in self._history:
                if s.scan_id == scan_id:
                    return s
        return None

    def cancel(self, scan_id: str) -> bool:
        scan = self.get(scan_id)
        if not scan or scan.state != "running":
            return False
        scan.stop_event.set()
        return True

    def _run(self, scan: Scan) -> None:
        try:
            regions_dict = _load_regions_for_env(scan.env_name)
            unique_regions = list(dict.fromkeys(v["Region"] for v in regions_dict.values()))
            # 150 不可用集合仅本次扫描内传递，不跨扫描持久化（永远全量新鲜）
            unavailable = set()
            per_project = len(unique_regions) * len(REGION_SCAN_OPERATIONS) + len(GLOBAL_SCAN_OPERATIONS)
            scan.total = len(scan.project_ids) * per_project

            for project_id in scan.project_ids:
                if scan.stop_event.is_set():
                    break
                scan.append_log(f"开始扫描项目 {project_id}")
                result = scan_project_resources(
                    public_key=scan.public_key,
                    private_key=scan.private_key,
                    base_url=scan.base_url or None,
                    project_id=project_id,
                    regions=unique_regions,
                    unavailable=unavailable,
                    progress_cb=lambda ev: self._on_progress(scan, ev),
                    stop_event=scan.stop_event,
                )
                scan.result = result
            if scan.stop_event.is_set():
                scan.append_log("扫描已取消")
                scan.state = "cancelled"
            else:
                # 项目信息原样显示项目列表格式：名称 (ID)
                project_part = (
                    f"项目 {scan.project_name} ({scan.project_ids[0]})，"
                    if scan.project_name else ""
                )
                scan.append_log(
                    f"扫描完成：{project_part}命中 {len(scan.hit_regions)} 个地域、"
                    f"{len(scan.hit_resources)} 种资源"
                )
                scan.state = "done"
        except Exception as e:
            # 扫描内部异常（如区域文件损坏）：记录 error 事件并正常终态
            scan.append_event("error", {"message": str(e)})
            scan.append_log(f"扫描异常: {e}")
            scan.state = "done"
        finally:
            scan.finished_at = time.time()
            scan.private_key = ""
            with scan.cond:
                scan.cond.notify_all()
            with self._lock:
                if self._active is scan:
                    self._active = None
                self._history.append(scan)
            cb = self.on_scan_finished
            if cb is not None:
                try:
                    cb(scan)
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception("on_scan_finished 回调异常")

    def _on_progress(self, scan: Scan, ev: dict) -> None:
        """扫描线程回调：更新聚合状态、派生日志行并写入 SSE buffer。"""
        region = ev["region"]
        resource = ev["resource"]
        status = ev["status"]
        with scan.cond:
            scan.done += 1
            if status == "hit":
                count = ev.get("count", 1)
                if region is not None:
                    scan.hit_regions.add(region)
                    scan.hit_counts["regions"].setdefault(region, {})[resource] = count
                    scan.hit_counts["resources"][resource] = (
                        scan.hit_counts["resources"].get(resource, 0) + count
                    )
                else:
                    scan.hit_counts["resources"][resource] = count
                scan.hit_resources.add(resource)
            elif status == "error":
                scan.errors += 1
        scan.append_event("progress", ev)
        # 派生日志行
        label = region or "全局"
        if status == "hit":
            scan.append_log(LOG_HIT.format(region=label, resource=resource,
                                           count=ev.get("count", 1)))
        elif status == "empty":
            scan.append_log(LOG_EMPTY.format(region=label, resource=resource))
        elif status == "unavailable":
            scan.append_log(LOG_UNAVAILABLE.format(region=label, resource=resource))
        elif status == "skipped":
            scan.append_log(LOG_SKIPPED.format(region=label, resource=resource))
        elif status == "error":
            scan.append_log(LOG_ERROR.format(region=label, resource=resource,
                                             message=ev.get("message", "探测失败")))
