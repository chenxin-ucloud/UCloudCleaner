# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Status

**Web version is the only maintained entry point** (Flask + native HTML/CSS/JS). The legacy tkinter GUI and its macOS .app packaging have been removed.

## Commands

**Run Web version:**
```bash
python3 -m web.app
# Open browser at http://127.0.0.1:8080
```

**Build macOS .app of the Web version (Apple Silicon only):**
```bash
./build.sh
# Output: dist/UCloudCleanerWeb.app
```

**Run tests:**
```bash
pytest -v
```

No linter is configured.

## Architecture

The project has two layers: a shared deletion engine and a Flask-based Web UI.

### `sdk/delete_all_resources.py`
The core deletion engine. Key points:
- `get_client(region, project_id, public_key, private_key, base_url=None)` — constructs the UCloud `Client`; `base_url` is only set for the test environment (`http://api-test03.ucloudadmin.com`)
- `fetch_project_list(public_key, private_key, base_url=None)` — returns project list sorted by `CreateTime` ascending; format `[{"project_id": "...", "name": "...", "create_time": 123}, ...]`
- `DELETE_OPERATIONS` — module-level list of `(resource_name, delete_func)` tuples; Web filters this list based on user selection
- delete 函数统一签名 `(client, loc_name, region, zone, project_id, stop_event=None, start_ts=None, end_ts=None, item_limit=1)`；`item_limit` > 1 时列表内并发删除（`_for_each_concurrent`），多阶段资源（UGN/PathX/IPSecVPN 等）阶段间仍严格顺序
- `logger` has **no handlers at module level** — Web attaches `BufferHandler`; CLI callers call `setup_file_logging()`
- Deletion order matters: UHost → UDisk (15-second wait after UHost to let disks detach) → NATGW → ... → IPv6GW → UAAA → Subnet → VPC

### `sdk/runner_core.py`
Scheduling loop shared by the Web worker:
- `run_deletion_core(..., log_sink, stop_event, mode)` — duck-typed `log_sink` (any object with `put(dict)`)
- `mode`: `parallel`（默认，所有子任务并行）| `zone_parallel`（可用区间并行，区内串行）| `serial`（三层串行）；子任务 = (可用区, 项目)，并发上限 `PARALLEL_MAX_WORKERS = 10`
- 并行模式下，每个 delete 函数内部还按 `LIST_CONCURRENCY = 5` 并发删除资源列表项（`item_limit` 参数，串行模式为 1）
- `GLOBAL_RESOURCE_NAMES`（UGN/PathX/GlobalSSH/GlobalRDP，项目级全局资源）在并行模式下按 `project_id` 加锁串行化，避免重复删除
- `resolve_api_url(env_name, explicit)` — auto-maps "测试环境" + empty URL to `http://api-test03.ucloudadmin.com`

### `sdk/resource_scan.py`
资源存在性扫描（「自动匹配」功能的数据源），只探测不删除：
- `REGION_SCAN_OPERATIONS` / `GLOBAL_SCAN_OPERATIONS` — (资源名, presence_func) 注册表，presence_func(client) 只判断列表非空；镜像 delete 函数的 describe 调用
- `scan_project_resources(..., regions, unavailable, progress_cb, stop_event)` — 以 (唯一 Region, 资源类型) 为粒度并发探测（`SCAN_MAX_WORKERS = 10`）；全局资源每项目探测一次（用第一个 Region 的 client）
- 返回 150 的对加入 `unavailable` 缓存（复用 `_is_service_unavailable`），后续扫描发 `skipped` 事件跳过；done 恒精确到达 total（每对要么探测要么 skipped）
- `AUTO_MATCH_EXCLUDED = {"VPC", "Subnet"}` — 默认 VPC/默认子网恒存在，不参与自动匹配；防火墙存在性按 `DEFAULT_FIREWALL_NAMES` 排除默认防火墙

### `web/` — Flask + native HTML/CSS/JS
Entry point: `web/app.py` → `create_app()`.

**Routes:**
- `GET /api/regions?env=prod|test` — loads `region/region.json` or `region_test.json`
- `GET /api/resources` — returns `[name for name, _ in DELETE_OPERATIONS]`
- `POST /api/projects` — calls `fetch_project_list()`, returns ordered list
- `POST /api/tasks` — validates payload (incl. optional `cleanup_mode` ∈ parallel/zone_parallel/serial, 缺省 parallel), creates `Task`, submits to `TaskManager`
- `GET /api/tasks/<id>/stream` — SSE stream with state + log replay + incremental logs + heartbeat
- `POST /api/scan` — 自动匹配扫描；全部项目命中会话缓存时返回 `{cached: true, regions, resources}`，否则返回 `{scan_id, cached}`（cached 为已缓存项目的并集）
- `GET /api/scan/<id>` / `GET /api/scan/<id>/stream` / `POST /api/scan/<id>/cancel` — 扫描状态快照 / SSE 进度流 / 取消

**Task queue:** `web/task_manager.py` — single worker thread, FIFO serial execution.
- `TaskManager.submit(task)` → returns queue position (0 = immediate)
- `TaskManager.stop(task_id)` — queued tasks removed; running tasks get `stop_event.set()`
- Worker bridges SDK logger (`sdk.delete_all_resources`) to task buffer via `BufferHandler`
- Private key erased in `finally` block after task completion

**Scan channel:** `web/scan_manager.py` — 独立于 TaskManager 的扫描通道（互不阻塞）
- `ScanManager.start_scan(account, project_ids, env_name)` → `(scan, cached)`；新扫描取代（取消）旧扫描
- 结果按 (account_id, project_id) 会话级缓存；150 不可用对按 account 缓存
- 扫描线程进度回调 → `Scan.append_event`；私钥同样在 finally 置空

**SSE protocol:** `web/sse.py` — task 流 4 event types: `state`, `log`, `heartbeat`, `end`；scan 流: `snapshot`（连接时刻聚合状态，不逐条重放历史事件）, `progress`, `heartbeat`, `end`（终态含最终命中集合）
- Multi-subscriber via `threading.Condition`
- Log replay: first 500 buffered lines sent on connection
- Heartbeat: every 15s to prevent proxy timeout

**Frontend:** `web/static/index.html` + `app.js` + `style.css`
- Two-column layout: left config panel, right runtime panel (log + running + pending + history)
- `localStorage` persists: env, public_key, selected projects/regions/resources (never private_key)
- Collapsible log panel, auto-scroll toggle, clear button
- Select-all / select-none buttons for projects, regions, and resources
- 自动匹配：勾选第一个项目自动触发扫描（0→1）；批量勾选用「自动匹配」按钮；扫描中按钮变「取消扫描 (done/total)」；命中项边扫边勾选并高亮（`.auto-hit` 动画）；结果只增量勾选不覆盖手动选择；账号切换取消扫描

### `region/`
- `region.json` — production regions
- `region_test.json` — test regions

Format: JSON array `[{"LocalName": "华北（北京2）可用区B", "Region": "cn-bj2", "Zone": "cn-bj2-02"}, ...]`; loaders convert it to `{LocalName: {Region, Zone}}` preserving file order

Web (`web/task_manager.py`) reads from these files. The CLI (`sdk/delete_all_resources.py`) also reads from `../region/region.json`.

### PyInstaller packaging
`UCloudCleaner.spec` bundles `region/*.json`, `sdk/*.py`, `web/`, `web_launcher.py`. Target: Apple Silicon Mac, macOS 11.0+. Build: `./build.sh` → `dist/UCloudCleaner.app`.

### Config files
- `web/config.json` — optional; keys: `host` (default `"127.0.0.1"`), `port` (default `8080`)
- `web/config.json.example` — template
