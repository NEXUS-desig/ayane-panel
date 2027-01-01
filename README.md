# 绫音运维面板 · AYANE PANEL

> 零依赖 Python 跨平台（Linux / Windows）服务器运维管理面板 · 简体中文 / English / 日本語

**绫音运维面板（Ayane Panel）** 是一套用 Python 标准库从零写成的单机运维 Web 面板：**不需要 `pip install`、不需要 Node、不需要任何前端构建步骤**，一条 `python panel.py` 即可在 Linux 服务器和 Windows 主机上启动同一套界面与功能。它把宝塔 / 1Panel / Cockpit 一类 Linux 面板和 Windows 管理工具的能力合并到一个浏览器界面里：实时监控、进程、服务、日志、计划任务、启动项、用户与组、双栏文件管理、完整网页终端、Docker、应用商店、网络、防火墙、设置与审计。界面默认简体中文，可随时切换 English / 日本語。

**English** — Ayane Panel is a zero-dependency, cross-platform operations web panel written in Python (standard library only). It manages Linux servers and Windows machines from one browser UI: live metrics, processes, services, logs, scheduled tasks, startup items, users and groups, a two-pane file manager with resumable chunked uploads, a full web terminal, Docker, an app store (Docker & native Linux apps), network and firewall tools, plus settings and an audit log. The interface is available in Simplified Chinese, English and Japanese.

**日本語** — Ayane Panel（綾音運用パネル）は、Python 標準ライブラリのみで動作するクロスプラットフォーム（Linux / Windows）の運用管理 Web パネルです。リアルタイム監視、プロセス、サービス、ログ、スケジュールタスク、スタートアップ、ユーザーとグループ、ファイル管理、Web ターミナル、Docker、ネットワーク、ファイアウォールなどを 1 つの画面から操作できます。UI は 简体中文・English・日本語 に対応しています。

- 版本：1.1.0（`ayane_panel/__init__.py` 的 `VERSION`）
- 运行要求：Python **3.9+**（仅标准库），Linux 或 Windows 10/11（Windows 终端的完整模式需 Win10 1809+）
- 默认监听：`0.0.0.0:8098`（HTTP；HTTPS 请配 nginx 反向代理，见下文）

---

## 特性一览

### 认证、界面与通用能力

- **登录与会话**：登录页 + 签名 Cookie 会话（`HttpOnly; SameSite=Lax`），改密、登出；会话有效期 `session_hours`。
- **安全防护**：所有非 GET/HEAD API 强制 `X-CSRF-Token`；登录失败限速（同 IP 5 分钟 10 次 → 429）；终端 WebSocket 使用一次性 token（60 秒过期）；可选 HTTP Basic Auth 只读访问；服务端命令一律 `shell=False` 参数数组执行。
- **国际化**：简体中文（默认）/ English / 日本語，顶栏与登录页随时切换并持久化；日期、数字、字节单位按语言用 `Intl` 格式化；后端只返回 `err.*` 错误码，由前端词典翻译。
- **双主题与响应式**：暖纸浅色 / 墨黑深色 / 跟随系统（`auto`）；窄屏侧栏抽屉化；支持 `prefers-reduced-motion` 与键盘操作。
- **能力降级**：`GET /api/capabilities` 报告各模块 `{available, reason}`；未提权时页面顶部显示"需要管理员"提示条，写操作返回 `err.needs_admin`；Docker 未安装时显示"未安装"状态卡。
- **审计日志**：所有写操作追加到 `data/audit.jsonl`（时间、用户、IP、action、target、是否成功等），设置页可查看最新记录。

### 功能模块

| 模块 | 能力 |
| --- | --- |
| **总览** | 主机信息（主机名、OS 版本、内核、架构、CPU 型号/核数、运行时长、当前运行账号 + 是否管理员）、CPU / 内存 / 网络 / 磁盘 IO 指标卡与历史 sparkline、磁盘用量条、Top 5 进程、非管理员提示条 |
| **监控** | CPU 总体环形 + 每核横条、内存与交换、负载、磁盘用量与 IO、各网卡实时速率、历史曲线（服务端采样器保留最近 300 点，前端绘制 `/api/stats` 返回的 `history`）、刷新间隔切换 |
| **进程** | PID / 名称 / 用户 / CPU% / 内存 / 状态 / 命令行列表，搜索与排序，结束进程（可选强杀）；拒绝非法 PID 与面板自身进程 |
| **服务** | 名称、显示名、状态、启动类型、说明；启动 / 停止 / 重启 / 启用 / 禁用 |
| **日志** | 日志源选择、最近 N 行、关键字过滤、级别过滤（错误 / 警告 / 信息；journald 与 Windows 事件日志生效，Linux `file:` 日志源忽略级别）、自动刷新开关 |
| **文件管理** | 双栏布局（左：本机待上传队列 / 右：服务器目录）；盘符（Windows）、面包屑、新建文件夹 / 文件、文本编辑（≤ 2 MB）、流式下载（HTTP Range）、目录 zip 流打包下载、8 MB 分片断点续传上传（暂停 / 继续 / 取消）、重命名、删除、搜索、复制路径、chmod（仅 POSIX） |
| **网页终端** | 自制轻量 VT/ANSI 模拟器（不依赖 xterm.js），支持 `vim` / `htop` / `less` 等全屏交互程序、窗口 resize、滚动回看、复制输出、重连 / 清屏；Linux 使用 `pty`，Windows 使用 ConPTY（失败自动回退 PowerShell 管道模式并在界面提示） |
| **计划任务** | 跨平台统一结构化表单：`once`（一次）/ `daily`（每天）/ `weekly`（每周）/ `boot`（开机）/ `logon`（登录，仅 Windows）；列表、启用 / 停用、立即运行、删除、新建；Linux 写入运行账号 crontab（`# ayane:<name>` 标记块），Windows 使用任务计划程序（`schtasks` / `Get-ScheduledTask`） |
| **启动项** | 列表与可操作来源的启停：Linux 为 systemd 已启用服务（可 enable/disable）+ `~/.config/autostart`、`/etc/rc.local`（只读）；Windows 为注册表 Run 键（HKCU / HKLM / WOW6432Node）与启动文件夹，停用 = 删除对应 Run 值 |
| **用户与组** | 本地用户与本地组列表；新建用户、删除用户、锁定 / 解锁、改密、加入 / 移出组；保护 root / 系统用户与当前账号 |
| **Docker** | Docker 状态、容器列表（状态 / 镜像 / 端口 / 创建时间）、启动 / 停止 / 重启 / 删除、容器日志、镜像列表；未安装或未运行时给出状态卡 |
| **应用商店** | 内置 16 个 Docker 应用（Uptime Kuma、Nginx Proxy Manager、Homepage、IT-Tools、Memos、Vaultwarden、AList、Syncthing、Gitea、Jellyfin、MySQL、PostgreSQL、Redis、Nginx、Caddy、draw.io）+ 7 个 Linux 原生应用（apt + systemd：Nginx、Redis、MySQL、MariaDB、PostgreSQL、Memcached、Fail2Ban）；分类筛选与搜索、异步一键安装（进度日志）、启动 / 停止 / 重启、日志、卸载（可选删除数据 / 清除配置）、打开 Web 地址；支持「自定义 Docker 应用」（名称 / 镜像 / 端口 / 卷 / 环境变量），目录与状态接口 `/api/apps/*`；写入审计；Windows 上仅显示可用的 Docker 应用并说明原生应用仅限 Linux |
| **网络** | 网卡与 IP / 前缀 / MAC / 状态、默认网关、DNS、监听端口（协议 / 地址 / 端口 / 进程）、已建立连接摘要 |
| **防火墙** | 防火墙状态与默认策略、规则列表、启用 / 禁用、新增规则、删除规则（按当前后端能力开放；Linux 自动探测 ufw → firewalld → nft） |
| **设置** | 默认语言、默认主题、刷新间隔（1–30 秒）、修改登录密码、关于（版本 / OS / 运行账号 / 是否管理员）、审计日志表；**面板更新**（检查 GitHub 最新版本并一键更新自身，自动重启）；**自检与修复**（配置/数据目录/密钥/注册表/磁盘空间检查，一键修复可修项） |

> 终端、计划任务、启动项、防火墙等模块的跨平台差异见下方[平台能力矩阵](#平台能力矩阵)。

---

## 截图

截图可放置在 `docs/screenshots/` 目录（本仓库当前未附带截图文件，可后续补充）。界面视觉延续绫音系列：暖纸 `#f2eee5` / 墨黑 `#0b0b0c` / 橙 `#ff6b45`、`#a53a17`，等宽数字与深浅双主题。

---

## 一键安装

### Linux（systemd）

```sh
curl -fsSL https://raw.githubusercontent.com/NEXUS-desig/ayane-panel/main/install.sh | sudo bash
```

脚本会：下载最新源码到 `/opt/ayane-panel`、生成 `/etc/ayane-panel/config.json`（随机 16 位管理员密码，仅本次打印一次）、写入并启动 `ayane-panel.service`（开机自启 + `Restart=always`），最后打印访问地址、账号与密码。

```sh
# 自定义端口 / 密码（仅新建配置时生效）
curl -fsSL https://raw.githubusercontent.com/NEXUS-desig/ayane-panel/main/install.sh | sudo bash -s -- --port 8098 --password 'YourPass123'
# 在本地仓库内安装 / 升级 / 卸载
sudo bash install.sh
sudo bash install.sh --upgrade
sudo bash install.sh --uninstall [--purge]
```

- 已存在 `/etc/ayane-panel/config.json` 时默认保留：普通重跑或 `--upgrade` 只更新代码并重启服务；`--password` 可重置管理员密码。
- 其他选项：`--prefix`、`--config-dir`、`--host`、`--user`、`--no-service`、`--tarball URL`（或环境变量 `AYANE_PANEL_TARBALL`，GitHub 访问受限时可改用镜像/代理地址）；`--help` 查看全部。
- 环境要求：Linux + systemd + Python 3.9+，以及 `curl` 或 `wget`、`tar`。

### Windows（PowerShell，管理员）

```powershell
irm https://raw.githubusercontent.com/NEXUS-desig/ayane-panel/main/install.ps1 -OutFile install.ps1
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

（也可直接 `irm https://raw.githubusercontent.com/NEXUS-desig/ayane-panel/main/install.ps1 | iex` 使用默认参数。）

脚本会：下载最新源码到 `C:\ayane-panel`、生成 `config.json`（随机 16 位管理员密码，仅本次打印一次）、注册 `AyanePanel` 计划任务（登录时以最高权限启动）并立即启动，最后打印地址与账号密码。

```powershell
.\install.ps1 -InstallDir "D:\ayane-panel" -Port 8098 -Password 'YourPass123'
.\install.ps1 -NoTask                 # 不注册计划任务，仅安装文件与配置
.\install.ps1 -Uninstall [-Purge]     # 移除计划任务（-Purge 同时删除安装目录）
```

- 升级：重新运行 `install.ps1`（保留已有 `config.json` 与数据），或 Linux 上 `install.sh --upgrade`。
- GitHub 访问受限时用 `-ZipUrl` 指定镜像/代理地址。

---

## 快速开始

环境要求：**Python 3.9 或更高版本**（Windows 从 [python.org](https://www.python.org/downloads/) 安装并勾选 "Add python.exe to PATH"；Linux 一般自带 `python3`）。不需要安装任何第三方包。

### Windows

```bat
:: 先进入项目目录（把 D:\ayane-panel 换成你的实际路径）
cd /d D:\ayane-panel
.\start.bat
:: 或直接运行
python panel.py
```

- 双击 `start.bat` 即可：脚本会切到自身目录，优先用 `python`，找不到时自动尝试 `py -3`，缺少 Python 或运行出错时会暂停并显示提示。
- 在命令行中请写 `.\start.bat`（PowerShell 中同样如此）；也可以直接运行 `python panel.py`。
- 也可以先把面板加入"登录自启（最高权限）"计划任务，见[部署 → Windows 任务计划](#windows-任务计划)。

### Linux

```sh
cd /opt/ayane-panel            # 或你的项目目录
chmod +x start.sh
./start.sh
# 或直接运行
python3 panel.py
```

- `start.sh` 优先使用 `python3`，回退 `python`，并把命令行参数原样传给 `panel.py`。
- 长期运行推荐使用 systemd 单元，见[部署 → Linux systemd](#linux-systemd)。

启动后在浏览器打开：

- 本机：<http://127.0.0.1:8098>
- 局域网 / 服务器：`http://<主机IP>:8098`（默认监听 `0.0.0.0`，注意防火墙与安全说明）

---

## 首次启动与密码

- **首次启动**（配置文件不存在时）：面板生成 16 位随机管理员密码（大小写字母 + 数字），**只在控制台打印一次**，并把 PBKDF2-HMAC-SHA256 哈希写入 `config.json`；磁盘上不保存明文。请立即保存密码，然后登录。
- **修改密码**（Windows / Linux 通用）：

  ```sh
  python panel.py --set-password                 # 交互输入两次（至少 8 位），用户名沿用配置
  python panel.py --set-password alice           # 同时修改用户名
  python panel.py --set-password --password '****'   # 非交互；注意明文会留在 shell 历史中
  ```

  已有配置时保留其余字段；配置文件不存在时会新建（`password_hash` 为空或仍是占位值的配置会被拒绝启动）。
- 登录后也可以在「设置」页修改密码。
- `config.json` 在 POSIX 下以 `600` 权限写入（Windows 跳过 chmod）。
- **使用计划任务 / systemd 前**：请先在控制台启动一次记下随机密码，或先执行 `--set-password`。计划任务没有可见控制台，首次启动随机密码打印出来也看不到（systemd 下可在 `journalctl -u ayane-panel` 中查看）。

---

## 命令行参数

`python panel.py [选项]`（`start.bat` / `start.sh` 会把参数原样转交）：

| 参数 | 说明 |
| --- | --- |
| `--host HOST` | 监听地址，默认取配置 `host`（`0.0.0.0`）；仅覆盖本次运行，不写回 `config.json` |
| `--port PORT` | 监听端口，默认取配置 `port`（`8098`）；仅覆盖本次运行，不写回 `config.json` |
| `--config PATH` | 配置文件路径，默认 `panel.py` 同目录下的 `config.json` |
| `--data-dir DIR` | 数据目录，仅覆盖本次运行，不写回 `config.json` |
| `--set-password [USER]` | 设置登录密码后退出；不带 `USER` 时沿用当前用户名；配置不存在时创建 |
| `--password PASSWORD` | 与 `--set-password` 搭配的非交互密码（至少 8 位）；只能和 `--set-password` 一起用 |
| `--version` | 打印版本号并退出 |

> `--host` / `--port` / `--data-dir` 只影响本次运行。要永久修改监听地址或数据目录，请编辑 `config.json`（改 `host` / `port` / `data_dir`）。

---

## 配置文件

配置文件为 JSON（默认 `panel.py` 同目录的 `config.json`），缺失字段自动用默认值补齐。可从 [`config.example.json`](config.example.json) 复制后修改，但注意其中 `password_hash` 为空，直接使用会被拒绝启动——请用 `python panel.py --set-password` 生成，或让首次启动自动创建 `config.json`。

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `host` | `"0.0.0.0"` | 监听地址。配 HTTPS 反向代理时建议改为 `"127.0.0.1"`，只让本机 nginx 访问 |
| `port` | `8098` | 监听端口（0–65535） |
| `username` | `"admin"` | 登录用户名 |
| `password_hash` | `""` | 登录密码的 PBKDF2-HMAC-SHA256 哈希（`pbkdf2_sha256$<salt_hex>$<hash_hex>`，20 万次迭代）。**不要手工填写明文**；空值或 `change-me` 等占位值会被拒绝启动；用 `--set-password` 或首次启动生成 |
| `session_hours` | `12` | 登录会话 Cookie 有效小时数 |
| `refresh_seconds` | `2` | 指标采样间隔（秒），影响 CPU / 内存 / 网络 / 磁盘 IO 速率计算；设置页可调 1–30 |
| `default_lang` | `"zh"` | 默认界面语言：`zh`（简体中文）/ `en`（English）/ `ja`（日本語）；浏览器已保存的语言选择优先 |
| `default_theme` | `"auto"` | 默认主题：`light` / `dark` / `auto`（跟随系统）；浏览器已保存的主题优先 |
| `allow_basic_auth` | `false` | 设为 `true` 时允许用 HTTP Basic 调用**只读 GET** API（便于脚本 / 探活）；写操作（非 GET）仍需要 Cookie 会话 + CSRF，Basic 不能用于写操作。默认关闭 |
| `docker_bin` | `""` | Docker CLI 的可执行文件名或完整路径；留空表示使用 `PATH` 中的 `docker` |
| `audit_log` | `true` | 审计日志开关（预留项；当前版本所有写操作始终写入 `data/audit.jsonl`） |
| `data_dir` | `"data"` | 数据目录，存放 `session_secret`（会话签名密钥）、`audit.jsonl`（审计日志）、`uploads.json`（上传注册表）。相对路径相对于 **`config.json` 所在目录**解析（不是当前工作目录） |
| `terminal_shell` | `""` | 网页终端使用的 shell 覆盖；留空为自动：Windows 用 `powershell.exe`（ConPTY），Linux 用 `$SHELL`（缺省 `/bin/bash`）。Windows 下可设为 `cmd.exe` 等 |

> 示例文件中 `password_hash` 为空是有意为之：它只是字段模板，**不能直接拿来启动**。首次启动或 `--set-password` 会生成真实哈希。

---

## 部署

### Linux systemd

仓库提供 [`deploy/ayane-panel.service`](deploy/ayane-panel.service)，默认以 `root` 运行（与宝塔 / 1Panel 惯例一致），`WorkingDirectory=/opt/ayane-panel`，配置为 `/etc/ayane-panel/config.json`。

```sh
sudo mkdir -p /opt/ayane-panel /etc/ayane-panel
sudo cp -a . /opt/ayane-panel/               # 或 git clone 到 /opt/ayane-panel
sudo cp /opt/ayane-panel/deploy/ayane-panel.service /etc/systemd/system/ayane-panel.service

# 可选但推荐：先设置登录密码，避免从 journal 里抄随机密码
sudo /usr/bin/python3 /opt/ayane-panel/panel.py --config /etc/ayane-panel/config.json --set-password

sudo systemctl daemon-reload
sudo systemctl enable --now ayane-panel
sudo systemctl status ayane-panel
sudo journalctl -u ayane-panel -f            # 首次启动的随机密码只在这里出现一次
```

- 配置：`/etc/ayane-panel/config.json`（首次启动自动创建，权限 600）。
- 数据目录：`data_dir` 为相对路径时相对配置文件目录解析，即 `/etc/ayane-panel/data`。更符合 FHS 的做法是在 `config.json` 中写 `"data_dir": "/var/lib/ayane-panel"` 并提前创建该目录。
- 单元文件设置了 `Restart=always`、`RestartSec=3`、`After=network-online.target`。
- **非 root 运行**：可修改 `User=` 为普通用户，但服务、用户与组、防火墙、启动项等写操作会返回 `err.needs_admin`（界面顶部提示）；计划任务只能写入运行账号自己的 crontab；指标、进程查看、该账号权限范围内的文件、Docker（若在 docker 组）与终端仍可用。改 `User=` 后请确保该账号可写 `config.json` 与数据目录。
- 没有 systemd 时：可用 `tmux` / `screen` / `supervisor` 运行 `./start.sh` 或 `python3 panel.py`。
- 反向代理：见 [nginx HTTPS 反向代理](#nginx-https-反向代理)。

### Windows 任务计划

仓库提供 [`deploy/install-windows-task.ps1`](deploy/install-windows-task.ps1)，创建名为 `AyanePanel` 的计划任务：**当前用户登录时以最高权限启动**（`schtasks /SC ONLOGON /RL HIGHEST`），运行在已登录管理员账号的交互会话中。

为什么默认"登录时 + 最高权限"：

- 启动项（`HKCU\...\Run`）、用户级模块与网页终端都作用于**当前登录的管理员账号**；
- ConPTY（完整交互终端）需要交互会话，登录触发下可正常工作；
- 从面板创建的计划任务也属于该管理员账号。

安装步骤（**以管理员身份**打开 PowerShell，在项目目录执行）：

```powershell
# 1. 先设置密码，或在控制台启动一次 panel.py 记下随机密码
python .\panel.py --set-password

# 2. 安装计划任务（自动探测可用的 Python 3.9+：先 python，再 py -3）
powershell -ExecutionPolicy Bypass -File .\deploy\install-windows-task.ps1

# 可选参数：指定解释器 / 脚本路径 / 任务名；路径含空格或中文均可
.\deploy\install-windows-task.ps1 -PythonPath "C:\Python314\pythonw.exe" -PanelPath "D:\ayane panel\panel.py" -TaskName "AyanePanel"

# 3. 立即启动 / 查看 / 删除
schtasks /Run /TN AyanePanel
schtasks /Query /TN AyanePanel /V /FO LIST
.\deploy\install-windows-task.ps1 -Uninstall
```

- 脚本参数：`-PythonPath`（默认自动探测 `Get-Command python`，失败再试 `Get-Command py` 并以 `py -3` 运行；会实际执行 `python -c` 校验版本 ≥ 3.9）、`-PanelPath`（默认脚本上级目录的 `panel.py`）、`-TaskName`（默认 `AyanePanel`）、`-Uninstall`（删除任务）。
- 脚本以 `schtasks.exe` 创建任务，`/TR` 中的路径含空格时正确加引号转义；`-PythonPath` 传 `pythonw.exe` 可隐藏登录时弹出的控制台窗口（此时 stdout/stderr 被丢弃，不利于排查首启密码）。
- 请在**实际会登录的管理员账号**下以管理员身份运行该脚本。
- `schtasks /TR` 命令串长度上限为 261 个字符；路径过长时请把项目放到较短路径（如 `C:\ayane-panel`）。

#### 无头服务器备选：开机以 SYSTEM 运行

无人登录的服务器可改用 `ONSTART + SYSTEM`（脚本头部注释也给出了完整命令）：

```powershell
# PowerShell：--% 是停止解析符，其后的参数原样交给 schtasks。
# 若省掉 --%，PowerShell 会自己吃掉 \" 转义，/TR 会变成单个反斜杠而失效。
schtasks --% /Create /TN AyanePanel /SC ONSTART /RU SYSTEM /RL HIGHEST /TR "\"C:\Python311\python.exe\" \"C:\ayane-panel\panel.py\"" /F
```

> 在 `cmd.exe` 中执行同一条命令时去掉 `--%` 即可（`\"` 是 cmd / C 运行时的转义写法）：`schtasks /Create /TN AyanePanel /SC ONSTART /RU SYSTEM /RL HIGHEST /TR "\"C:\Python311\python.exe\" \"C:\ayane-panel\panel.py\"" /F`。

代价与限制：

- 启动项 `HKCU\...\Run` 等用户级数据属于 SYSTEM 配置文件，而不是你的管理员账号；
- 网页终端运行在会话 0：ConPTY 需要交互会话，因此会**回退到管道模式**（逐行 PowerShell，不支持 `vim` / `htop` 等全屏程序）；
- 从面板创建的计划任务默认以 SYSTEM 身份运行。

仅建议在确实无人交互登录的无头主机上使用 SYSTEM 方式。

---

### 用 nginx 上 HTTPS 域名（示例：zako.mcawa.top）

1. 安装：`sudo apt-get install -y nginx certbot python3-certbot-dns-cloudflare`
2. 申请证书（Cloudflare DNS-01，无需开放 80/443）：
   `/etc/letsencrypt/cloudflare.ini` 写入 `dns_cloudflare_api_token = <Token>`（600 权限），然后
   `sudo certbot certonly --dns-cloudflare --dns-cloudflare-credentials /etc/letsencrypt/cloudflare.ini -d panel.example.com`
3. 反向代理：参考 `deploy/nginx-example.conf`（`proxy_pass http://127.0.0.1:8098`，WebSocket Upgrade/Connection 头、`proxy_buffering off`、`proxy_read_timeout 3600s`、`client_max_body_size 128m`）。
4. 续期钩子：`/etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh`（`systemctl reload nginx`）；`certbot.timer` 自动续期。
5. 如运营商封 80/443 入站（家庭宽带常见），在 443 的 server 块里再加 `listen 8443 ssl http2; listen [::]:8443 ssl http2;`，用 `https://域名:8443/` 访问；面板会信任本机反代传来的 `X-Real-IP`，审计与登录限速记录真实客户端 IP。

---

## nginx HTTPS 反向代理

面板本身只提供 **HTTP**（没有内置 TLS，也不管理证书）。对公网或跨网访问时，请把面板绑定到 `127.0.0.1` 并用 nginx 终止 HTTPS。完整示例见 [`deploy/nginx-example.conf`](deploy/nginx-example.conf)，要点：

1. `config.json` 设置 `"host": "127.0.0.1", "port": 8098`（或保持 `0.0.0.0` 但让防火墙屏蔽 8098 的外部访问）。
2. 使用 [`deploy/nginx-example.conf`](deploy/nginx-example.conf)（把 `panel.example.com` 换成你的域名、证书路径按实际调整），获取证书：

   ```sh
   sudo certbot --nginx -d panel.example.com
   sudo nginx -t && sudo systemctl reload nginx
   ```

3. 关键配置：

   ```nginx
   map $http_upgrade $connection_upgrade {
       default upgrade;
       ''      close;
   }

   server {
       listen 443 ssl http2;
       server_name panel.example.com;
       ssl_certificate     /etc/letsencrypt/live/panel.example.com/fullchain.pem;
       ssl_certificate_key /etc/letsencrypt/live/panel.example.com/privkey.pem;

       client_max_body_size 64m;          # 8 MiB 分片上传留足余量

       proxy_http_version 1.1;
       proxy_set_header Host $host;
       proxy_set_header X-Real-IP $remote_addr;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
       proxy_set_header Upgrade $http_upgrade;
       proxy_set_header Connection $connection_upgrade;

       proxy_buffering off;               # Range 下载 / zip 流 / WebSocket
       proxy_request_buffering off;       # 上传分片直接透传
       proxy_read_timeout 3600s;          # 终端长连接
       proxy_send_timeout 3600s;

       location /api/terminal/ws {
           proxy_pass http://127.0.0.1:8098;
           proxy_http_version 1.1;
           proxy_set_header Upgrade $http_upgrade;
           proxy_set_header Connection $connection_upgrade;
           proxy_set_header Host $host;
           proxy_set_header X-Real-IP $remote_addr;
           proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
           proxy_set_header X-Forwarded-Proto $scheme;
           proxy_buffering off;
           proxy_read_timeout 3600s;
           proxy_send_timeout 3600s;
       }

       location / {
           proxy_pass http://127.0.0.1:8098;
       }
   }
   ```

说明：

- `/api/terminal/ws` 是网页终端的 WebSocket 路径，必须带 `Upgrade` / `Connection` 头与长超时；`proxy_buffering off` 保证终端输出、zip 流和 Range 下载不被 nginx 缓存到磁盘。
- 面板位于反向代理之后时，它看到的客户端地址是代理地址 `127.0.0.1`：审计日志记录的是代理 IP，登录限速（5 分钟 10 次）也按代理地址统一计数。如需按真实 IP 限速或审计，请在 nginx 层限制访问（`allow` / `deny`、Basic Auth 或仅 VPN 可达）。
- 会话 Cookie 为 `HttpOnly; SameSite=Lax`（未标记 `Secure`，因为面板自身只感知 HTTP），浏览器经 HTTPS 访问时仍会正常携带。
- 不要直接把 `0.0.0.0:8098` 暴露到公网。

---

### 面板内更新与自检修复（设置页）

- **面板更新**：设置页「面板更新」卡片 → 「检查更新」读取 GitHub 上 `ayane_panel/__init__.py` 的 `VERSION` 与本地比较；「立即更新」会下载最新源码、校验解压后覆盖程序文件（**保留 `config.json` 与数据目录**），随后自动重启：Linux systemd 服务（`Restart=always`）退出后自动拉起新版本；Windows / 非 systemd 环境由独立重启助手等旧进程退出后以相同参数启动新进程。页面轮询健康检查，恢复后自动刷新。也可在命令行执行 `sudo bash install.sh --upgrade`。
- **自检与修复**：设置页「自检与修复」卡片 → 「开始自检」检查：配置文件完整性（缺字段）、管理员密码哈希格式、数据目录存在且可写、会话密钥、上传注册表 / 应用商店注册表 JSON 有效性、审计日志文件、磁盘剩余空间；「一键修复」自动补齐缺失的默认配置项（不改已有值）、创建数据目录/审计文件、重新生成会话密钥、把损坏的 JSON 注册表备份为 `*.corrupt-<时间>` 后重置。
- 远端地址可用环境变量覆盖（如内网/镜像）：`AYANE_UPDATE_VERSION_URL`、`AYANE_UPDATE_TARBALL`。

---

## 安全说明

- **默认明文 HTTP**：面板默认监听 `0.0.0.0:8098`，仅适合可信内网或本机。跨网使用请配 nginx HTTPS（或 VPN / SSH 隧道），并在防火墙只放行 443。若只通过反向代理访问，把 `host` 改为 `127.0.0.1`。
- **口令存储**：PBKDF2-HMAC-SHA256，200,000 次迭代，16 字节随机盐；首次启动生成 16 位随机密码且只打印一次；登录密码至少 8 位；`password_hash` 为空或占位值的配置拒绝启动。
- **会话**：`ayane_panel_session` Cookie（`HttpOnly; SameSite=Lax; Path=/`），值为 `base64url(payload) + HMAC-SHA256 签名`；payload 含用户名、过期时间与 CSRF token；签名密钥为 `data/session_secret`（随机 32 字节，POSIX 下权限 600）。会话过期时间由 `session_hours` 控制。
- **CSRF**：所有非 GET/HEAD API 必须携带 `X-CSRF-Token` 请求头并与会话内 token 一致，否则 403。
- **登录限速**：同一 IP 5 分钟内失败 10 次后暂时返回 429。
- **Basic Auth**：`allow_basic_auth: true` 时仅可用于只读 GET API（脚本 / 探活）；写操作仍需 Cookie + CSRF。开启后等于把账号密码交给脚本明文存放，请仅在必要时启用。
- **终端**：`POST /api/terminal/token` 签发一次性、60 秒过期的 WebSocket token；连接经 `/api/terminal/ws` 升级。
- **命令执行**：所有外部命令使用参数数组、`shell=False` 调用；PID、端口、信号等数值参数强校验；PowerShell 命令为固定脚本模板，用户输入一律先经 `_ps_quote()` 单引号转义（`'` → `''`；含 U+2018–U+201F 弯引号时改用 UTF-8 Base64 表达式传值）再嵌入脚本，数值 / 枚举参数强校验白名单。
- **文件管理**：以运行账号权限操作，按"管理员全盘文件管理"设计——请务必保护好面板账号。上传 / 重命名 / 删除校验非法文件名与路径穿越；拒绝删除盘符根 / `/`；zip 打包跳过符号链接与上传临时文件；下载支持 Range。
- **计划任务 / 启动项 / 用户 / 防火墙写操作**：需要 root / 管理员权限；未提权时返回 `err.needs_admin` 而非 500。用户模块拒绝删除 root / 系统账号与当前运行账号。
- **运行账号**：Linux systemd 默认 `root`，Windows 计划任务默认当前管理员"最高权限"。面板权限等同于运行账号，请限制 8098 端口的访问来源。
- **审计**：写操作（结束进程、服务操作、文件写、上传、任务/启动项/用户/防火墙变更、改密、设置更新等）记录到 `data/audit.jsonl`。
- **数据与备份**：需要备份 `config.json` 与整个 `data_dir`（含 `session_secret` 与 `audit.jsonl`）。

---

## 平台能力矩阵

图例：✅ 完整支持 · ◐ 部分支持 / 只读或需额外条件 · ❌ 不支持。写操作在未提权（非 root / 非管理员）时返回 `err.needs_admin`。

| 模块 | Linux | Windows |
| --- | --- | --- |
| 总览 / 监控 | ✅ `/proc/stat`、`/proc/meminfo`、`/proc/loadavg`、`/proc/net/dev`、`/proc/diskstats`、`statvfs` | ✅ ctypes（`GetSystemTimes`、`GlobalMemoryStatusEx`、`GetIfTable2` 等），失败时 PowerShell 回退 |
| 进程 | ✅ `/proc/[pid]` 双采样 CPU%；`SIGTERM` / `SIGKILL` | ✅ CIM / PowerShell + ctypes；结束进程走 `taskkill`；拒绝 PID 0 / 系统空闲进程 / 面板自身 |
| 服务 | ✅ systemd（`systemctl` 列表与启停）；无 systemd → 服务不可用（`Unsupported`，能力矩阵 `reason=unsupported`） | ✅ `Get-Service` / `Start-Service` / `Stop-Service` 等；写操作需管理员 |
| 日志 | ✅ `journalctl`（级别、行数、过滤）+ `/var/log` 常见文件尾部 | ✅ 事件日志 System / Application / Security（Security 需管理员），级别与关键字过滤；带关键字搜索时只扫描最近事件窗口并标注截断 |
| 文件管理 | ✅ 从 `/` 起浏览；chmod 可用 | ✅ 盘符枚举与 Windows 路径；chmod 不可用（`err.unsupported`） |
| 网页终端 | ✅ `pty.fork` + `$SHELL`（缺省 bash）、`TIOCSWINSZ` resize | ✅ ConPTY（Win10 1809+）；失败回退 PowerShell 管道模式（逐行，无全屏程序，界面提示降级） |
| 计划任务 | ✅ 写入运行账号 crontab：`once` → `M H D M *`、`daily` → `M H * * *`、`weekly` → `M H * * <星期>`（Monday=0 → cron 1，Tuesday=1 → 2 … Saturday=5 → 6，Sunday=6 → cron 0，多选以逗号连接）、`boot` → `@reboot`；命令中的 `%` 写入时转义为 `\%`；`logon` ❌ 不支持；同时列出 crontab 中其它普通行与 systemd timer（均只读） | ✅ 任务计划程序：`ONCE` / `DAILY` / `WEEKLY` / `ONSTART`（boot）/ `ONLOGON`（logon）；列表、启停、运行、删除、新建 |
| 启动项 | ✅ systemd 已启用服务（可 enable / disable，需 root）；`~/.config/autostart`、`/etc/rc.local` 只读 | ✅ 注册表 `Run`（HKCU / HKLM / WOW6432Node）与启动文件夹；停用 = 删除 Run 值（HKLM 需管理员）；启动文件夹只读 |
| 用户与组 | ✅ `/etc/passwd` + 组信息；`useradd` / `userdel` / `usermod` / `chpasswd` / `gpasswd`（需 root）；管理员 = `sudo` / `wheel` 组 | ✅ `Get-LocalUser` / `Get-LocalGroup` 与对应 cmdlet（需管理员）；管理员 = `Administrators` 组 |
| Docker | ✅ `docker` CLI（或 `docker_bin`）；需当前账号有 Docker 权限 | ✅ `docker` CLI（Docker Desktop / Docker Engine on Windows）；未安装返回 `not_installed` |
| 应用商店 | ✅ Docker 应用（需 Docker 运行）+ 原生应用（apt + systemd，需 root；运行时 apt 设置 `NEEDRESTART_SUSPEND=1` 防 needrestart 挂起） | ✅ Docker 应用（需 Docker Desktop / Engine 运行）；原生应用 ❌（界面显示仅 Linux 可用） |
| 网络 | ✅ `ip` + `/etc/resolv.conf` + `ss` | ✅ PowerShell `Get-NetAdapter` + `Get-NetIPAddress` + `Get-NetRoute` + `Get-DnsClientServerAddress` + `netstat -ano` + 进程名映射 |
| 防火墙 | ✅ 自动探测：**ufw**（开关 / 增删规则）→ **firewalld**（只读列表）→ **nft**（只读规则摘要）；都无则 `backend=none` | ✅ Windows 防火墙（`Get-NetFirewallProfile` / `Get-NetFirewallRule` / `New-NetFirewallRule` 等，纯 PowerShell）；开关 / 增删规则；规则列表截取前 500 条 |
| 设置 / 审计 | ✅ | ✅ |

平台能力由 `GET /api/capabilities` 返回（模块键：`processes, services, logs, tasks, startup, users, docker, network, firewall, terminal, files, metrics`），前端据此隐藏或禁用按钮并显示原因翻译。

---

## 国际化（i18n）与新增语言

- 支持语言：`zh`（简体中文，默认）、`en`（English）、`ja`（日本語）。
- 切换入口：登录页与顶栏的语言切换；选择保存在 `localStorage["ayane-panel-lang"]`，也支持 URL 参数 `?lang=zh|en|ja` 与配置 `default_lang`（优先级：`localStorage` → `?lang=` → `default_lang`）；同时同步 `<html lang>`。
- 实现：`static/js/i18n.js`（`t(key, vars)`、`data-i18n` / `data-i18n-placeholder` / `data-i18n-title` 应用、派发 `ayane:lang` 事件）与 `static/js/i18n-data.js`（导出 `DICT = { zh: {...}, en: {...}, ja: {...} }`；若页面词典按模块拆分在 `static/js/i18n-pages/*.js`，则由 `i18n-data.js` 合并导出）。
- 后端不返回界面文案：错误以 `{"ok":false,"code":"err.xxx","message":"..."}` 返回，`code` 由前端 `err.*` 词典翻译；后端 `message` 只作英文调试备用。
- 数字、日期、字节单位使用浏览器 `Intl` 按当前语言格式化。

**新增一种语言（例如韩语 `ko`）**：

1. 在 `static/js/i18n-data.js` 的 `DICT` 中增加 `ko: { ... }`，补齐全部键（键以 `zh` 为基准）；若仓库使用 `static/js/i18n-pages/*.js` 分页面词典，则这些文件里也要各自加入 `ko` 词典。
2. 在 `static/js/i18n.js` 中把 `ko` 加入 `supported`，并在 `locale()` 中映射到 `ko-KR`。
3. 在登录页 / 顶栏的语言切换处加入韩语选项（`static/js/app.js` 及登录视图中的语言按钮）。
4. 如需通过设置页 / API 设置默认语言：在 `ayane_panel/api/settings_api.py` 的 `SUPPORTED_LANGS` 中加入 `ko`（同时可更新 `ayane_panel/config.py` 中的相关说明）。
5. 运行前端键一致性检查（需 Node，仅开发期使用）：

   ```sh
   node tests/test_i18n_keys.mjs     # 校验各语言键集合与 zh 一致
   ```

---

## 测试

后端测试只用标准库 `unittest`，在项目根目录运行：

```sh
python -m unittest discover -s tests -v
```

- Windows 本机实测约 1.5–2 分钟（含少量真实只读系统调用：进程、服务、日志、网络、指标采样等，以及等待采样线程的测试）；Linux 上通常更快。
- 测试覆盖：配置与 PBKDF2 密码、会话 / CSRF / 限速、审计、HTTP 路由 / 静态资源 / 路径穿越 / gzip、解析器纯函数（`/proc/*`、`ss`、`ufw`、`Get-Service` 等）、文件管理（分片续传 / 偏移冲突 / Range / zip 流 / 路径穿越）、指标采样与 API、进程 / 服务 / 日志、终端 WebSocket 与一次性 token、计划任务 / 启动项 / 用户、Docker / 网络 / 防火墙、应用商店（目录完整性、参数与自定义模板校验、Docker/Native 安装与卸载 mock、状态与持久化、API 与审计）等（对应 `tests/` 下各测试文件）。
- 本机实机测试遵守安全边界：只创建带唯一名字并立即清理的临时对象；不停止系统服务、不增删本机用户 / 组、不切换防火墙总开关（写路径主要靠 mock 子进程覆盖）。
- 前端与终端解析器测试（开发期使用 **Node**，不是运行依赖；Node 不可用时面板照常运行）：

  ```sh
  node --test tests/test_terminal_vt.mjs   # 自研 VT/ANSI 解析器与按键映射纯函数测试
  node tests/test_core_pages_helpers.mjs   # 核心页面辅助函数测试
  node tests/test_i18n_keys.mjs            # 中 / 英 / 日词典键一致性
  ```

---

## 目录结构

```
ayane-panel/
├── panel.py                     # 入口 CLI：python panel.py [--host --port --config --data-dir --set-password]
├── start.bat                    # Windows 启动脚本（双击）
├── start.sh                     # Linux / POSIX 启动脚本
├── install.ps1                  # Windows 一键安装 / 升级 / 卸载脚本（PowerShell）
├── install.sh                   # Linux 一键安装 / 升级 / 卸载脚本（curl | sudo bash）
├── config.example.json          # 配置字段模板（password_hash 留空，需 --set-password 生成）
├── package.json                 # {"name":"ayane-panel","private":true,"type":"module"}（声明 type=module，供 Node 跑前端 JS 单测；无依赖）
├── ayane_panel/                 # 后端（仅 Python 标准库）
│   ├── __init__.py              # 版本号
│   ├── config.py                # 配置读写、PBKDF2 密码哈希、首启随机密码
│   ├── auth.py                  # 会话 Cookie（HMAC 签名）、CSRF、登录限速、Basic Auth
│   ├── audit.py                 # 审计日志 data/audit.jsonl
│   ├── updater.py               # 面板自更新：检查版本、下载/覆盖代码、重启
│   ├── selfcheck.py             # 面板自检与一键修复
│   ├── errors.py                # 统一错误信封与平台异常映射
│   ├── httpd.py                 # ThreadingHTTPServer、路由、静态资源、gzip、WebSocket 升级、应用装配
│   ├── sampler.py               # 指标采样线程与 300 点环形历史
│   ├── files.py                 # 文件操作、分片上传、目录 zip 流、Range 下载（Content-Range/Accept-Ranges）
│   ├── terminal.py              # WebSocket 帧编解码、一次性 token、终端会话桥接
│   ├── appstore.py              # 应用商店：内置目录（Docker 16 + 原生 7）、校验、AppManager 异步安装与状态
│   ├── api/                     # 薄 API 层（参数校验 → 平台调用 → 审计）
│   │   ├── __init__.py          # register_all
│   │   ├── auth_api.py          # 登录 / 登出 / me / 改密 / health
│   │   ├── settings_api.py      # 默认语言 / 主题 / 刷新间隔；审计日志查询 GET /api/audit
│   │   ├── system_api.py        # 能力、指标、进程、服务、日志
│   │   ├── files_api.py         # 文件管理（Range 下载响应 206/416、分片上传、zip 流）
│   │   ├── terminal_api.py      # 终端 token 与 WS
│   │   ├── tasks_api.py         # 计划任务、启动项、用户与组
│   │   ├── net_api.py           # Docker、网络、防火墙
│   │   ├── apps_api.py          # 应用商店 /api/apps/*
│   │   └── panel_api.py         # 面板维护 /api/panel/*（更新 / 自检 / 修复）
│   └── platforms/               # 平台适配层（sys.platform 分支集中在 detect.py；auth_api.py 仅保留小幅降级判断，os.name 检查用于 files/config/httpd 的 chmod 与 Windows 差异）
│       ├── base.py              # Backend 契约、异常、能力键
│       ├── detect.py            # 选择 linux / windows 后端
│       ├── parsers.py           # 纯函数解析器（便于单测）
│       ├── linux.py             # Linux 实现
│       ├── windows.py           # Windows 实现
│       ├── pty_linux.py         # Linux pty 终端
│       ├── pty_windows.py       # Windows ConPTY 终端（含管道回退）
│       └── docker_cli.py        # 两平台共用的 Docker CLI 封装
├── static/                      # 原生 SPA（无框架、无构建、无 CDN）
│   ├── index.html
│   ├── css/panel.css            # 主题令牌、布局、组件、深浅主题、响应式
│   ├── css/pages-*.css          # 各页面专属样式（apps / core / files / terminal / system / net / settings）
│   └── js/
│       ├── i18n.js              # i18n 引擎
│       ├── i18n-data.js         # 中 / 英 / 日词典（页面词典在 i18n-pages/ 时由此合并）
│       ├── i18n-pages/          # 按页面拆分的词典（如存在）
│       ├── api.js               # fetch 封装、CSRF、错误码翻译、401 跳登录
│       ├── ui.js                # toast、modal、确认框、表格、图标等
│       ├── charts.js            # Canvas sparkline / 环形仪表 / 横条
│       ├── terminal.js          # 自制 VT/ANSI 模拟器与终端渲染
│       ├── app.js               # hash 路由、外壳、登录、语言与主题
│       └── pages/               # 各页面模块
│           ├── core.js          # 总览、监控、进程、服务、日志
│           ├── files.js         # 文件管理（双栏上传队列 + 目录浏览器）
│           ├── terminal.js      # 网页终端页
│           ├── system.js        # 计划任务、启动项、用户
│           ├── net.js           # Docker、网络、防火墙
│           ├── settings.js      # 设置、修改密码、审计日志
│           └── apps.js          # 应用商店（目录 / 已安装 / 安装弹窗 / 自定义应用）
├── deploy/
│   ├── ayane-panel.service      # Linux systemd 单元
│   ├── install-windows-task.ps1 # Windows 计划任务安装 / 卸载脚本
│   └── nginx-example.conf       # nginx HTTPS 反向代理示例
├── tests/                       # unittest（Python）+ Node 前端单测
└── docs/
    └── superpowers/             # 设计文档与实施计划
```

运行时数据（默认 `data/`，已加入 `.gitignore`）：`session_secret`、`audit.jsonl`、`uploads.json`；`config.json` 同样不入库。

---

## 许可证与第三方依赖

- **运行时零第三方依赖**：后端仅使用 Python 3.9+ 标准库（`http.server`、`socket`、`hashlib`、`hmac`、`ctypes`、`pty`、`winreg`、`subprocess` 等，按平台导入）；前端为原生 HTML / CSS / ES Modules，不引用任何 CDN、外部字体或 JS 库（终端模拟器、图表均为内置实现）。
- **开发期可选 Node**：仅用于运行前端 JS 单元测试（VT 解析器、i18n 键一致性），不是运行依赖。
- **字体**：界面按 `Inter` + 系统无衬线回退渲染，不打包字体文件。
- **许可证**：[MIT License](LICENSE) © 2026 NEXUS-desig。欢迎 Star、Issue 与 PR。
