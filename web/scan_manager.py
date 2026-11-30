"""资源扫描任务管理：独立于 TaskManager 的扫描通道（SSE 进度 + 会话级缓存）。

与清理任务队列互不阻塞：扫描跑在自己的后台线程里，同一时间最多一个活跃扫描，
新扫描会取代（取消）旧扫描。扫描结果按 (account_id, project_id) 做会话级缓存，
重复勾选同一项目时直接返回缓存，不再发起 describe 探测。
"""

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from sdk.resource_scan import (
    GLOBAL_SCAN_OPERATIONS,
    REGION_SCAN_OPERATIONS,
    scan_project_resources,
)
from web.task_manager import _load_regions_for_env


@dataclass
class Scan:
    scan_id: str
    account_id: str
    env_name: str = "正式环境"
    public_key: str = ""
    private_key: str = ""  # 进终态后由 ScanManager 立刻置空
    base_url: str = ""
    project_ids: List[str] = field(default_factory=list)
    state: str = "running"  # running | done | cancelled
    done: int = 0
    total: int = 0
    errors: int = 0
    hit_regions: Set[str] = field(default_factory=set)
    hit_resources: Set[str] = field(default_factory=set)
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
                "project_ids": list(self.project_ids),
                "started_at": self.started_at,
                "finished_at": self.finished_at,
            }


class ScanManager:
    """单活跃扫描 + 会话级结果缓存。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._active: Optional[Scan] = None
        # (account_id, project_id) -> {"regions": set, "resources": set}
        self._cache: Dict[Tuple[str, str], dict] = {}
        # account_id -> {(region, resource_name)}，返回 150 的服务对
        self._unavailable: Dict[str, Set[Tuple[str, str]]] = {}
        self._history: deque = deque(maxlen=10)

    def _cached_union(self, account_id: str, project_ids: List[str]) -> Tuple[dict, List[str]]:
        """返回 (已缓存项目的并集, 缺失缓存的项目列表)。"""
        with self._lock:
            regions: Set[str] = set()
            resources: Set[str] = set()
            missing = []
            for p in project_ids:
                c = self._cache.get((account_id, p))
                if c is None:
                    missing.append(p)
                else:
                    regions |= c["regions"]
                    resources |= c["resources"]
            return {"regions": sorted(regions), "resources": sorted(resources)}, missing

    def start_scan(self, account: dict, project_ids: List[str], env_name: str) -> Tuple[Optional[Scan], dict]:
        """发起扫描。返回 (scan, cached)。

        scan 为 None 表示全部项目命中缓存，cached 为并集结果；
        否则 Scan 只覆盖缺失缓存的项目，cached 为其余项目的并集（可为空）。
        """
        account_id = account["id"]
        cached, missing = self._cached_union(account_id, project_ids)
        if not missing:
            return None, cached
        scan = Scan(
            scan_id=uuid.uuid4().hex[:8],
            account_id=account_id,
            env_name=env_name,
            public_key=account["public_key"],
            private_key=account["private_key"],
            base_url=account.get("base_url") or "",
            project_ids=missing,
        )
        with self._lock:
            if self._active:
                self._active.stop_event.set()  # 新扫描取代旧扫描
            self._active = scan
        t = threading.Thread(target=self._run, args=(scan,), daemon=True)
        t.start()
        return scan, cached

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
            unavailable = self._unavailable.setdefault(scan.account_id, set())
            per_project = len(unique_regions) * len(REGION_SCAN_OPERATIONS) + len(GLOBAL_SCAN_OPERATIONS)
            scan.total = len(scan.project_ids) * per_project

            for project_id in scan.project_ids:
                if scan.stop_event.is_set():
                    break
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
                with self._lock:
                    self._cache[(scan.account_id, project_id)] = {
                        "regions": set(result["regions"]),
                        "resources": set(result["resources"]),
                    }
            scan.state = "cancelled" if scan.stop_event.is_set() else "done"
        except Exception as e:
            # 扫描内部异常（如区域文件损坏）：记录 error 事件并正常终态
            scan.append_event("error", {"message": str(e)})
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

    def _on_progress(self, scan: Scan, ev: dict) -> None:
        """扫描线程回调：更新聚合状态并把事件写入 SSE buffer。"""
        with scan.cond:
            scan.done += 1
            if ev["status"] == "hit":
                if ev["region"] is not None:
                    scan.hit_regions.add(ev["region"])
                scan.hit_resources.add(ev["resource"])
            elif ev["status"] == "error":
                scan.errors += 1
        scan.append_event("progress", ev)
