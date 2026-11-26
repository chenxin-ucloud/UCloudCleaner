"""共享调度模块：GUI 和 Web 都用此函数执行批量删除。

不依赖 tkinter；通过鸭子类型 log_sink（带 put 方法的对象）输出结构化日志。
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Iterable, List, Optional

from sdk.delete_all_resources import DELETE_OPERATIONS, LIST_CONCURRENCY, get_client


TEST_API_URL = "http://api-test03.ucloudadmin.com"

# 并行模式并发上限：防止 UCloud API 限流
PARALLEL_MAX_WORKERS = 10

# 项目级全局资源（删除函数不区分区域）：并行模式下同项目并发子任务需串行化，避免重复删除
GLOBAL_RESOURCE_NAMES = {"UGN", "PathX", "GlobalSSH", "GlobalRDP"}

# 清理模式合法值
CLEANUP_MODES = ("parallel", "zone_parallel", "serial")

# 模式中文标签（用于日志展示）
MODE_LABELS = {
    "parallel": "并行",
    "zone_parallel": "可用区并行",
    "serial": "串行",
}


def resolve_api_url(env_name: str, explicit: str) -> str:
    """根据环境名解析 base_url：用户显式指定优先，测试环境默认走测试 endpoint。"""
    if explicit and explicit.strip():
        return explicit.strip()
    if env_name == "测试环境":
        return TEST_API_URL
    return ""


def resolve_env_name(base_url: str) -> str:
    """根据环境地址判断环境名：含 test → 测试环境，否则正式环境。"""
    return "测试环境" if "test" in (base_url or "").lower() else "正式环境"


def _resolve_time_filter(tf, now):
    """把 time_filter 结构解析为 (start_ts, end_ts) Unix 秒元组。

    None → (None, None)（不过滤）；preset → (now - value*unit_seconds, None)；
    custom → (int(start_ts), int(end_ts))；未知 mode → (None, None)。
    """
    if not tf:
        return None, None
    mode = tf.get("mode")
    if mode == "preset":
        secs = int(tf["value"]) * (3600 if tf.get("unit") == "hour" else 86400)
        return now - secs, None
    if mode == "custom":
        return int(tf["start_ts"]), int(tf["end_ts"])
    return None, None


def _log(sink, level: str, line: str):
    sink.put({"level": level, "line": line, "ts": time.time()})


def _project_global_lock(registry: dict, guard: threading.Lock, project_id: str) -> threading.Lock:
    """取项目级全局资源锁（不存在则创建）。"""
    with guard:
        lock = registry.get(project_id)
        if lock is None:
            lock = threading.Lock()
            registry[project_id] = lock
    return lock


def _run_subtasks(
    subtasks,
    *,
    public_key: str,
    private_key: str,
    base_url: Optional[str],
    selected_ops,
    log_sink,
    stop_event,
    start_ts,
    end_ts,
    global_locks: dict,
    global_locks_guard: threading.Lock,
    item_limit: int = 1,
):
    """一个 job 内按顺序执行若干子任务。

    zone_parallel 模式下为一个可用区下的全部项目；parallel 模式下为单个 (可用区, 项目)。
    每个子任务创建独立 Client，按 selected_ops 顺序串行执行（资源依赖顺序保留在子任务内部）；
    每个资源类型内部按 item_limit 并发删除列表项（1 = 串行）。
    """
    for loc_name, loc, project_id in subtasks:
        if stop_event.is_set():
            return
        region = loc.get("Region")
        zone = loc.get("Zone")
        _log(log_sink, "INFO", f"[{loc_name}] 子任务开始: 项目 {project_id}")
        try:
            client = get_client(region, project_id, public_key, private_key, base_url)
        except Exception as e:
            _log(log_sink, "ERROR", f"[{loc_name}] 项目: {project_id} 创建客户端失败: {e}")
            continue
        for resource_name, delete_func in selected_ops:
            if stop_event.is_set():
                return
            try:
                if resource_name in GLOBAL_RESOURCE_NAMES:
                    # 项目级全局资源：同项目并发子任务串行化，避免重复删除
                    with _project_global_lock(global_locks, global_locks_guard, project_id):
                        if stop_event.is_set():
                            return
                        delete_func(client, loc_name, region, zone, project_id, stop_event, start_ts, end_ts, item_limit)
                else:
                    delete_func(client, loc_name, region, zone, project_id, stop_event, start_ts, end_ts, item_limit)
            except Exception as e:
                _log(log_sink, "ERROR",
                     f"[{loc_name}] 处理 {resource_name} 时发生错误: {e}")
        _log(log_sink, "INFO", f"[{loc_name}] 子任务完成: 项目 {project_id}")


def run_deletion_core(
    *,
    regions: dict,
    project_ids: List[str],
    public_key: str,
    private_key: str,
    api_url: Optional[str],
    selected_regions: Iterable[str],
    selected_resources: Iterable[str],
    log_sink,
    stop_event,
    time_filter: Optional[dict] = None,
    mode: str = "parallel",
):
    """按子任务（可用区 × 项目）执行删除，支持三种清理模式。

    Args:
        regions: 完整区域 dict（{区域名: {Region, Zone}}，来源可为 region 文件或 SDK GetRegion）
        project_ids: 项目 ID 列表
        public_key/private_key: UCloud API 凭证
        api_url: 自定义 base_url，None 表示用 SDK 默认
        selected_regions: 用户勾选的区域名（regions 的 key 子集）
        selected_resources: 用户勾选的资源名（DELETE_OPERATIONS 名字子集）
        log_sink: 任何带 put(dict) 方法的对象（queue.Queue 或 Task）
        stop_event: threading.Event；置位后尽快退出
        time_filter: 时间过滤结构（None | preset | custom），解析为 (start_ts, end_ts)
        mode: 清理模式，parallel（默认，所有子任务并行）| zone_parallel（可用区间并行）| serial（串行）

    子任务 = (可用区, 项目)。三种模式的差异仅是子任务的调度方式：
    - serial: 子任务一个接一个执行（历史行为，三层循环）
    - zone_parallel: 每个可用区一个线程，区内按项目串行，区与区并行
    - parallel: 每个子任务独立提交线程池，全部并行（池上限 PARALLEL_MAX_WORKERS）

    parallel/zone_parallel 模式下，每个资源类型内部还按 LIST_CONCURRENCY 并发删除列表项
    （如多台 UHost 分批并发删除）；serial 模式列表内保持串行。
    """
    selected_regions = set(selected_regions)
    selected_resources = set(selected_resources)
    filtered_regions = {k: v for k, v in regions.items() if k in selected_regions}
    selected_ops = [op for op in DELETE_OPERATIONS if op[0] in selected_resources]
    base_url = api_url.strip() if api_url and api_url.strip() else None
    now = int(time.time())
    start_ts, end_ts = _resolve_time_filter(time_filter, now)

    _log(log_sink, "INFO", "=" * 60)
    _log(log_sink, "INFO", "开始批量删除资源")
    _log(log_sink, "INFO", f"清理模式: {MODE_LABELS.get(mode, mode)}")
    _log(log_sink, "INFO", "=" * 60)

    # 子任务列表: [(区域名, {Region, Zone}, 项目ID), ...]，顺序与区域文件顺序一致
    subtasks = [
        (loc_name, loc, project_id)
        for loc_name, loc in filtered_regions.items()
        for project_id in project_ids
    ]

    if mode == "serial":
        # 历史行为：region → project → resource 三层串行
        for loc_name, loc, project_id in subtasks:
            if stop_event.is_set():
                _log(log_sink, "INFO", "用户已停止操作")
                break
            region = loc.get("Region")
            zone = loc.get("Zone")
            _log(log_sink, "INFO", f"处理区域: {loc_name} ({region})")
            client = get_client(region, project_id, public_key, private_key, base_url)
            for resource_name, delete_func in selected_ops:
                if stop_event.is_set():
                    break
                try:
                    delete_func(client, loc_name, region, zone, project_id, stop_event, start_ts, end_ts)
                except Exception as e:
                    _log(log_sink, "ERROR",
                         f"[{loc_name}] 处理 {resource_name} 时发生错误: {e}")
    else:
        # 并行模式：zone_parallel 按可用区分组（区内串行），parallel 全部拆散
        if mode == "zone_parallel":
            jobs = [
                [(loc_name, loc, pid) for pid in project_ids]
                for loc_name, loc in filtered_regions.items()
            ]
            pool_size = max(1, min(len(jobs), PARALLEL_MAX_WORKERS))
        else:
            jobs = [[st] for st in subtasks]
            pool_size = max(1, min(len(jobs), PARALLEL_MAX_WORKERS))

        # 项目级全局资源锁注册表（跨线程共享）
        global_locks_guard = threading.Lock()
        global_locks: dict = {}

        executor = ThreadPoolExecutor(max_workers=pool_size)
        try:
            for job in jobs:
                if stop_event.is_set():
                    break
                executor.submit(
                    _run_subtasks, job,
                    public_key=public_key, private_key=private_key, base_url=base_url,
                    selected_ops=selected_ops, log_sink=log_sink, stop_event=stop_event,
                    start_ts=start_ts, end_ts=end_ts,
                    global_locks=global_locks, global_locks_guard=global_locks_guard,
                    # 并行模式：资源列表内也按 LIST_CONCURRENCY 并发删除
                    item_limit=LIST_CONCURRENCY,
                )
        finally:
            # 停止后：已排队未开始的子任务取消；运行中的在检查点收尾
            executor.shutdown(wait=True, cancel_futures=stop_event.is_set())

    _log(log_sink, "INFO", "=" * 60)
    _log(log_sink, "INFO", "批量删除资源完成")
    _log(log_sink, "INFO", "=" * 60)
