# 应用商店（App Store）设计文档

- 日期：2027-01-01
- 项目：绫音运维面板 `ayane-panel`（main）
- 状态：待确认

## 1. 意图

给绫音运维面板增加「应用商店」页面：像宝塔 / 1Panel 那样，从内置目录里一键安装常用自托管应用，安装后可以启停、重启、看日志、打开 Web 页面、卸载；也可以自定义添加 Docker 应用。**Windows 与 Linux 都可用**（Docker 部分完全跨平台；Linux 原生部分仅 Linux），界面中/英/日三语。

用户已确认：

- 应用类型：**Docker 应用 + Linux 原生应用（apt + systemd）** 两种
- 目录内容：**内置精选目录 + 自定义应用**（自定义仅 Docker 应用表单）

## 2. 目标 / 非目标

### 目标
- 内置目录：16 个 Docker 应用 + 7 个 Linux 原生应用，离线可用（不依赖远程目录）。
- 一键安装（异步任务 + 实时日志）、卸载（可选删除数据/清除配置）、启动/停止/重启、查看容器/服务日志、打开 Web 地址。
- 自定义 Docker 应用：表单填写名称、镜像、端口映射、卷、环境变量 → 保存为自定义模板 → 可安装/删除。
- 所有写操作审计（`app.install` / `app.uninstall` / `app.action` / `app.custom.create` / `app.custom.delete`）。
- Windows 上：Docker 应用可用（需 Docker 运行）；Linux 原生应用显示为不可用并说明原因。

### 非目标（v1 不做）
- 远程目录订阅/在线更新目录、应用版本升级/回滚管理、应用专属的安装后配置向导（如自动显示数据库初始密码）、应用数据备份/恢复。
- Windows 原生应用（MSI/winget）安装。
- 非 apt 系 Linux 的原生安装（dnf 等）。

### 反目标
- 用 shell 拼接用户输入执行命令（全部 argv 列表 `shell=False`）。
- 允许自定义应用传任意 docker 参数 / 挂载根目录。
- 不允许 Windows 上静默失败——必须明确显示"原生应用仅支持 Linux"。

## 3. 方案

- **A. Docker 应用管理器（选定）**：后端新增 `ayane_panel/appstore.py`（目录数据 + 校验 + `AppManager` 异步任务 + 状态探测 + 持久化 `data/apps.json`）和 `ayane_panel/api/apps_api.py`（REST 路由），复用现有 `docker` CLI 封装思路（argv、超时、错误映射）。前端新增 `pages/apps.js` 页面组。
- **B. 每应用写 bash 安装脚本**：不采用——安全面大、状态难统一、apt 包本身已是一键安装。
- **C. 只做 Docker（原方案 A）**：用户已否决，要求加上 Linux 原生。

## 4. 内置目录

### 4.1 Docker 应用（16 个，`kind: "docker"`）

| id | 名称 | 分类 | 镜像 | 端口（host:container，host 可改） | 卷（容器路径） | 环境变量 |
| --- | --- | --- | --- | --- | --- | --- |
| uptime-kuma | Uptime Kuma | monitor | louislam/uptime-kuma:1 | 3001:3001 | /app/data | — |
| nginx-proxy-manager | Nginx Proxy Manager | network | jc21/nginx-proxy-manager:latest | 80:80、443:443、8081:8181 | /data、/etc/letsencrypt | — |
| homepage | Homepage | tools | ghcr.io/gethomepage/homepage:latest | 3000:3000 | /app/config | — |
| it-tools | IT-Tools | tools | ghcr.io/corentinth/it-tools:latest | 8080:80 | — | — |
| memos | Memos | tools | neosmemo/memos:stable | 5230:5230 | /var/opt/memos | — |
| vaultwarden | Vaultwarden | security | vaultwarden/server:latest | 8080:80 | /data | — |
| alist | AList | storage | xhofe/alist:latest | 5244:5244 | /opt/alist/data | — |
| syncthing | Syncthing | storage | syncthing/syncthing:latest | 8384:8384 | /var/syncthing | — |
| gitea | Gitea | dev | gitea/gitea:latest | 3000:3000、222:22 | /data | — |
| jellyfin | Jellyfin | media | jellyfin/jellyfin:latest | 8096:8096 | /config、/media | — |
| mysql | MySQL | database | mysql:8.4 | 3306:3306 | /var/lib/mysql | `MYSQL_ROOT_PASSWORD`（必填，密码） |
| postgres | PostgreSQL | database | postgres:16-alpine | 5432:5432 | /var/lib/postgresql/data | `POSTGRES_PASSWORD`（必填，密码）、`POSTGRES_USER`（默认 postgres）、`POSTGRES_DB`（默认 postgres） |
| redis | Redis | database | redis:7-alpine | 6379:6379 | /data | — |
| nginx | Nginx | web | nginx:alpine | 80:80 | /usr/share/nginx/html | — |
| caddy | Caddy | web | caddy:latest | 80:80 | /srv（静态站点） | —（命令：`caddy file-server --root /srv --listen :80`） |
| drawio | draw.io | tools | jgraph/drawio:latest | 8080:8080 | — | — |

模板字段：
```
{id, kind:"docker", name, category, desc:{zh,en,ja}, image,
 command?: [...],                      # 仅 caddy 等需要
 ports: [{name, default, container, label:{zh,en,ja}}],
 volumes: [{name, container}],          # 宿主默认路径 = <apps_root>/<id>/<name>
 env: [{key, default, required?, secret?, label:{zh,en,ja}}],
 web?: {port:"<ports[].name>", path:"/"}   # 用于"打开"按钮
}
```
- 端口 `host` 安装时可改（默认 `default`）；容器名固定 `ayane-app-<id>`；容器标签 `ayane.app.managed=1`、`ayane.app.id=<id>`；`--restart unless-stopped`。
- 目录信息里附带 `apps_root`（= `<data_dir>/apps` 的绝对路径），并给每个 volume 带 `default_host` 绝对路径，前端直接展示/可改。

### 4.2 Linux 原生应用（7 个，`kind: "native"`，仅 apt + systemd）

| id | 名称 | 分类 | apt 包 | systemd 服务 | 端口 | Web |
| --- | --- | --- | --- | --- | --- | --- |
| native-nginx | Nginx | web | nginx | nginx | 80 | :80/ |
| native-redis | Redis | database | redis-server | redis-server | 6379 | — |
| native-mysql | MySQL | database | mysql-server | mysql | 3306 | — |
| native-mariadb | MariaDB | database | mariadb-server | mariadb | 3306 | — |
| native-postgresql | PostgreSQL | database | postgresql | postgresql | 5432 | — |
| native-memcached | Memcached | database | memcached | memcached | 11211 | — |
| native-fail2ban | Fail2Ban | security | fail2ban | fail2ban | — | — |

模板字段：`{id, kind:"native", name, category, desc:{zh,en,ja}, packages:[...], service, ports:[{port}], web?}`。
可用条件：Linux + 存在 `apt-get` 与 `systemctl` + 以 root 运行；否则目录返回 `native_available:false` + `native_reason: "unsupported"|"not_installed"|"needs_admin"`，安装/卸载/动作返回 `err.unsupported` / `err.needs_admin`。

### 4.3 自定义 Docker 应用（`category:"custom"`, `custom:true`）
- 表单字段：名称（≤64）、镜像（`^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}\Z`）、端口映射（多行 `host:container`，≤8 条，1–65535）、卷（多行 `host:container`，host 可省略/留空则自动 `<apps_root>/<id>/vol<i>`，container 必须以 `/` 开头，≤8 条）、环境变量（多行 `KEY=VALUE`，KEY `^[A-Za-z_][A-Za-z0-9_]*$`，≤32 条，值不含 NUL/换行）。
- 保存为模板（存 `data/apps.json` 的 `custom` 数组），id 自动 `custom-<8位hex>`，可在「我的自定义」里安装/删除（已安装时不能删模板）。

## 5. 后端设计

### 5.1 文件
- `ayane_panel/appstore.py`（新）：`DOCKER_TEMPLATES`、`NATIVE_TEMPLATES`、校验/命名纯函数、`AppManager`。
- `ayane_panel/api/apps_api.py`（新）：路由 + 审计。
- 修改：`ayane_panel/api/__init__.py` 注册 `apps_api`；`ayane_panel/platforms/linux.py`/`windows.py` 的 `capabilities()` 增加 `apps: {available: true}`（可选，前端主要用目录接口里的 docker_status/native_available）。不新增第三方依赖。

### 5.2 持久化 `data/apps.json`
```json
{
  "installed": {
    "<template_id>": {"id": "...", "kind": "docker|native", "template_id": "...", "name": "...",
      "installed_at": "ISO UTC", "container": "ayane-app-...", "service": "...",
      "ports": [{"host": 3001, "container": 3001}], "web": {"port": 3001, "path": "/"},
      "volumes": [{"host": "...", "container": "..."}], "packages": [], "removed": false}
  },
  "custom": [ {template...} ]
}
```
读写加锁（`threading.Lock`），原子写（临时文件 + `os.replace`）。文件损坏时容错为空。

### 5.3 安装任务（异步）
- `AppManager.install_docker(template, params)` / `install_native(template)` 在后台线程执行，`tasks[id] = {state: "installing"|"done"|"error", log: [...], error}`，日志最多保留 200 行；完成保留 10 分钟供轮询。
- Docker 步骤：`docker pull <image>`（超时 900s，输出计入日志）→ `docker run -d --name ayane-app-<id> --label ayane.app.managed=1 --label ayane.app.id=<id> --restart unless-stopped -p h:c ... -v h:c ... -e K=V ... <image> [command...]` → 解析输出的容器 id → 写入 `installed` 记录（含解析后的端口/卷/web）。任何一步失败：task.state="error"，error=最后错误，tmp 容器清理（若已创建）。
- Native 步骤：`apt-get update -qq`（失败忽略，仅记日志）→ `DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends <packages...>`（env 设置 `DEBIAN_FRONTEND`，超时 900s）→ `systemctl enable --now <service>` → 写入记录。
- 同一 id 正在安装中再次安装 → `err.exists`（409）；已安装且容器/记录存在 → `err.exists`。
- Docker 未安装 → `err.unsupported`；Docker 守护进程未运行 → `err.op_failed`；native 不满足条件 → `err.unsupported`/`err.needs_admin`。

### 5.4 已安装列表与状态
- `GET /api/apps/installed` 返回 `{apps: [...]}`：对每条记录实时探测状态：
  - docker：一次 `docker ps -a --format '{{json .}}'` 按容器名匹配 → `running`（state=running）/ `stopped`（exited、created、dead 等）；docker 不可用 → `unknown`。
  - native：`systemctl is-active <service>` → `active`→`running`，否则 `stopped`；不可用 → `unknown`。
  - 每条含 `{id, template_id, kind, name, state, installed_at, ports, web, container?, service?, template?}`。
- 卸载：docker → `docker rm -f ayane-app-<id>`；若 `remove_data` 为真且该应用的卷宿主路径位于 `<apps_root>/<id>/` 之内则 `shutil.rmtree` 删除该子目录（拒绝删除 apps_root 之外的路径）。native → `systemctl disable --now <service>`（忽略失败）→ `apt-get remove -y [--purge] <packages...>`（`purge` 可选）→ 删除记录。
- 动作：docker → `docker start|stop|restart <container>`；native → `systemctl start|stop|restart <service>`。
- 日志：docker → `docker logs --tail <n> <container>`；native → `journalctl -u <service> -n <n> --no-pager -o short-iso`。

### 5.5 路由（全部需要登录；非 GET 需要 CSRF；写操作全部审计）
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/apps/catalog` | `{docker:[...], native:[...], custom:[...], apps_root, docker_status:{installed,version,running}, native_available, native_reason}` |
| GET | `/api/apps/installed` | `{apps:[...]}`（含实时状态） |
| POST | `/api/apps/install` | `{id, params?: {ports:{name:port}, env:{K:V}, volumes:{name:hostPath}}}` → `{task_id}`（异步开始） |
| GET | `/api/apps/task?id=` | `{state:"installing"|"done"|"error", log:[...], error, id}` |
| POST | `/api/apps/uninstall` | `{id, remove_data?: bool}` |
| POST | `/api/apps/action` | `{id, action:"start"|"stop"|"restart"}` |
| GET | `/api/apps/logs?id=&tail=200` | `{id, lines:[...]}` |
| POST | `/api/apps/custom` | 自定义模板 `{name, image, ports:[[h,c]...]|[{host,container}], volumes:[{host?,container}], env:{K:V}}` → 返回模板 |
| POST | `/api/apps/custom/delete` | `{id}` |

错误：参数非法 `err.invalid_arg`；不存在 `err.not_found`；重复 `err.exists`（409）；环境不支持 `err.unsupported`；非管理员 `err.needs_admin`；命令失败 `err.op_failed`。
审计 action：`app.install`（受理时 ok=true；任务失败追加 ok=false）、`app.uninstall`、`app.action`（`app.<action>` 或 `app.action` detail=action，统一用 `app.action`）、`app.custom.create`、`app.custom.delete`。

### 5.6 安全
- 所有子进程 argv 列表 `shell=False`；apt/docker/systemctl 参数只来自内置目录常量、加白校验后的端口/路径/环境变量。
- 卷宿主路径校验：POSIX 绝对 `/` 开头或 Windows 盘符 `X:\`/`X:/` 开头，无 NUL，不能是 `/`、盘符根或 `apps_root` 本身；不限制范围（管理员工具），但 `remove_data` 只删除 `<apps_root>/<id>` 下的内容。
- 自定义模板字段长度/数量/字符集严格校验（见 §4.3）。

## 6. 前端设计

### 6.1 文件
- 新增 `static/js/pages/apps.js`（页面组导出 `{ apps: { titleKey: 'nav.apps', mount(el, ctx), unmount() } }`）
- 新增 `static/js/i18n-pages/apps.js`（`apps.*` 词典 zh/en/ja 同键集）
- 新增 `static/css/pages-apps.css`（`apps-` 前缀，仅用面板 CSS 变量，深浅主题兼容）
- 修改：`static/js/app.js`（import appsPages、`PAGES` 合并、`NAV_GROUPS` 增加 `{ key: 'nav.group.apps', pages: ['apps'] }` 放在 `nav.group.ops` 之后）；`static/js/ui.js` 的 `ICONS` 增加 `store` 图标；`static/index.html` 加 `pages-apps.css` 链接；`static/js/i18n-data.js` 的 BASE 三语增加 `nav.apps`、`nav.group.apps`；`tests/test_frontend_static.py` 的 JS/CSS 资源清单加 `js/pages/apps.js`、`js/i18n-pages/apps.js`、`css/pages-apps.css`。

### 6.2 页面布局（`#/apps`）
- 页头：「应用商店」+ 刷新按钮 + 「自定义应用」按钮。
- 顶部横幅：Docker 未安装/未运行 → 提示条（安装按钮禁用）；原生应用不可用（Windows/非 apt/非 root）→ 原生区块显示原因提示（`apps.nativeUnavailable` 等）。
- 「已安装」区块：卡片列表（名称、类型徽标 Docker/原生、状态徽标 running/stopped/unknown、端口、操作：打开（有 web 时，新窗口 `http://<当前主机名>:<端口><path>`）、启动/停止/重启、日志、卸载）；无已安装时显示空提示。
- 「应用目录」：分类筛选 chips（全部 / 监控 / 网络 / 工具 / 安全 / 存储 / 开发 / 媒体 / 数据库 / Web / 自定义）+ 搜索框；卡片网格：名称、分类徽标、简介（按当前语言取 desc）、镜像或包名（等宽小字）、端口、已安装徽标或「安装」按钮。
- 安装弹窗：模板信息 + 动态表单（端口输入框、环境变量输入框（secret 用 password 类型，必填标星）、卷宿主路径输入框默认 `default_host` 可改）；提交后弹窗内显示任务日志（轮询 `/api/apps/task`），完成 → toast + 刷新已安装；失败 → 显示错误与日志，允许重试。
- 卸载弹窗：确认 + 可选「同时删除数据目录」（Docker）/「同时清除配置（--purge）」（原生）。
- 日志弹窗：等宽输出 `GET /api/apps/logs`，可刷新。
- 自定义应用弹窗：表单（名称/镜像/端口多行/卷多行/环境变量多行），提交 `POST /api/apps/custom`。
- 语言切换由外壳重挂页面；unmount 清理所有定时器/弹窗。

### 6.3 i18n
`nav.apps`：应用商店 / App Store / アプリストア；`nav.group.apps`：应用 / Apps / アプリ；`apps.*` 全部词条（标题、分类、状态、按钮、提示、错误、各模板 desc 在目录 JSON 里自带三语，无需进词典）。

## 7. 测试与验收

- 新增 `tests/test_appstore.py`（unittest）：
  - 目录完整性（id 唯一、docker 有 image/ports、native 有 packages/service、desc 三语齐全）；
  - 纯函数校验：端口/卷/环境变量/自定义模板校验、`build_docker_run_args`（端口/卷/env/command 顺序、标签、restart）、容器名/id 规则；
  - `AppManager`（patch `subprocess`/`_run`）：docker 安装成功写记录、pull 失败 → task error、重复安装 err.exists、卸载（含 remove_data 只删 apps_root/<id>）、动作、日志；native 安装/卸载/动作/needs_admin；`data/apps.json` 持久化与损坏容错；
  - API（`HttpTestCase`）：未登录 401、CSRF、catalog/installed/task/logs、install 审计（mock manager）、custom 创建/删除、错误码映射。
- 前端：`node tests/test_i18n_keys.mjs`（含新增键）、`python -m unittest tests.test_frontend_static -v`（资源清单更新）；真机 CDP（Windows 本机）打开 `#/apps` 验证渲染、筛选、搜索、弹窗打开/关闭、深浅主题、三语切换、0 控制台错误、0 缺键。
- **部署到 panel.example.com** 并验证：重新上传 `ayane_panel`/`static`/`tests` 到 `/opt/ayane-panel`（保留 `/etc/ayane-panel` 配置与数据）→ `systemctl restart ayane-panel`；真机（Linux）跑新增测试 `python3 -m unittest tests.test_appstore -v`；
  - Docker 实装验证：在目标服务器上安装 `it-tools`，主机端口改为 18080 → 验证容器 running、Web 200 → 卸载并确认容器移除；
  - 原生实装验证（可选，轻量）：安装 `memcached`（apt）验证 running 后卸载 —— 如不希望动服务器可跳过，仅以 mock 单测为准。

## 8. 实施顺序

1. 后端：`appstore.py`（目录 + 校验 + AppManager）+ `apps_api.py` + 注册 + 单测。
2. 前端：i18n/icon/app.js/index.html/静态测试清单 + `pages/apps.js` + `pages-apps.css` + `i18n-pages/apps.js` + 页面测试。
3. 本机 Windows CDP 验证（页面渲染/弹窗/三语/深浅主题）。
4. 部署到 panel.example.com，Linux 单测 + 真机验证（Docker 应用实装卸载；原生可选）。
5. 全量测试 + README 更新（功能列表、目录结构、路由表、部署说明）+ 提交。
