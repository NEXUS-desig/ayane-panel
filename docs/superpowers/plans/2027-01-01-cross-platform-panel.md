# 绫音运维面板（Ayane Panel）实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 `ayane-panel` 从零实现一个零依赖 Python 的跨平台（Linux/Windows）服务器运维管理 Web 面板，界面支持简体中文 / English / 日本語。

**Architecture:** Python 3 标准库单进程 HTTP 服务（`ThreadingHTTPServer` + 手写路由/会话/CSRF/WebSocket）+ 平台适配层（`platforms/linux.py`、`platforms/windows.py` 实现同一后端接口）+ 原生 ES Module 单页前端（无构建步骤，自制轻量 VT 终端模拟器）。前端所有文案走 `static/js/i18n-data.js` 词典。

**Tech Stack:** Python ≥ 3.9 仅标准库（Windows 侧用 ctypes / PowerShell / sc / schtasks / netsh / net / docker CLI）；原生 HTML/CSS/ES Modules；测试用 `unittest`（Python）与 `node --test`（仅终端 VT 解析器纯 JS 单测，开发期使用，非运行依赖）。

**Spec:** `docs/superpowers/specs/2027-01-01-cross-platform-panel-design.md`

## Global Constraints

- 运行时零第三方依赖：不得 import 非标准库；前端不得引用 CDN/外部库/构建工具。
- Python ≥ 3.9；本机为 Windows 11 + Python 3.14；`sys.platform` 分支只能在 `ayane_panel/platforms/` 内出现。
- 配置 `config.json`：默认 `host=0.0.0.0`、`port=8098`、`username=admin`、`data_dir=data`、`default_lang=zh`、`default_theme=auto`、`refresh_seconds=2`、`session_hours=12`、`allow_basic_auth=false`；首次启动无配置时生成随机 16 位密码并只在控制台打印一次，存 PBKDF2-HMAC-SHA256 哈希；缺失配置字段用默认值补齐。
- 认证：登录页 + Cookie `ayane_panel_session`（`HttpOnly; SameSite=Lax; Path=/`，HMAC-SHA256 签名 payload `{u,exp,csrf}`）+ 所有非 GET API 必须带 `X-CSRF-Token`；登录失败限速 5 分钟 10 次 → 429。
- 错误响应统一 `{"ok":false,"code":"err.xxx","message":"..."}`；成功 `{"ok":true,"data":...}`。错误码表：`err.bad_request, err.unauthorized, err.forbidden, err.csrf, err.rate_limited, err.not_found, err.unsupported, err.needs_admin, err.invalid_arg, err.op_failed, err.offset_conflict, err.exists, err.not_dir, err.is_dir, err.permission_denied, err.login_failed, err.internal`。
- 命令执行：`subprocess.run/list` 一律 `shell=False`；数值参数（pid/port/signal）强校验；用户输入绝不拼进 PowerShell 脚本字符串；子进程输出按 UTF-8 解码（`errors="replace"`）。
- 视觉令牌：浅色纸底 `#f2eee5`、墨黑 `#0b0b0c`、橙 `#ff6b45` / 深橙 `#a53a17`；深色主题同源；字体 Inter 回退系统无衬线 + 等宽数字；中/英/日切换持久化在 `localStorage["ayane-panel-lang"]`；主题 `localStorage["ayane-panel-theme"]`。
- 所有写操作写审计日志 `data/audit.jsonl`（ts/user/ip/action/target/ok）。
- 本机实测安全边界（spec §5.9）：只允许创建并立即清理唯一命名的临时对象（`AyanePanelTest-<rand>` 计划任务/防火墙规则、HKCU Run 测试值、临时文件）；不停止系统服务、不增删本机用户/组、不切换防火墙总开关、不改 192.168.1.10。
- 提交：在项目目录 `git init`，每个 Task 结束提交一次；不推送到任何远端。

## Review Focus

1. **UTF-8 全线**：中文/日文文件名、进程名、日志内容、终端输出跨帧截断 → 不得乱码或崩溃（文件测试用 CJK 名称；WS 二进制帧 + `TextDecoder(stream:true)`；VT 解析器跨 chunk 转义序列）。
2. **Windows 路径边界**：盘符根 `C:\` 不可删除、路径含空格/中文/正反斜杠、上传目标不存在/同名覆盖、下载中文件被删。
3. **危险/提权操作**：`pid<=0` 或等于面板自身 PID 不可杀；非管理员执行服务/防火墙/用户/计划任务写操作返回 `needs_admin` 而非 500；含空格/引号的命令在计划任务中保持完整。
4. **认证绕过**：未登录访问任意 `/api/*`（除 login/health）返回 401；过期/伪造 Cookie 拒绝；WS 一次性 token 过期/复用拒绝；缺 CSRF 的 POST 返回 403；静态目录穿越 `../` 返回 404。
5. **大负载/并发**：8MB 分片上传偏移错误返回 409 且带当前 offset；大目录 zip 流不落盘且不 OOM；并发请求下 sampler 快照读取不阻塞；WS 大输出不阻塞接收循环。

---

## 文件结构

```
linux windows面板/
├── panel.py                         # 入口 CLI
├── ayane_panel/
│   ├── __init__.py                  # VERSION
│   ├── config.py                    # 配置与 PBKDF2 密码
│   ├── auth.py                      # 会话/HMAC/CSRF/限速/Basic
│   ├── audit.py                     # 审计 JSONL
│   ├── httpd.py                     # Request/Response/Router/服务器/静态/gzip/WS 升级
│   ├── sampler.py                   # 指标采样线程与历史
│   ├── files.py                     # 跨平台文件操作/分片上传/Range/zip 流
│   ├── terminal.py                  # WS 帧编解码 + 终端会话桥接 + 一次性 token
│   ├── platforms/
│   │   ├── __init__.py  base.py  detect.py  parsers.py
│   │   ├── linux.py  windows.py
│   │   ├── pty_linux.py  pty_windows.py
│   └── api/
│       ├── __init__.py              # register_all(router, app)
│       ├── auth_api.py  settings_api.py  system_api.py
│       ├── tasks_api.py  net_api.py  files_api.py  terminal_api.py
├── static/
│   ├── index.html
│   ├── css/panel.css
│   └── js/
│       ├── i18n.js  i18n-data.js
│       ├── api.js  ui.js  charts.js
│       ├── terminal.js              # VT 解析器 + 终端视图（ES module，纯函数可 node 测）
│       ├── app.js                   # 路由 + 外壳 + 登录
│       └── pages/  core.js  files.js  terminal.js  system.js  net.js  settings.js
├── tests/                           # unittest + test_terminal_vt.mjs
├── deploy/                          # ayane-panel.service  install-windows-task.ps1  nginx-example.conf
├── config.example.json  package.json（仅 {"type":"module"}，无依赖）
├── start.bat  start.sh  README.md
```

接口约定（各 Task 的 Interfaces 一致引用）：
- `ayane_panel.platforms.base`：异常 `Unsupported/NeedsAdmin/NotFound/InvalidArg/OpsError`；`Backend` 方法名与参数见 Task 4–9。
- Router handler 签名 `fn(ctx: Ctx) -> Response`；`ctx` 有 `.app`、`.req`、`.query`、`.json`、`.user`、`.ip`；路由在 `api/__init__.py` `register_all(router, app)` 集中注册。
- 写操作 handler 内部调用 `app.audit.log(action, target, ok, user=ctx.user, ip=ctx.ip)`。

---

### Task 1: 项目骨架、配置与密码

**Files:**
- Create: `ayane_panel/__init__.py`, `ayane_panel/config.py`, `panel.py`, `config.example.json`, `package.json`, `tests/__init__.py`, `tests/test_config.py`, `.gitignore`

**Interfaces:**
- Produces: `VERSION = "1.0.0"`；`DEFAULTS: dict`；`class ConfigError(Exception)`；`hash_password(password: str) -> str`；`verify_password(password: str, stored: str) -> bool`；`load_config(path) -> dict`（缺失时自动创建并打印初始密码、返回含 `_generated_password` 临时键的 dict）；`save_config(path, cfg)`；`set_password_cli(path, username=None, password=None) -> None`。

- [ ] **Step 1:** `git init`；写 `.gitignore`（`__pycache__/`, `data/`, `config.json`, `*.pyc`）、`package.json`（`{"name":"ayane-panel","private":true,"type":"module"}`）、`config.example.json`（spec §5.2 字段，`password_hash` 为空串）。
- [ ] **Step 2:** 写失败测试 `tests/test_config.py`：
  - `test_hash_verify_roundtrip`：`h = hash_password("abc12345"); assert h.startswith("pbkdf2_sha256$"); assert verify_password("abc12345", h); assert not verify_password("wrong", h)`
  - `test_hash_salted`：两次 `hash_password("x")` 不相等
  - `test_load_creates_config_with_random_password`：在 tmp 目录 `load_config(p)`，文件存在、权限字段齐全、`cfg["_generated_password"]` 为 16 位且 `verify_password(pw, cfg["password_hash"])` 为真；再 `load_config(p)` 不再含 `_generated_password`
  - `test_load_fills_defaults`：只写 `{"password_hash": hash_password("a")}` 也得到 `port==8098`
  - `test_load_rejects_empty_hash`：`password_hash` 为空/占位 `change-me` 抛 `ConfigError`
  - `test_save_config_permissions`（仅非 Windows）：文件 mode 600
- [ ] **Step 3:** 运行 `python -m unittest tests.test_config -v`，确认 FAIL（模块不存在）。
- [ ] **Step 4:** 实现 `config.py`（`hashlib.pbkdf2_hmac("sha256", ..., salt, 200_000)`，salt 16 字节 `os.urandom`；随机密码用 `secrets.choice` 大小写字母+数字；Windows 权限跳过 chmod；`_generated_password` 写回时剔除）与 `panel.py`（`argparse`: `--host --port --config --data-dir --set-password [user] [--password]`；目前只实现 `--set-password` 并退出；入口残留 `main()` 待 Task 3 接服务器）。
- [ ] **Step 5:** 运行测试通过，`git add -A && git commit -m "feat: project skeleton, config and password hashing"`。

### Task 2: 认证会话、CSRF、限速与审计

**Files:**
- Create: `ayane_panel/auth.py`, `ayane_panel/audit.py`, `tests/test_auth.py`, `tests/test_audit.py`

**Interfaces:**
- Produces: `class Auth(app_secret: bytes, username: str, password_hash: str, session_hours: int, allow_basic: bool=False)`，方法 `authenticate(username, password) -> bool`、`make_session(username) -> dict{cookie, csrf, expires}`、`verify_cookie(value) -> dict|None`、`verify_basic(header) -> str|None`、`verify_csrf(session, header) -> bool`、`check_rate(ip) -> bool`（False=429）、`record_failure(ip)`、`record_success(ip)`、`set_password(new_password)`（更新内存哈希，调用方负责 save_config）。Cookie 名常量 `COOKIE_NAME = "ayane_panel_session"`。
- Produces: `class AuditLog(data_dir: Path)`，方法 `log(action: str, target: str="", ok: bool=True, detail: str="", user: str="", ip: str="")`、`tail(limit: int=200, until: int|None=None) -> list[dict]`（新→旧）。

- [ ] **Step 1:** 写测试 `tests/test_auth.py`：
  - `test_make_and_verify_session`：cookie 可被 `verify_cookie` 解出 `u==username`、`csrf` 非空、`exp > now`
  - `test_verify_cookie_rejects_tamper_and_expiry`：改一位签名 → None；用 `session_hours=-1` 构造的会话 → None；换 secret 验签 → None
  - `test_csrf_mismatch`：`verify_csrf(session, "x")` False、正确的 True；`verify_csrf(session, "")` False
  - `test_basic_auth`：合法 Basic 返回用户名，错误密码 None，格式错误 None，`allow_basic=False` 时 None
  - `test_rate_limit`：同 IP 连续 `record_failure` 10 次后 `check_rate` 为 False；`record_success` 清零；不同 IP 不受影响（用注入时间 `now` 参数或 monkeypatch `time.time`）
  - `test_authenticate`：正确/错误密码
  - `tests/test_audit.py`：`test_log_and_tail_order`（写 3 条，tail 返最新在前且字段齐全）、`test_tail_limit`、`test_survives_corrupt_line`（手动写坏行不抛异常）
- [ ] **Step 2:** 运行确认 FAIL。
- [ ] **Step 3:** 实现 `auth.py`（payload `{"u","exp","csrf"}` → `base64url(json).hex_hmac`；`hmac.compare_digest`；`exp` 用 epoch 秒；限速用 `{ip: deque[timestamps]}` + `threading.Lock`，保留 300s 窗口）与 `audit.py`（`threading.Lock`，`ensure_ascii=False`，UTC ISO 时间；`tail` 读取尾部最多 2MB 倒序解析，坏行跳过）。
- [ ] **Step 4:** 测试通过，提交 `feat: auth sessions, csrf, rate limit and audit log`。

### Task 3: HTTP 核心、路由、静态、认证 API 与应用装配

**Files:**
- Create: `ayane_panel/httpd.py`, `ayane_panel/api/__init__.py`, `ayane_panel/api/auth_api.py`, `ayane_panel/api/settings_api.py`, `tests/test_httpd.py`
- Modify: `panel.py`

**Interfaces:**
- Produces `ayane_panel/httpd.py`：`class Response(status=200, body=b"", headers=None, content_type="application/json; charset=utf-8")`，类方法 `json(data, status=200)`、`ok(data=None)`、`error(code, status=400, message="")`、`redirect(location)`；`class Request`（`method, path, query: dict[str,str], headers, body: bytes, client_ip, json() -> dict`，json 解析失败抛 `InvalidArg`）；`class Ctx`（`app, req, query, json, user: str, ip: str`）；`class Router`：`add(method: str, pattern: str, fn, auth=True, csrf=True)`（pattern 支持 `{name}` 段，匹配到 `ctx.params`；按注册顺序匹配，支持 `*` 通配尾部）；`class PanelApp`：属性 `config, config_path, data_dir, backend, sampler, auth, audit, router, terminal_tokens`；`build_app(config_path: Path) -> PanelApp`；`serve(app, host=None, port=None)`；`class PanelHTTPServer(ThreadingHTTPServer)`（daemon_threads，`allow_reuse_address`）。
- 静态：`/` → `static/index.html`；`/static/...` 映射 `static/` 目录（realpath 必须位于 static 根内，否则 404；`.js` → `text/javascript`，`.mjs` 同，`Cache-Control: no-cache`）；其他未知路径返回 404 JSON（API）或 index.html（前端 hash 路由不需要，未知非 API 路径返回 404 文本）。
- gzip：请求带 `Accept-Encoding: gzip` 且响应体 > 1024 字节且非流式时压缩（`Content-Encoding: gzip`）。
- 认证 API：`POST /api/auth/login {username,password}`（校验限速 → 成功设 Cookie 返回 `{user,csrf}`；失败 401 `err.login_failed`，限速 429）；`POST /api/auth/logout`（清 Cookie）；`GET /api/auth/me` → `{user, csrf, is_admin, hostname, os, version}`；`POST /api/auth/password {current,new}` → 校验 `current`，`new` ≥ 8 位，更新 `app.auth` + `save_config` + 审计 `auth.password`；`GET /api/health`（`auth=False`）→ `{status:"ok", version}`。
- 设置 API：`GET /api/settings` → `{default_lang, default_theme, refresh_seconds, host, port, username, allow_basic_auth}`；`POST /api/settings` 仅允许改 `default_lang`(zh|en|ja)、`default_theme`(light|dark|auto)、`refresh_seconds`(1–30) 并写回 `config.json`，审计 `settings.update`。
- Cookie 解析：`Set-Cookie: ayane_panel_session=<v>; HttpOnly; SameSite=Lax; Path=/; Max-Age=<session_hours*3600>`。
- Basic Auth 仅当 `allow_basic_auth` 且请求带 `Authorization: Basic` 且非浏览器 Cookie 场景时接受（GET 也适用；非 GET 仍要求 CSRF，不满足则 403）。

- [ ] **Step 1:** 写 `tests/test_httpd.py`（`setUp` 用 `tempfile.mkdtemp` 建配置 + `build_app` + 在 `127.0.0.1:0` 起 `PanelHTTPServer` 线程，`tearDown` 关停）：
  - `test_health_no_auth` → 200 `{ok:true,data:{status:"ok"}}`
  - `test_api_requires_auth`：`GET /api/auth/me` 未登录 401 `err.unauthorized`
  - `test_login_wrong_and_right`：错误 401；正确 200 且响应含 `Set-Cookie` 与 `csrf`；带 Cookie 再 `GET /api/auth/me` 200
  - `test_csrf_required_for_post`：登录后不带 `X-CSRF-Token` POST `/api/settings` → 403 `err.csrf`；带上 → 200 且配置已改
  - `test_logout_invalidates`（清 Cookie 后 401）
  - `test_change_password_flow`：改密后旧会话仍有效但旧密码登录失败、新密码登录成功（用独立 app 实例避免污染）
  - `test_static_index_and_traversal`：`GET /` 200 含 `<html`；`GET /static/../config.json` 404；`GET /static/js/i18n.js` 200 `text/javascript`
  - `test_unknown_api_404_json`：`GET /api/nope` → 404 `{ok:false,code:"err.not_found"}`
  - `test_gzip_when_accepted`（响应 >1KB：设置接口或人为大静态文件；断言 `Content-Encoding: gzip` 且解压后为 JSON）
  - `test_rate_limit_login`（可选同一测试里连续 10 次错误后第 11 次 429）
  - `test_query_parse` 与 `test_invalid_json_body_returns_400`
- [ ] **Step 2:** 运行确认 FAIL。
- [ ] **Step 3:** 实现 `httpd.py`（`BaseHTTPRequestHandler` 子类 `Handler`：解析路径/query、读 `Content-Length`（限 128MB，超限 413）、取 `client_ip`（`X-Forwarded-For` 仅信任 `127.0.0.1` 来源？简化：直接用 `self.client_address[0]`）、调用路由；未捕获异常 → 500 `err.internal` 并记录 traceback 到 stderr；`/api/terminal/ws` 在 `do_GET` 里检测 `Upgrade: websocket` 交给 `app.ws_handler`（Task 7 注册，未注册时 404）；`do_POST/do_PUT/do_DELETE` 同理）。实现 `api/__init__.py` `register_all(router, app)`（此时只调 `auth_api.register`、`settings_api.register`）。实现 `server` 启动（`panel.py main()`：`load_config` → `build_app` → 打印初始密码/访问地址 → `serve`）。
- [ ] **Step 4:** 运行 `python -m unittest tests.test_httpd -v` 全绿；手动 `python panel.py` 启动确认（事后杀掉）。
- [ ] **Step 5:** 提交 `feat: http core, router, static serving, auth and settings APIs`。

### Task 4: 平台层基础、解析器、系统指标与采样

**Files:**
- Create: `ayane_panel/platforms/__init__.py`, `base.py`, `parsers.py`, `detect.py`, `linux.py`, `windows.py`, `ayane_panel/sampler.py`, `ayane_panel/api/system_api.py`, `tests/test_parsers.py`, `tests/test_stats_api.py`
- Modify: `ayane_panel/api/__init__.py`

**Interfaces:**
- `base.py`：异常 `Unsupported/NeedsAdmin/NotFound/InvalidArg/OpsError`；`Backend` 基类（文档化全部方法，未实现的默认抛 `Unsupported`）：`os_name/os_label`、`is_admin()->bool`、`current_user()->str`、`static_info()->dict`、`cpu_times()->{"all":(idle,total),"cores":[(idle,total)]}`、`memory()->{"total","used","available","swap_total","swap_used"}`、`loadavg()->list|None`、`disk_usage()->list[dict]`、`disk_io()->dict[dev,(r,w)]`、`net_io()->dict[iface,(rx,tx)]`、`uptime()->float`、`list_processes()/kill_process`、`list_services()/service_action`、`log_sources()/read_log`、`list_tasks()/create_task/task_action`、`list_startup()/startup_toggle`、`list_users()/list_groups()/create_user/delete_user/user_action(username, action, value=None)`（action: `lock|unlock|set_password|add_group|remove_group`）、`docker_status/docker_containers/docker_images/docker_action/docker_logs`、`network_info()/listening_ports()/list_connections`、`firewall_status()/firewall_set_enabled(bool)/firewall_add(rule)/firewall_delete(rid)`、`spawn_terminal(cols,rows)`。
  - 通用结构：process `{pid,ppid,name,user,cpu_percent,mem_percent,mem_rss,status,cmdline}`；service `{name,display_name,status,start_type,description}`（status 归一为 `running|stopped|other`）；task `{id,name,schedule,command,enabled,next_run}`；startup `{id,name,command,source,enabled,can_toggle}`；user `{username,uid,groups,home,shell,description,disabled,admin}`；docker container `{id,name,image,state,status,ports,created}`；network interface `{name,mac,addresses:[{family,address,prefix}],up}`；listening port `{proto,address,port,pid,process}`；firewall `{backend,enabled,default_in,can_toggle,can_add,can_delete,rules:[{id,name,direction,action,protocol,port,enabled}]}`。
- `parsers.py` 纯函数：`parse_proc_stat(text)`、`parse_proc_meminfo(text)`、`parse_proc_net_dev(text)`、`parse_proc_diskstats(text)`、`parse_ss_listen(text)`、`parse_ufw_status(text)`、`parse_crontab(text)`、`parse_passwd(text)`、`parse_group(text)`、`parse_netstat_windows(text)`、`normalize_win_firewall(json_text, profile_text="")`。
- `detect.py`：`get_backend() -> Backend`。
- `sampler.py`：`class Sampler(backend, interval=2.0)`，`start()/stop()/set_interval(s)`、`snapshot() -> dict`（见下）、`capabilities() -> dict`。
- `system_api.py` 路由：`GET /api/capabilities`、`GET /api/stats`、`GET /api/processes`、`POST /api/processes/kill`、`GET /api/services`、`POST /api/services/action`、`GET /api/logs/sources`、`GET /api/logs/read`（本 Task 先注册 stats/capabilities；进程/服务/日志路由在 Task 5 补全）。

- snapshot 结构（`/api/stats` data）：
```json
{"ts": 1790000000.0, "host": {"hostname","os","os_label","version","kernel","arch","cpu_model","cpu_count","boot_time","is_admin","user"},
 "cpu": {"percent": 0.0, "per_core": [0.0], "count": 4, "model": "..."},
 "memory": {"total","used","available","percent"},
 "swap": {"total","used","percent"},
 "load": [0.1,0.2,0.3],
 "uptime": 12345.0,
 "disks": [{"mount","device","fstype","total","used","free","percent"}],
 "disk_io": {"read_bps": 0.0, "write_bps": 0.0},
 "network": {"rx_bps": 0.0, "tx_bps": 0.0, "interfaces": [{"name","rx_bps","tx_bps","rx_total","tx_total"}]},
 "top_processes": [process...最多 5],
 "history": {"ts":[...], "cpu":[...], "mem":[...], "rx":[...], "tx":[...], "disk_r":[...], "disk_w":[...]}}
```
  - 历史保留最近 300 点（约 10 分钟）；`Sampler.snapshot()` 读锁内拷贝，不触发采样。
  - CPU 百分比：两次 `cpu_times()` 差 `(Δtotal-Δidle)/Δtotal*100`，首次为 0；内存 percent = used/total；速率 = Δbytes/Δt。Windows 网卡/磁盘计数缺失时对应为 0。

- [ ] **Step 1:** 写 `tests/test_parsers.py`，含真实样例片段：
  - `parse_proc_stat("cpu  100 0 50 800 20 0 10 0 0 0\ncpu0 50 0 25 400 10 0 5 0 0 0\ncpu1 50 0 25 400 10 0 5 0 0 0\n")` → `all==(800, 980)`（idle= idle+iowait=800+20？按实现定义：idle 计 idle+iowait，total= user+nice+system+idle+iowait+irq+softirq+steal）断言语义一致即可，测试按明确公式写死：all=(820, 1000+160+... ) — 实现者在测试中写死确定值。
  - `parse_proc_meminfo`：`MemTotal: 16384000 kB` 等 → bytes 正确、available 优先 `MemAvailable`、无则 free+buffers+cached。
  - `parse_proc_net_dev`、`parse_proc_diskstats`（sectors×512）、`parse_ss_listen`（tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=123,fd=3)) → `{proto:"tcp",address:"0.0.0.0",port:22,pid:123,process:"sshd"}`、IPv6 `[::]:80`）、`parse_ufw_status`（`Status: active` + 编号规则行、`22/tcp ALLOW IN Anywhere`）、`parse_crontab`（注释/空行跳过、`@reboot`、`*/5 * * * * cmd`）、`parse_passwd`/`parse_group`、`parse_netstat_windows`（`TCP 0.0.0.0:135 0.0.0.0:0 LISTENING 1234` 与 IPv6）、`normalize_win_firewall`（2 条 JSON + profile 文本）。
- [ ] **Step 2:** 运行确认 FAIL。
- [ ] **Step 3:** 实现 `parsers.py` 与 `base.py`。
- [ ] **Step 4:** 实现 `linux.py` 指标部分（`/proc/stat`、`/proc/meminfo`、`/proc/loadavg`、`/proc/uptime`、`/proc/net/dev`、`/proc/diskstats`、`os.statvfs` 遍历 `/proc/mounts` 过滤伪文件系统、`platform`/`/etc/os-release`、`/proc/cpuinfo`）与 `windows.py` 指标部分（`ctypes`: `GetSystemTimes`（FILETIME→idle/kernel/user，kernel 含 idle）、`GlobalMemoryStatusEx`、`GetTickCount64`、`GetDiskFreeSpaceExW` + `GetLogicalDrives` + `GetDriveTypeW`、`GetIfTable2` via `iphlpapi.dll`（失败时网络速率为 0）、`platform`/`winreg` 读 OS 版本、`IsUserAnAdmin`、`GetUserNameW`）。`linux.py`/`windows.py` 其它方法此 Task 先不实现（继承抛 `Unsupported`）。
- [ ] **Step 5:** 实现 `sampler.py`、`detect.py`、`system_api.py`（capabilities 返回 `{module: {available: bool, reason?: "needs_admin"|"not_installed"}}`，模块键：`processes, services, logs, tasks, startup, users, docker, network, firewall, terminal, files, metrics`；静态能力判断：metrics 恒 true；需要提权的模块非管理员时 `available:true` 但写操作会 `needs_admin`，只把 `terminal`/`docker` 等真正可能不可用的标 `available:false`+reason）。
- [ ] **Step 6:** 写 `tests/test_stats_api.py`：`test_stats_requires_auth`、`test_stats_structure`（登录后轮询最多 3 秒直到 `cpu` 字段出现，断言顶层 key 完整、`disks` 非空、`memory.total>0`，`len(history["cpu"])>=1`）、`test_capabilities_keys`。
- [ ] **Step 7:** 运行全部测试通过；本机起服务 curl `/api/stats` 人工确认 Windows 数值合理；提交 `feat: platform layer, parsers, system metrics sampler and stats API`。

### Task 5: 进程、服务、日志（双平台 + API）

**Files:**
- Modify: `ayane_panel/platforms/linux.py`, `windows.py`, `ayane_panel/api/system_api.py`
- Create: `tests/test_processes_services_logs.py`

**Interfaces:**
- Linux：进程读 `/proc/[pid]/stat,status,cmdline`（`getconf CLK_TCK` 或 `os.sysconf("SC_CLK_TCK")`、`/proc/[pid]/comm`；CPU% 用内部上次 `{pid:(times,total_jiffies,ts)}` 差值，首次 0；mem_rss 来自 statm×pagesize）；`kill_process(pid, force)` `os.kill(pid, SIGKILL if force else SIGTERM)`（pid<=0 或 ==os.getpid() 抛 InvalidArg）；服务 `systemctl list-units --all --type=service --output=json --no-pager` + `list-unit-files --type=service --output=json` 合并（status: active→running，inactive/failed→stopped；start_type enabled/disabled/static）；`service_action` 白名单 action 调 `systemctl <action> <name>`，非 root 抛 `NeedsAdmin`；日志源：`journal:all`（`journalctl --no-pager -n N -o short-iso`，可选 `-p` 级别映射 0-3 error / 4 warning / 5-7 info）与存在的 `/var/log/{syslog,messages,auth.log,nginx/access.log,nginx/error.log}`（`file:<path>` 读尾部 256KB）；查询过滤大小写不敏感。
- Windows：进程通过 PowerShell `Get-CimInstance Win32_Process | Select ProcessId,ParentProcessId,Name,CommandLine,WorkingSetSize,KernelModeTime,UserModeTime | ConvertTo-Json -Compress`（单次调用，缓存 0.5s 内复用；CPU% = Δ(kernel+user 100ns)/Δwall/核数→ 以 100ns 为单位 /1e7/Δt*100 归一化，首次 0；user/status 字段 `Get-Process -Id` 合并太重 → 简化：user 留空 "SYSTEM"/""，status 留 "running"）；`kill_process` 用 `taskkill /PID <pid> [/F]`（先校验 int>0 且非自身 PID 且 ≠4）；服务 `Get-Service | Select Name,DisplayName,Status,StartType | ConvertTo-Json -Compress`，`service_action`：`Start-Service/Stop-Service/Restart-Service/Set-Service -StartupType Automatic|Manual`（`-Name` 参数以单引号转义 `'`→`''`）；非管理员抛 `NeedsAdmin`；日志源：`win:System|Application|Security`（`Get-WinEvent -LogName X -MaxEvents N | Select TimeCreated,LevelDisplayName,ProviderName,Message | ConvertTo-Json -Compress`），查询在 Python 端过滤。
- 辅助：`_ps_json(script: str, timeout=20)` 统一在 `windows.py`，`powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; <script>"`，返回解析后的 JSON；`_ps_quote(s) -> "'" + s.replace("'", "''") + "'"`。
- API（`system_api.py`）：`GET /api/processes?query=&sort=cpu|mem|pid|name&limit=200`；`POST /api/processes/kill {pid, force?}`（审计 `process.kill`）；`GET /api/services?query=`；`POST /api/services/action {name, action}`（action ∈ start/stop/restart/enable/disable，审计 `service.<action>`）；`GET /api/logs/sources`；`GET /api/logs/read?source=&limit=200&query=&level=`。

- [ ] **Step 1:** 写测试 `tests/test_processes_services_logs.py`（`unittest.mock.patch` 平台函数；当前系统是 Windows，实机只读断言）：
  - `test_ps_quote_escapes_single_quotes`：`_ps_quote("a'b") == "'a''b'"`
  - `test_kill_rejects_invalid_pid`：pid 0 / -1 / 自身 PID 抛 `InvalidArg`
  - `test_processes_api_shape`（真机只读：登录后 `GET /api/processes?limit=20` 返回 ≥1 条且含字段；含 `python` 进程）
  - `test_services_api_shape`（真机只读：`GET /api/services` 有 name/status；status ∈ running/stopped/other）
  - `test_logs_sources_and_read`（真机只读：`GET /api/logs/sources` 非空；读第一个源 `limit=5` 返回 list[str]）
  - `test_create_task_validation_like`（无效 action 400 等不在此 Task）
  - mock 测试：`test_service_action_whitelist`（非法 action 抛 `InvalidArg`，不调子进程）；`test_non_admin_raises_needs_admin`（patch `is_admin`→False）。
- [ ] **Step 2:** 实现 + 跑通（`python -m unittest tests.test_processes_services_logs -v`），提交 `feat: processes, services and logs on Windows and Linux`。

### Task 6: 文件管理（后端 + API）

**Files:**
- Create: `ayane_panel/files.py`, `ayane_panel/api/files_api.py`, `tests/test_files.py`
- Modify: `ayane_panel/api/__init__.py`

**Interfaces:**
- `files.py`：
  - `roots() -> list[str]`（Windows 存在的盘符 `C:\`；POSIX `["/"]`）
  - `list_dir(path, show_hidden=True) -> {"path","parent","entries":[{"name","path","is_dir","size","mtime","mode"}]}`（entries 目录在前按名排序；`parent` 根为 None；权限错误抛 `OpsError`/`err.permission_denied`）
  - `search(root, query, limit=100) -> list[dict]`（BFS 限深 8 层，跳过无权限）
  - `read_text(path, max_bytes=2_000_000) -> {"content","truncated","size"}`（二进制含 NUL 抛 `InvalidArg err.not_text`）
  - `save_text(path, content)`、`mkdir(path)`、`new_file(path)`、`delete_paths(paths: list[str])`（拒删根/盘符根；rmtree 目录）、`rename(src, dst)`、`chmod(path, mode_str)`（八进制字符串 `755`；仅 POSIX，Windows 抛 `Unsupported`）
  - 上传：`UploadManager(data_dir)` 方法 `init(dirp, name, size, overwrite=False) -> {"id","offset","part"}`；`chunk(uid, offset, data: bytes) -> {"offset": int}`（偏移不等于现状抛 `OffsetConflict(expected_offset)` → HTTP 409 `err.offset_conflict` + data `{offset}`；超出 size 抛 InvalidArg；写满后 `os.replace` 到目标，同名且 `overwrite=False` 在 init 时抛 `Exists` → 409 `err.exists`；临时文件名 `.ayane-upload-<id>.part`）；`cancel(uid)`；`get(uid)`；注册表持久化 `data/uploads.json`（线程锁）。`list_dir`/`search` 隐藏 `.ayane-upload-*.part`。
  - 下载：`download_range(path, range_header) -> (status, headers, iterator, content_length)`（无 Range → 200；`bytes=a-b`/`bytes=a-`/`bytes=-n` → 206 + `Content-Range`；越界 → 416 + `Content-Range: bytes */total`）；`zip_stream(dirpath)` 生成器（不落盘；`zipfile.ZipFile` 写入不可 seek 的 `_StreamSink(fileobj=queue)`，后台线程写入队列，生成器 yield chunk；跳过符号链接与 `.ayane-upload-*.part`；空目录也生成 zip）。
- API（`files_api.py`；`POST /api/files/upload/chunk?id=&offset=` 为 `application/octet-stream` 原始体，上限 32MB/次，返回值 JSON）：
  `GET /api/files/list?path=`, `GET /api/files/roots`, `GET /api/files/read?path=`, `POST /api/files/save {path, content}`, `POST /api/files/mkdir {path}`, `POST /api/files/newfile {path}`, `POST /api/files/delete {paths}`, `POST /api/files/rename {src, dst}`, `POST /api/files/chmod {path, mode}`, `GET /api/files/search?path=&q=`, `POST /api/files/upload/init {dir, name, size, overwrite}`, `POST /api/files/upload/chunk?id=&offset=`, `POST /api/files/upload/cancel {id}`, `GET /api/files/download?path=`（支持 Range，`Content-Disposition: attachment; filename*=UTF-8''...`），`GET /api/files/download-dir?path=`（`application/zip`、`Content-Disposition` 带 `<目录名>.zip`）。写操作全部审计（`file.save/mkdir/newfile/delete/rename/chmod/upload`）。

- [ ] **Step 1:** 写 `tests/test_files.py`：
  - `test_list_dir_sorted_and_cjk_name`：建 `子目录/`、`文件 中文.txt`、`.hidden` → 目录在前；name 保真
  - `test_read_save_and_binary_reject`：保存后读回；写 `\x00` 文件 → read 抛 InvalidArg
  - `test_delete_refuses_root`：`delete_paths(["/"])` 或 Windows `["C:\\"]` 抛 InvalidArg
  - `test_rename_mkdir_newfile_delete` 基本流程
  - `test_upload_chunked_and_resume`：7MB 文件按 3 次（3MB+2MB+2MB）传完，sha256 相等；中途 `init` 返回已有 offset；错误偏移抛 `OffsetConflict` 且 `expected_offset` 正确；`.part` 不在 `list_dir` 中
  - `test_upload_cancel_removes_part`；`test_upload_exists_requires_overwrite`
  - `test_download_range_cases`：`bytes=0-3`→206 长度 4、`bytes=5-`、`bytes=-4`、`bytes=999999-`→416、无 Range→200
  - `test_zip_stream_valid_and_skips_parts`：目录树 3 文件 + `.ayane-upload-x.part` + 空子目录 → 收集字节用 `zipfile.ZipFile(io.BytesIO(...))` 打开，含 3 文件 + 空目录条目，不含 .part
  - `test_chmod_posix_only`（Windows 跳过断言 Unsupported）
  - `test_api_requires_auth_and_upload_roundtrip`：未登录 `/api/files/list` 401；登录后走 API 完成 init→chunk→list 可见（临时目录在 `tempfile` 下，测完删）
- [ ] **Step 2:** 实现 `files.py`（核心算法：不可 seek 的 zip 输出 → 后台线程把 `zipfile` 写到 `queue.Queue`，生成器读出；`_StreamSink` 实现 `write()/flush()/tell()` 丢 `tell` 返回值给 zipfile 记录偏移即可）与 `files_api.py`，`register_all` 加入。
- [ ] **Step 3:** 全绿提交 `feat: file manager with chunked upload, range download and zip stream`。

### Task 7: 网页终端（Linux pty / Windows ConPTY + WebSocket）

**Files:**
- Create: `ayane_panel/platforms/pty_linux.py`, `pty_windows.py`, `ayane_panel/terminal.py`, `ayane_panel/api/terminal_api.py`, `tests/test_terminal.py`
- Modify: `platforms/linux.py`（`spawn_terminal`）、`windows.py`（`spawn_terminal`）、`httpd.py`（WS 升级钩子）、`api/__init__.py`

**Interfaces:**
- 统一会话对象：`spawn_terminal(cols:int, rows:int)` 返回对象方法 `read(timeout: float=0.1) -> bytes|None`（None 表示暂无数据；会话结束返回 `b""`）、`write(data: bytes)`、`resize(cols, rows)`、`close()`、`exit_code -> int|None`、`mode -> str`（`"pty"` / `"conpty"` / `"pipe"`）。
  - `pty_linux.py`：`os.forkpty()` + `execvp($SHELL or /bin/bash)`，环境 `TERM=xterm-256color`、`LANG=C.UTF-8`；`fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))`；非阻塞读 + `select`。
  - `pty_windows.py`：ctypes ConPTY：`CreatePipe`×2、`CreatePseudoConsole(size, in_read, out_write, 0, &hpc)`、`STARTUPINFOEXW` 属性 `PROC_THREAD_ATTRIBUTE_PSEUDO_CONSOLE`、`CreateProcessW` 启动 `powershell.exe -NoLogo`（或 `cmd.exe`，可通过 config `terminal_shell` 覆盖），关闭不需要的句柄端；`ReadFile` 循环线程输出到内部 `queue.Queue`（`read(timeout)` 取队列，EOF 后返回 `b""`）；`resize` 调 `ResizePseudoConsole`；`close` `TerminateProcess` + `ClosePseudoConsole`。任何 ctypes 失败回退 `PipeTerminal`：`subprocess.Popen(["powershell.exe","-NoLogo","-NoProfile","-Command","-"], stdin=PIPE, stdout=PIPE, stderr=STDOUT)` 逐行写/读，`mode="pipe"`。
- `terminal.py`：
  - WebSocket 工具：`ws_handshake(rfile, wfile, headers) -> bool`（`Sec-WebSocket-Accept = b64(sha1(key + GUID))`）；`class WSConn`：`recv() -> tuple[opcode:int, payload:bytes] | None`（处理分片、掩码、ping→自动 pong、close）、`send_binary(bytes)`、`send_text(str)`、`close(code=1000)`。
  - `class TokenStore`：`issue(session_csrf: str) -> str`（`secrets.token_urlsafe(24)`，60 秒过期，一次性）、`consume(token) -> bool`。
  - `serve_terminal(handler, ctx)`：从 query 取 `token, cols, rows`，校验 token（无效 401）→ handshake → `backend.spawn_terminal(cols, rows)`（失败发送 `{"type":"error","code":...}` 并关闭）→ 发送文本 `{"type":"ready","mode":...}` → 循环：读线程把 PTY 输出放进 `queue.Queue`，连接线程 `queue.get(timeout=0.05)` 有数据 `send_binary`；同时用 `select`/短超时从 socket 读客户端文本帧 JSON：`in`→`write(data.encode())`、`resize`→`resize(int)`、`ping`→发送 `{"type":"pong"}`；超过 30 分钟无输入关闭；结束发送 `{"type":"exit","code":N}` 并关闭会话。
  - HTTP API：`POST /api/terminal/token`（需登录+CSRF）→ `{token, expires_in: 60}`；WS 路径 `/api/terminal/ws`（`Router` 不匹配，由 `httpd` 检测 `Upgrade: websocket` 且 `app.ws_handlers["/api/terminal/ws"]` 处理）。
  - `httpd.py` 增加 `app.ws_handlers: dict[str, callable]` 与 `do_GET` 里的升级分支（校验路径存在否则 404；调 `ws_handlers[path](handler)`）。
- 测试 `tests/test_terminal.py`：
  - `test_ws_accept_header`：固定 key `dGhlIHNhbXBsZSBub25jZQ==` → 期望 accept `s3pPLMBiTxaQ9kYGzzhZRbK+xOo=`（RFC6455 样例）
  - `test_ws_frame_roundtrip`：用 `socketpair` 模拟客户端帧（掩码文本 "你好"、二进制、分片两帧、ping）验证 `WSConn.recv()` 还原；`send_text` 输出帧首字节 `0x81`、长度编码正确
  - `test_token_store_one_time_and_expiry`：consume 一次 True 第二次 False；伪造过期（注入 now）False
  - `test_spawn_terminal_windows_live`（`sys.platform=="win32"` 才跑，实机）：ConPTY 或 pipe 启动，`write(b"echo AYANE_PANEL_OK\r\n")`，3 秒内累积输出包含 `AYANE_PANEL_OK`，`close()` 后不挂起
  - `test_ws_terminal_api_live`（win32）：登录 → token → 用原始 socket 做 WebSocket 握手收 `{"type":"ready"}` → 发 `{"type":"in","data":"echo HI\r\n"}` → 收到二进制帧累积含 `HI` → 用过期/重复 token 再连被拒（HTTP 401）
- 实现后 `python -m unittest tests.test_terminal -v` 通过；提交 `feat: web terminal via pty and Windows ConPTY over WebSocket`。

### Task 8: 计划任务、启动项、用户与组

**Files:**
- Modify: `ayane_panel/platforms/linux.py`, `windows.py`
- Create: `ayane_panel/api/tasks_api.py`, `tests/test_tasks_startup_users.py`
- Modify: `ayane_panel/api/__init__.py`

**Interfaces:**
- 任务创建数据：`{"name","type":"once|daily|weekly|boot|logon","time":"HH:MM"|None,"date":"YYYY-MM-DD"|None,"weekdays":[0..6]|None,"command":"..."}`；校验：名称 `^[\w\u4e00-\u9fff .\-]{1,64}$`、time `HH:MM` 24h、date 合法、weekdays 1..7 个 0-6、command 非空 ≤ 1024。
  - cron 转行（Linux）：`once` → `M H D M *`（date 拆月日）、`daily` → `M H * * *`、`weekly` → `M H * * <0,1..>`（0=周日）、`boot` → `@reboot`；追加 `# ayane:<name>` 注释行；写入通过 `crontab -l` 读取 + 替换同名块（`# ayane:<name>` 起两行）或追加 + `crontab -` stdin；非 root 且 crontab 属于当前用户也可写（面板运行账号自己的 crontab）。
  - `list_tasks`：解析用户 crontab 的 `# ayane:<name>` 块（id=`cron:<name>`）以及其它普通 cron 行（id=`cron:line:<n>`，`can_action` 仅 ayane 块）；`task_action(id, action)`：enable/disable 对 ayane 块加/去注释前缀 `#OFF# `，run 执行 command（`/bin/sh -c`？不——用 `shlex.split` + `subprocess.Popen`，避免 shell；解析失败抛 InvalidArg），delete 删除块。
  - Windows：`list_tasks` PowerShell `Get-ScheduledTask | Where-Object {$_.TaskPath -eq '\\'} | ForEach-Object {[pscustomobject]@{Name=$_.TaskName;State=[string]$_.State;Command=($_.Actions | ForEach-Object {$_.Execute + ' ' + $_.Arguments}) -join '; ';Trigger=($_.Triggers | ForEach-Object {$_.CimClassName}) -join ','}} | ConvertTo-Json -Compress`，id=`win:<Name>`，enabled = State -ne 'Disabled'；`create_task` → `schtasks /Create /TN <name> /TR <command> /F` + `/SC ONCE /SD <MM/DD/YYYY> /ST HH:MM` | `DAILY /ST` | `WEEKLY /D MON,.. /ST` | `ONSTART` | `ONLOGON`；`task_action`：enable `/Change /TN x /ENABLE`、disable `/DISABLE`、run `/Run`、delete `/Delete /F`。
- 启动项：
  - Linux `list_startup`：`systemctl list-unit-files --type=service --state=enabled --no-pager --no-legend`（`id=systemd:<unit>`、`can_toggle=True`）+ `~/.config/autostart/*.desktop`（解析 Name/Exec，`id=autostart:<file>`，`can_toggle=False`）+ `/etc/rc.local` 内容条（`id=rc.local`，`can_toggle=False`）；`startup_toggle` 仅 systemd（非 root → NeedsAdmin）。
  - Windows：`winreg` 读 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`（`id=run:hkcu:<name>`，`can_toggle=True`，可 delete）；`HKLM` 两处（Run、Run、WOW6432Node）只读（`id=run:hklm...:<name>`，`can_toggle=False` 非管理员，管理员可删？决定：`can_toggle=True` 且删除需管理员）；`startup_toggle(id, enable)`：enable 仅支持"存在性"层面——Windows 启动项没有停用概念，所以改为动作语义 `startup_toggle(id, enable=False)` 即删除值，`enable=True` 不支持抛 InvalidArg；启动文件夹 `shell:startup` 只读列表；另有计划任务 ONLOGON 只读不重复列（任务页已有）。
- 用户：
  - Linux `list_users`：`pwd.getpwall()`（过滤 nologin 仍显示但 disabled 按 shell 含 nologin/false 判定）；groups `grp.getgrall()`；`admin` = 属于 sudo 或 wheel 组；`uid` 数字。写：`create_user` → `useradd -m -s /bin/bash [-G sudo] username` + `chpasswd` 经 stdin；`delete_user` → `userdel -r`（拒删 uid 0 与自身）；`user_action`: lock `usermod -L`、unlock `usermod -U`、set_password `chpasswd`、add_group `usermod -aG`、remove_group `gpasswd -d`。均需 root → 否则 NeedsAdmin。
  - Windows：`Get-LocalUser | Select Name,Enabled,Description,LastLogon | ConvertTo-Json`；组 `Get-LocalGroup | ForEach-Object { $g=$_; $m=(Get-LocalGroupMember -Group $g.Name -ErrorAction SilentlyContinue | ForEach-Object {$_.Name}); [pscustomobject]@{Name=$g.Name;Members=@($m)} } | ConvertTo-Json -Depth 3 -Compress`；`admin` = 属于 Administrators；`uid` 留空；写：`New-LocalUser -Name 'x' -Password (ConvertTo-SecureString 'pw' -AsPlainText -Force) [-Description]`、`Add-LocalGroupMember -Group Administrators`、`Remove-LocalUser`、`Disable-LocalUser/Enable-LocalUser`、`Set-LocalUser -Password`、`Add-LocalGroupMember/Remove-LocalGroupMember -Group ... -Member ...`；均非管理员 → NeedsAdmin。
- API：`GET /api/tasks`、`POST /api/tasks`、`POST /api/tasks/action {id, action}`；`GET /api/startup`、`POST /api/startup/toggle {id, enable}`；`GET /api/users` → `{users, groups}`、`POST /api/users {username,password,admin,description}`、`POST /api/users/action {username, action, value}`。全部审计。密码字段不写审计 detail。

- [ ] **Step 1:** 测试 `tests/test_tasks_startup_users.py`：
  - `test_cron_line_generation`：5 种类型 → 期望 cron 行字符串精确相等（含 weekly `1,3` 与 `0` 周日）
  - `test_cron_crontab_edit_roundtrip`（在临时文件/注入 fake crontab 文本，纯函数 `upsert_cron_block(text, name, lines)` / `remove_cron_block` 抽出到 `platforms/parsers.py` 便于伪平台测试；Linux 分支用 mock `subprocess`）
  - `test_validate_task_data`（非法 time/date/weekdays/名称/空 command 抛 InvalidArg）
  - `test_windows_create_task_argv`（mock `_run` 捕获 argv：daily 10:30 → 含 `/SC DAILY /ST 10:30 /TN 名 /TR "echo a b"`；含单引号/中文名不丢参数）
  - `test_windows_startup_read_hkcu`（实机只读：`list_startup()` 返回 list，每条含 id/name/source/enabled；若存在 `AyanePanelTest-*` 则不在正常情况出现）
  - `test_windows_tasks_and_users_readonly_live`（win32：`GET /api/tasks` 返回 list；`GET /api/users` 含当前用户且 groups 非空）
  - `test_delete_refuses_system_users`（mock：删除 root / uid 0 / 当前用户抛 InvalidArg）
  - `test_user_action_validation`
- [ ] **Step 2:** 实现（`parsers.py` 加 `upsert_cron_block/remove_cron_block/parse_cron_blocks`；windows.py 加 `_run(argv, timeout=20)` 统一封装）；跑通提交 `feat: scheduled tasks, startup items, local users and groups`。

### Task 9: Docker、网络、防火墙

**Files:**
- Modify: `ayane_panel/platforms/linux.py`, `windows.py`
- Create: `ayane_panel/api/net_api.py`, `tests/test_docker_network_firewall.py`
- Modify: `ayane_panel/api/__init__.py`

**Interfaces:**
- Docker（两平台共用 `platforms/docker_cli.py` 新文件，`DockerMixin` 或函数集，backend 组合调用；命令名取 `config["docker_bin"] or "docker"`）：`installed = shutil.which(bin)`；`docker_status`：`docker version --format '{{.Server.Version}}'`（失败 → installed=True/running=False）；`docker_containers`: `docker ps -a --format '{{json .}}'` 逐行 JSON → 映射 `ID/Names/Image/State/Status/Ports/CreatedAt`；`docker_images`: `docker images --format '{{json .}}'`（Repository/Tag/ID/Size/CreatedSince）；`docker_action(id, action)` action ∈ start/stop/restart/rm（rm 加 `-f`），容器 id 校验 `^[a-f0-9]{1,64}$` 或名称 `^[\w.\-]+$`；`docker_logs(id, tail=200)`：`docker logs --tail N <id>`。
- 网络：
  - Linux：`network_info`：`ip -j addr show`（回退解析 `ip addr` 文本）+ `ip -j route show default`（gateways）+ `/etc/resolv.conf`（dns）；`listening_ports`：`ss -tulpnH`；`list_connections`：`ss -tunpH state established` 限 200。
  - Windows：`network_info` PowerShell `Get-NetIPConfiguration | ForEach-Object {...} | ConvertTo-Json -Depth 4 -Compress`（接口名/描述/MAC/IPv4+前缀/网关/DNS/up 状态用 Get-NetAdapter Status）；`listening_ports`：`netstat -ano -p TCP` + `-p TCPv6`（合并传递）→ 过滤 LISTENING，PID 映射进程名（`Get-Process -Id` 批量 `Get-Process | Select Id,ProcessName | ConvertTo-Json` 缓存 5s 或 tasklist CSV）；`list_connections`：同 netstat 过滤 ESTABLISHED 限 200。
- 防火墙：
  - Linux 自动探测（每次调用探测，结果缓存 30s）：ufw（`shutil.which("ufw")` 且 `ufw status verbose` 可执行）→ backend "ufw"，解析规则带 num，`can_toggle=True`（`ufw --force enable|disable`），`can_add=True`（`ufw allow <port>/<proto>` 或 `ufw deny`，direction in → out 加 `out`），`can_delete=True`（`ufw --force delete <num>`）；firewalld（`firewall-cmd --state`）→ 只读列表 `firewall-cmd --list-all` 解析端口/服务（can_toggle 可用 `--set-default-zone`? 简化：只读，can_add=False, can_delete=False）；否则 nft（`nft -j list ruleset`）只读规则摘要；都没有 → backend "none"。
  - Windows：`Get-NetFirewallProfile | Select Name,Enabled,DefaultInboundAction,DefaultOutboundAction | ConvertTo-Json` + `Get-NetFirewallRule | Select Name,DisplayName,Direction,Action,Enabled,Profile | ConvertTo-Json` + `Get-NetFirewallPortFilter | Select InstanceID,Protocol,LocalPort | ConvertTo-Json`（按 InstanceID 合并；规则截前 500 条）→ `firewall_status`：`backend="windows"`、`enabled` = 任一 profile 启用（取 Domain/Private/Public 状态列表放 extra `profiles`）、`can_toggle=True`（`Set-NetFirewallProfile -Profile Domain,Public,Private -Enabled True|False`），`firewall_add(rule)`：`New-NetFirewallRule -DisplayName <name> -Direction Inbound|Outbound -Action Allow|Block -Protocol TCP|UDP -LocalPort <port>`，`firewall_delete(rid)`：`Remove-NetFirewallRule -Name <Name>`。
- API：`GET /api/docker/status`、`GET /api/docker/containers`、`GET /api/docker/images`、`POST /api/docker/action {id, action}`、`GET /api/docker/logs?id=&tail=`；`GET /api/network`（`{interfaces, gateways, dns, ports, connections}`）；`GET /api/firewall`；`POST /api/firewall/action {action:"toggle", enabled}` / `{action:"add", name, direction, action, protocol, port}` / `{action:"delete", id}`。

- [ ] **Step 1:** 测试 `tests/test_docker_network_firewall.py`：
  - `test_parse_ip_json_interfaces`（解析器 `parse_ip_addr_json` 样例 → 接口列表）
  - `test_docker_ps_json_lines`（`parse_docker_ps_json` 2 行 json → containers）
  - `test_docker_action_validation`（非法容器 id `"x; rm -rf /"` 抛 InvalidArg；未安装 docker → `docker_status().installed False` 在本机若不装则断言该分支，若装则断言 running bool）
  - `test_netstat_parse_listening_established`（已有规则）
  - `test_windows_network_live`：`GET /api/network` 接口非空、至少一个 listen 端口、端口字段类型正确
  - `test_windows_firewall_live_readonly`：`GET /api/firewall` backend=="windows" 且 rules 列表（可能被截断）、enabled 为 bool；只读，不 toggle
  - `test_firewall_add_validation`：端口非数字/越界、direction 非 in/out、协议非 tcp/udp 抛 InvalidArg
- [ ] **Step 2:** 实现（`platforms/docker_cli.py` 独立文件；`_norm_port` 等放 parsers）；跑通提交 `feat: docker, network and firewall modules`。

### Task 10: 前端外壳、i18n 引擎、基础组件与登录

**Files:**
- Create: `static/index.html`, `static/css/panel.css`, `static/js/i18n.js`, `static/js/i18n-data.js`, `static/js/api.js`, `static/js/ui.js`, `static/js/charts.js`, `static/js/app.js`, `tests/test_frontend_static.py`

**Interfaces:**
- `i18n.js`：导出 `I18n` 对象：`init({defaultLang})`（读 `localStorage["ayane-panel-lang"]` → `?lang=` → defaultLang）、`t(key, vars?)`、`setLang(lang)`（zh/en/ja，写 localStorage、改 `document.documentElement.lang`、派发 `ayane:lang` 事件）、`apply(root)`（处理 `[data-i18n]`、`[data-i18n-placeholder]`、`[data-i18n-title]`）、`lang` getter、`supported = ["zh","en","ja"]`、`locale()` → `zh-CN`/`en`/`ja`；缺失 key 返回 key 本身并在词典 zh 缺键时 console.warn。
- `i18n-data.js`：`export const DICT = { zh: {...}, en: {...}, ja: {...} }`，键语义化分层（`app.title`, `nav.dashboard`, `login.*`, `common.*`, `err.*`, `dash.*`, `mon.*`, ...）。每个页面模块添加自己的键到同一文件。
- `api.js`：`export const api = {get(path), post(path, body), postRaw(path, Uint8Array, headers), uploadChunk(id, offset, blob), token}`；自动带 `X-CSRF-Token`；`api.onUnauthorized` 回调跳登录；错误抛 `ApiError(code, message, status, data)`；`api.setCsrf(token)`。
- `ui.js`：`toast(msg, type)`、`confirmDialog({title, message, danger, confirmText}) -> Promise<bool>`、`modal({title, content(el), onOpen?}) -> {close}`、`renderTable(container, {columns, rows, empty, actions})`? 保持轻量：`h(tag, attrs, ...children)` 创建元素、`icon(name)` 返回内联 SVG 字符串、`esc(s)`、`fmtBytes(n, digits=1)`、`fmtPercent`、`fmtTime(ts)`、`fmtDuration(sec)`、`debounce(fn, ms)`、`showBanner(text, type)`。日期/数字用 `Intl` 按当前语言。
- `charts.js`：`sparkline(canvas, points, {color, fill, min, max, unit})`、`ring(canvas, percent, {color, label})`、`bars(container, items)`。
- `app.js`：路由表（hash）：`#/dashboard`（默认）, `#/monitor`, `#/processes`, `#/services`, `#/files`, `#/terminal`, `#/logs`, `#/tasks`, `#/startup`, `#/users`, `#/docker`, `#/network`, `#/firewall`, `#/settings`；每个页面模块注册 `window.PanelPages[name] = { titleKey, mount(el, ctx), unmount?() }`；启动流程：`GET /api/auth/me` → 未登录渲染登录视图（品牌、用户名、密码、语言切换、错误）→ 登录后渲染外壳（侧栏导航分组、顶栏：页面标题、主机名+OS 徽标、刷新间隔、语言切换 `中/EN/日`、主题切换、用户/登出）；页面切换调用 `unmount` 并清定时器；`window.addEventListener("ayane:lang", rerender)`。
- `index.html`：`<html lang="zh-CN">`，meta viewport、`<link rel="stylesheet" href="/static/css/panel.css">`、`<div id="app">`、`<script type="module" src="/static/js/app.js">`、favicon 内联 data URI（橙色方块/字母 A）。
- `panel.css`：令牌（浅/深：`--bg`, `--surface`, `--ink`, `--muted`, `--line`, `--accent`, `--accent-strong`, `--danger`, `--ok`, `--warn`, `--radius`, `--mono`），布局（`.app-shell`, `.sidebar`, `.topbar`, `.content`, `.card`, `.table`, `.btn`, `.btn-primary/.btn-danger/.btn-ghost`, `.input`, `.select`, `.badge`, `.toast`, `.modal`, `.banner`, `.switch`, `.tabs`），响应式（<900px 侧栏抽屉 + 遮罩），`prefers-reduced-motion` 降级，focus-visible 样式。
- 测试 `tests/test_frontend_static.py`：`GET /` 200 且引用 `/static/js/app.js`；`GET /static/css/panel.css` 200；`GET /static/js/i18n.js`、`/static/js/i18n-data.js` 200 且 `text/javascript`；`GET /static/js/../../config.json` 404。另用 `node --input-type=module -e` 校验 `i18n-data.js` 的 zh/en/ja 键集合一致（写进该测试通过 `subprocess.run(["node", ...])` 或独立 `tests/test_i18n_keys.mjs`）。

- [ ] **Step 1:** 写测试（先写 `tests/test_i18n_keys.mjs`：`import {DICT} from '../static/js/i18n-data.js'; assert keys(en) ⊇ keys(zh) 且 keys(ja) ⊇ keys(zh)`）。
- [ ] **Step 2:** 实现以上文件；`python -m unittest tests.test_frontend_static -v` 与 `node tests/test_i18n_keys.mjs` 通过（此时页面只有登录 + 空外壳占位，页面模块在 Task 11-13 加入）。
- [ ] **Step 3:** 本机启动面板，无头 Edge CDP 截图登录页（浅/深 + 三语切换），确认无控制台错误；提交 `feat: frontend shell, i18n engine, UI primitives and login`。

### Task 11: 前端页面 —— 总览、监控、进程、服务、日志

**Files:**
- Create: `static/js/pages/core.js`（或拆 `dashboard.js` 等？保持单文件 `core.js` 注册 5 个页面）
- Modify: `static/index.html`（引入页面模块 `<script type="module" src="/static/js/pages/core.js">`）、`static/js/i18n-data.js`、`tests/test_i18n_keys.mjs` 自动覆盖

**Interfaces:**
- 每个页面 `PanelPages.register(name, {titleKey, mount(el, ctx), unmount()})`（`app.js` 暴露 `window.PanelPages`）。
- 总览 `dashboard`：主机信息卡（hostname/OS/内核/CPU 型号/核数/运行时长/当前账号+管理员徽标）、4 个指标卡（CPU%、内存%、网络↓↑、磁盘 IO）带 sparkline、磁盘用量条、Top 5 进程表、"需要管理员"提示条（`is_admin=false` 时）。
- 监控 `monitor`：CPU 总体环形 + 每核横条、内存/交换、负载、磁盘列表（每盘用量条）、网络各网卡速率表、历史曲线（CPU/内存/网络/磁盘 4 个 sparkline 渐变）、刷新间隔选择（2s/5s/10s 仅本页）。
- 进程 `processes`：搜索框、排序（CPU/内存/PID/名称）、表格（PID/名称/用户/CPU%/内存/状态/命令行截断），行「结束进程」→ 确认弹窗（危险）→ `POST /api/processes/kill`；每 3s 自动刷新（可暂停）；错误 toast。
- 服务 `services`：搜索、状态徽标、启动类型；行操作 启动/停止/重启/启用/禁用 按当前状态与 `capabilities.services` 显示；操作确认后刷新。
- 日志 `logs`：左侧源下拉（来自 `/api/logs/sources`）+ 行数（50/100/200/500）+ 关键字 + 级别（全部/错误/警告/信息，若后端支持）；输出区等宽滚动；自动刷新开关（5s）。
- 交互：加载骨架/空状态/错误重试；所有文字 `t()`。

- [ ] **Step 1:** 实现 `core.js` 与相应词典键（zh/en/ja 同步）。
- [ ] **Step 2:** `node tests/test_i18n_keys.mjs` 通过；无头 Edge CDP 实机截图 5 个页面（浅/深 + zh/en/ja 各至少一张），确认控制台零错误、API 真实数据渲染。
- [ ] **Step 3:** 提交 `feat: dashboard, monitor, processes, services and logs pages`。

### Task 12: 前端页面 —— 文件管理与网页终端

**Files:**
- Create: `static/js/pages/files.js`, `static/js/pages/terminal.js`, `static/js/terminal.js`（VT 模拟器 + 视图）、`tests/test_terminal_vt.mjs`
- Modify: `static/index.html`, `static/js/i18n-data.js`

**Interfaces:**
- `terminal.js`（纯函数解析器，可在 Node 导入）：`export class VTParser { constructor(screen) } write(text)`，`class VTScreen { cols, rows, lines: string[][], cursor:{x,y}, attrs, scrollback, alternate, cursorVisible, title, writeCell(ch, attr), scrollUp(), resize(cols, rows), snapshotText() }`；支持 CSI A/B/C/D/E/F/G/H/f、J(0/1/2/3)、K(0/1/2)、L/M、@/P、r/S/T、m(SGR 0/1/2/3/4/7/22/23/24/27/30-37/39/40-47/49/90-97/100-107/38;5;n/48;5;n)、?1049h/l、?25h/l、n(DPS 6 → 回复 `ESC[row;colR`)、s/u、7/8、ESC c、`\r\n\b\t\a`。`export class TerminalRenderer { constructor(container, {onInput, onResize}) ... }` 用等宽字体 DOM 行渲染（每行用 span 颜色分段，或 canvas）。决定：DOM 网格（每行一个 div，字符按颜色分段 span），1000 行滚动缓冲。
- 终端页 `pages/terminal.js`：进入页面 `POST /api/terminal/token` → `new WebSocket(ws(s)://host/api/terminal/ws?token=&cols=&rows=)`，`binaryType="arraybuffer"`；二进制帧 → `TextDecoder("utf-8",{stream:true}).decode(uf)` → `parser.write`；文本帧 JSON：`ready`（显示模式提示：ConPTY 或 pipe 降级提示）、`exit`（显示"会话已结束 退出码 N" + 重开按钮）、`error`；键盘输入 → `send(JSON.stringify({type:"in", data}))`，resize → 发送 `resize`；顶部工具栏：重连/清屏/复制全部输出、模式徽标；离开页面关闭 WS。
- 文件页 `pages/files.js`：双栏布局——左「待上传队列」：选择文件/选择文件夹（`webkitdirectory` 保留相对路径）、拖入、队列条目（名称/大小/进度条/速率/状态）、暂停/继续/重试/取消/移除、全部上传（2 路并发，8MB 分片，`POST /api/files/upload/init` → `chunk` 偏移不符 409 时按返回 offset 续传）；右「服务器」：面包屑 + 根/盘符选择、目录列表（名称/大小/修改时间/操作：编辑（文本 ≤2MB）、下载、重命名、删除、复制路径；目录行：进入、打包下载 zip、删除）、新建文件夹/文件、搜索框、刷新；文本编辑弹窗（textarea + 保存 `POST /api/files/save`）；拖拽到右侧列表上传到当前目录。确认弹窗用于删除。
- 测试 `tests/test_terminal_vt.mjs`（`node --test`）：`VTParser` 喂入样例序列断言屏幕文本/光标/颜色/备用屏/滚动/清屏/跨 chunk 转义（把同一串按 1 字节切分喂入结果与整串一致）；DPS 应答；resize。
- 本机实测：无头 Edge 打开终端页运行 `echo AYANE_OK`（ConPTY 下）、`dir`；文件页跑一次上传/下载冒烟（CDP 脚本注入或 API 端到端已测，界面以截图 + 控制台零错误为准）。

- [ ] **Step 1:** 实现 `terminal.js` 纯解析器 + `tests/test_terminal_vt.mjs`（先写测试 FAIL → 实现 → PASS）。
- [ ] **Step 2:** 实现 `pages/terminal.js`、`pages/files.js` 与词典；`node tests/test_i18n_keys.mjs`、`node --test tests/test_terminal_vt.mjs` 通过。
- [ ] **Step 3:** 无头 Edge 实测终端交互（真实输入命令看输出）与文件页截图；提交 `feat: file manager and web terminal frontend with built-in VT emulator`。

### Task 13: 前端页面 —— 计划任务、启动项、用户、Docker、网络、防火墙、设置/审计

**Files:**
- Create: `static/js/pages/system.js`（tasks/startup/users）、`static/js/pages/net.js`（docker/network/firewall）、`static/js/pages/settings.js`
- Modify: `static/index.html`, `static/js/i18n-data.js`

**Interfaces / 页面：**
- 计划任务 `tasks`：表格（名称/计划/命令/启用/操作 运行·启用停用·删除）；「新建任务」弹窗：名称、类型选择（once/daily/weekly/boot/logon；`logon` 在 Linux 隐藏或禁用并标注不支持）、按类型显示 time/date/weekdays 输入、命令 textarea；提交 `POST /api/tasks`。
- 启动项 `startup`：表格（名称/命令/来源/启用/可操作），启停开关（`can_toggle` 才可点；Linux 启用/禁用 systemd，Windows 删除 Run 值）。
- 用户 `users`：上表用户（用户名/UID/组/管理员徽标/状态/说明/操作：锁定·解锁·改密·加入组·移出组·删除）+ 下区组列表；「新建用户」弹窗（用户名、密码、管理员复选、说明）。
- Docker `docker`：未安装/未运行状态卡；容器表（名称/镜像/状态徽标/端口/创建时间/操作 启动·停止·重启·删除·日志弹窗）；镜像表。
- 网络 `network`：网卡卡片（名称/MAC/状态/IP/网关/DNS）+ 监听端口表（协议/地址/端口/进程）+ 连接表（可折叠）。
- 防火墙 `firewall`：状态卡（后端/启用开关/默认策略，按 capability 禁用）+ 规则表（名称/方向/动作/协议/端口/启用）+ 新增规则弹窗（名称/方向/动作/协议/端口）+ 删除。
- 设置 `settings`：默认语言/默认主题/刷新间隔表单（保存 `POST /api/settings`）、修改密码表单（当前/新/确认）、关于（版本/OS/运行账号/是否管理员）、审计日志表（最新 200 条，可刷新）。
- 所有能力按 `/api/capabilities` 降级：`available:false` 显示空状态卡（原因翻译）；`needs_admin` 错误 toast 翻译。

- [ ] **Step 1:** 实现三个页面文件与词典键。
- [ ] **Step 2:** `node tests/test_i18n_keys.mjs` 通过；无头 Edge CDP 逐页截图（zh/en/ja + 深色至少一轮），确认控制台零错误、真实数据渲染；危险操作只做只读/弹窗展示（不实际删本机对象）。
- [ ] **Step 3:** 提交 `feat: tasks, startup, users, docker, network, firewall and settings pages`。

### Task 14: 部署脚本、文档与 Windows 实机总验收

**Files:**
- Create: `start.bat`, `start.sh`, `deploy/ayane-panel.service`, `deploy/install-windows-task.ps1`, `deploy/nginx-example.conf`, `README.md`
- Modify: `config.example.json`（补 `default_lang/default_theme/terminal_shell`）

**Steps：**
- [ ] **Step 1:** `start.bat`（`@echo off` → `python "%~dp0panel.py" %*`，无 python 提示）；`start.sh`（`#!/bin/sh` exec python3）；`deploy/ayane-panel.service`（`User=root WorkingDirectory=... ExecStart=/usr/bin/python3 panel.py --config /etc/ayane-panel/config.json Restart=always`）；`deploy/install-windows-task.ps1`（`schtasks /Create /TN AyanePanel /SC ONLOGON /RL HIGHEST /TR "pythonw.exe <路径>\\panel.py" /F`，并注明 SYSTEM 备选）；`deploy/nginx-example.conf`（`proxy_pass http://127.0.0.1:8098;` + `Upgrade/Connection` 头 + `proxy_buffering off` for `/api/terminal/ws`）。
- [ ] **Step 2:** 实机总验收脚本（临时目录 `/tmp` 或 `%TEMP%` 跑，不改项目 config）：`python -m unittest discover -s tests -v` 全部通过；`node --test tests/test_terminal_vt.mjs`；`node tests/test_i18n_keys.mjs`；起面板于 `127.0.0.1:8098`，用 Python 脚本登录遍历所有 GET API 断言 200 且结构合法，对允许的临时写操作（临时任务/临时防火墙规则/临时 Run 值/临时文件上传）执行→验证→清理；无头 Edge CDP 对每个页面三种语言截图并收集 `console.error` 必须为 0；清理孤儿 msedge 进程；停掉测试面板进程。
- [ ] **Step 3:** README（中文为主）：项目简介、特性列表、截图、快速开始（Windows/Linux）、首次启动与密码、配置项表、命令行参数、部署（systemd / 任务计划）、nginx HTTPS 反代、安全说明、i18n 与新增语言方法、模块能力矩阵、测试方法、目录结构、许可证说明（无第三方依赖）。英文/日文简介段落附后。
- [ ] **Step 4:** 提交 `docs: deployment scripts, README and final verification`。

---

## 自检记录

- 规格覆盖：spec §5.1 目录结构（Task 1–13 全部文件）；§5.2 配置（T1）；§5.3 认证安全（T2/T3/T7）；§5.4 能力矩阵 15 模块（T4–T9 后端、T10–T13 前端）；§4.3/§5.4 完整终端（T7/T12）；§5.8 验收（T14）；§5.9 安全边界（T14 总验收脚本）；部署/README（T14）。
- 类型一致：各 Task 的 Interfaces 使用统一 `Backend` 方法名与统一字典字段；API 错误码表集中定义。
- Review Focus 五条均落到测试：UTF-8（T6 CJK 文件名、T7 二进制帧、T12 流式解码/跨 chunk 转义）；Windows 路径（T6 根删除/覆盖/路径）；危险操作（T5 pid 校验、T8 系统用户保护、T9 端口/方向校验、T11 确认弹窗）；认证（T3 401/403/遍历、T7 token 一次性）；大负载（T6 分片/zip 流、T4 快照锁、T7 队列解耦）。
