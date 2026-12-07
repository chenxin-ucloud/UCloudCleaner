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
- **全部删除函数**（19 个）外层列表获取遇 150 服务未部署**静默跳过**（不打印日志，非 150 异常仍 error）；多阶段函数各阶段独立判定；默认防火墙跳过同样不打印
- `_ipv6gw_json_describe(client, action, params)` — IPv6GW 描述请求统一走**签名 JSON POST**（requests + verify=False，与 SDK 相同的签名算法 `credential.verify_ac`）：公共网关的 IPv6GW 后端按 JSON 类型解析请求体，SDK 表单编码/查询串必然把 Limit/Offset 变成字符串而被拒（230: Can't parse request body；控制台正常是因为它走 JSON 网关），JSON body 传 int 即正常（生产与 test03 网关均支持）；`delete_ipv6gws`（列表 + 属性两处调用）与扫描注册表共用；RetCode 非 0 抛 `"{Action} - {code}: {Message}"` 异常，兼容 `_is_service_unavailable` 的 150 判定
- `_suppress_insecure_warnings()` — 模块导入时全局抑制 urllib3 的 InsecureRequestWarning（对 api.ucloud.cn 的 https 请求不校验证书属预期行为，SDK 自身亦如此），防止每条请求的警告刷屏 Flask 控制台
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
资源存在性扫描（自动清理模式「② 扫描」的数据源），只探测不删除：
- `REGION_SCAN_OPERATIONS` / `GLOBAL_SCAN_OPERATIONS` — (资源名, count_func) 注册表，count_func(client) **返回数量**（非布尔）；镜像 delete 函数的 describe 调用，多阶段函数返回各阶段列表长度之和（如 `_uwan_count` 求和 DescribeCEGateway + DescribePOPGW）
- `scan_project_resources(..., regions, unavailable, progress_cb, stop_event)` — 以 (唯一 Region, 资源类型) 为粒度并发探测（`SCAN_MAX_WORKERS = 10`）；全局资源每项目探测一次（用第一个 Region 的 client）
- 结果 schema：`{"regions": {region: {resource: count}}, "resources": {resource: total_count}, "errors": n}`；hit 进度事件带 `count` 字段；count == 0 等价于旧版「不存在」；**error 进度事件带 `message`（真实异常文本）**，扫描日志据此打印具体原因而非笼统「探测失败」
- 返回 150 的对加入 `unavailable` 集合（复用 `_is_service_unavailable`），**仅单次扫描内传递**（不跨扫描持久化），后续探测发 `skipped` 事件跳过；done 恒精确到达 total（每对要么探测要么 skipped）；unavailable/skipped 不派生日志行（服务未部署的资源类型静默排除，进度事件照发）
- `AUTO_MATCH_EXCLUDED = {"VPC", "Subnet"}` — 默认 VPC/默认子网恒存在，不参与扫描；防火墙存在性按 `DEFAULT_FIREWALL_NAMES` 排除默认防火墙

### `web/` — Flask + native HTML/CSS/JS
Entry point: `web/app.py` → `create_app()`.

**Routes:**
- `GET /api/regions?account_id=<id>` — 按账号解析环境后加载 `region/region.json` 或 `region_test.json`
- `GET /api/resources` — returns `[name for name, _ in DELETE_OPERATIONS]`
- `POST /api/projects` — calls `fetch_project_list()`, returns ordered list
- `POST /api/tasks` — 手动清理提交；校验 payload（incl. optional `cleanup_mode` ∈ parallel/zone_parallel/serial, 缺省 parallel）；**`mode_lock.auto_active()` 时 409 `MODE_CONFLICT`**
- `GET /api/tasks/<id>` / `/stream` / `POST /stop` — 任务查询走 `_find_task()`：**手动与自动两个 TaskManager 都查**（自动任务流才能复用该 SSE 路由）；stop 只停手动任务（自动任务走 `/api/auto/run/<id>/cancel`）
- `GET /api/mode-status` — `{manual_busy, auto_active, auto_phase}`，前端禁用状态的数据源
- `POST /api/auto/scan` — 启动自动流程扫描；body `{account_id, project_id, project_name?}`（project_name 为展示用，随扫描完成日志行输出）；manual_busy 或扫描/清理进行中 → 409；返回 201 `{run_id, scan_id, phase}`
- `GET /api/auto/run/<id>` — 流程快照（phase、hit_regions/hit_resources/hit_counts、task_id、error）
- `POST /api/auto/run/<id>/cleanup` — body `{selected_resources, cleanup_mode, time_filter}`（selected_regions 不接受前端传入，由后端按命中地域映射）；selected_resources 必须 ⊆ 扫描命中 → 否则 400；返回 `{task_id}`
- `POST /api/auto/run/<id>/cancel` — 取消扫描或清理阶段
- `GET /api/scan/<id>` / `GET /api/scan/<id>/stream` / `POST /api/scan/<id>/cancel` — 扫描状态快照 / SSE 进度流 / 取消（不再有 `POST /api/scan` 创建路由——扫描只能经 `/api/auto/scan` 发起）

**Task queue:** `web/task_manager.py` — single worker thread, FIFO serial execution.
- `TaskManager.submit(task)` → returns queue position (0 = immediate)
- `TaskManager.stop(task_id)` — queued tasks removed; running tasks get `stop_event.set()`
- Worker bridges SDK logger (`sdk.delete_all_resources`) to task buffer via `BufferHandler`
- Private key erased in `finally` block after task completion
- `on_task_finished` callback hook: worker `finally` **和 stop() 的排队移除分支**都会触发，wrapped in try/except — 手动 Manager 不再挂缓存失效（扫描缓存已不存在）；自动 Manager 用它推进 AutoRun 相位

**Scan channel:** `web/scan_manager.py` — 独立于 TaskManager 的扫描通道（互不阻塞）
- `ScanManager.start_scan(account, project_ids, env_name, scan_id=None, project_name="")` → `Scan`；新扫描取代（取消）旧扫描；**永远全量新鲜，无任何会话缓存**（自动清理入口必须反映真实状态）；扫描完成日志行含项目信息：`扫描完成：项目 {名称} ({ID})，命中 N 个地域、M 种资源`（无 project_name 时省略项目段）
- 每个 progress/error 事件派生一条文本日志行（`✓ … 命中 N 个` / `- … 无资源` / `✗ … 错误`；unavailable/skipped 静默不打印），阶段开始/完成/取消各一条，存入 `Scan.event_buffer`（deque maxlen 2000）
- `on_scan_finished` callback hook（app.py 挂 AutoCleanupManager.on_scan_finished）在 worker finally 中 try/except 调用；私钥同样在 finally 置空
- `Scan.hit_counts` = `{"regions": {region: {resource: count}}, "resources": {resource: total}}`

**Auto cleanup orchestration:** `web/auto_manager.py` — 单活跃 AutoRun 状态机：`scanning → scanned → cleaning → done | cancelled | failed`
- `AutoCleanupManager(scan_manager, task_manager=None)` — 持独立 TaskManager 实例（复用 TaskManager 类，autostart=True，独立工作线程）
- `start_scan(account, project_id, project_name="")` — scanning/cleaning 中再发起 → `AutoConflictError`(409)；否则旧流程（scanned/终态）清空私钥进历史；project_name 存入 AutoRun（`to_public_dict` 含该字段）并透传 ScanManager
- `start_cleanup(run_id, selected_resources, cleanup_mode, time_filter)` — 相位 != scanned → `AutoStateError`；selection ⊄ 命中 → `AutoScopeError`；区域映射 `_map_regions()`：命中 Region → 该 Region 全部 LocalName（保持文件顺序）；**纯全局命中（命中地域为空）→ 环境第一个可用区作为唯一载体**
- `cancel(run_id)` — 扫描阶段 → ScanManager.cancel；清理阶段 → TaskManager.stop
- 终态（含被取代）都清空 AutoRun.private_key

**Mode lock:** `web/mode_lock.py` — 模式级互斥（前端禁用靠它驱动，后端 409 靠它兜底）
- `manual_busy()` — 手动 Manager snapshot 的 running + pending 非空
- `auto_active()` — auto phase ∈ {scanning, cleaning}（scanned 待确认不占锁）
- `as_dict()` → `{manual_busy, auto_active, auto_phase}`；只做状态查询，不做状态变更

**SSE protocol:** `web/sse.py` — task 流 4 event types: `state`, `log`, `heartbeat`, `end`；scan 流: `snapshot`（连接时刻聚合状态 + counts + **最近 500 条日志**用于重连回放）, `progress`, `log`, `heartbeat`, `end`（终态含最终命中集合与 counts）
- Multi-subscriber via `threading.Condition`
- Log replay: task 流连接时重放前 500 行缓冲
- Heartbeat: every 15s to prevent proxy timeout

**Frontend:** `web/static/index.html` + `app.js` + `style.css`
- 顶部双 tab：手动清理 / 自动清理（active 下划线高亮，localStorage key `ui_mode`）；**模式级互斥**：`GET /api/mode-status` 驱动——一种模式运行时另一模式 **Tab 按钮禁用**（`setTabLocks`），互斥横幅**常驻 topbar header 区域**（无需切换 Tab 即可见），面板/控件禁用保留为兜底；加载、扫描发起、清理提交、tab 切换、任务 SSE state/end 事件后 `refreshModeStatus()`；页面加载恢复的 Tab 若被禁用，自动切到可用 Tab
- 手动 tab：两栏布局（左配置右运行：日志 + 运行中/排队/历史），localStorage 持久化所选账号/项目/区域/资源（never private_key）；折叠日志、自动滚动、清空；全选/取消按钮
- 自动 tab：三步指示器 ① 项目（账号下拉 + 项目单选；选择账号后自动获取项目列表，复用清理模式交互）→ ② 扫描（`POST /api/auto/scan` 携带 project_name → 扫描 SSE，进度显示在按钮「取消扫描 (done/total)」，日志流渲染进 `#auto-log`；项目信息显示在**扫描完成日志行**，原样项目列表「名称 (ID)」格式，不在标题处）→ ③ 清理（清理模式单选平铺 parallel/zone_parallel/serial，与手动一致；时间过滤默认「全部」；danger「开始清理」弹确认框摘要；无独立命中清单区域——命中详情经运行日志查看，清理范围为扫描命中的全部资源类型）
- 清理流程：确认后 `POST /api/auto/run/<id>/cleanup` → 复用 `connectTaskStream()` 渲染清理日志（手动与自动共用同一 SSE 消费函数）→ 终态 GET run 快照 → toast 摘要 + 扫描按钮变「重新扫描」（回到 ②）；清理阶段「运行中」区块显示任务卡并带「停止」按钮（`POST /api/auto/run/<id>/cancel`），scanned（待确认）与终态不占「运行中」区块
- 空态：扫描无命中 → 错误行提示「该项目没有可清理的资源」（开始清理按钮保持禁用）
- 自动侧偏好用独立 localStorage 键（`auto_account_id` / `auto_project_id` / `auto_cleanup_mode`），与手动互不干扰
- 运行日志级别过滤：两个日志头部各带「级别」下拉（`#log-level-filter` / `#auto-log-level-filter`，选项 全部="" / INFO / WARNING / ERROR），**两种清理模式共享同一设置**（state.logLevelFilter + localStorage key `log_level_filter`；`setLogLevelFilter()` 同步两个下拉并 `applyLogLevelFilter()` 按 `.line` 级别类名精确匹配切换 `hidden`，追加时即按当前过滤隐藏）；自动侧阶段行（`appendAutoLogText`）归 INFO 参与过滤
- 日志换行开关：两个日志头部各带「换行」复选框（`#log-wrap-toggle` / `#auto-log-wrap-toggle`，样式与「自动滚动」一致），**两种清理模式共享**（state.logWrap + localStorage key `log_wrap`；`setLogWrap()` 给两个面板切 `.nowrap` 类：`white-space: pre` + `overflow-x: auto` 横向滚动）
- 已移除自动匹配族：`POST /api/scan` 缓存语义、0→1 项目勾选触发扫描、`.auto-hit` 高亮动画、autoChecked/prevAutoChecked 跟踪（被独立自动清理模式取代）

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
