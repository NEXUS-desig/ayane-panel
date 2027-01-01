# 绫音运维面板（Ayane Panel）设计文档

- 日期：2027-01-01
- 状态：待确认
- 项目目录：`ayane-panel`
- 关系：**全新独立项目**，不依赖也不改动 `ayane-host-monitor`（8099）与其它绫音站点

## 1. 意图与背景

想要一套"像 Linux 服务器运维管理面板（宝塔 / 1Panel / Cockpit 一类）"的单机运维面板，同时能在 **Windows 与 Linux** 上运行，界面与功能统一，带 **中 / 英 / 日** 国际化。目标场景：管理家里的 Linux 服务器（192.168.1.10）以及 Windows 机器（管理员本机或局域网内 Windows 主机）。

已确定（用户拍板）：

- 全新独立项目
- 功能范围（四组全选）：监控 + 文件 + 终端；服务 + 进程 + 日志；计划任务 + 启动项 + 用户；容器 + 网络 + 防火墙。"结合各厂商 Linux 控制面板和 Windows 控制面板做一套"
- 后端 **Python 3 零依赖**（仅标准库）
- 国际化 **简体中文（默认）/ English / 日本語**，可运行时切换

## 2. 目标 / 非目标 / 反目标

### 目标
- 同一套代码在 Linux 与 Windows 上运行：`python panel.py`（Windows 双击 `start.bat`，Linux 用 `start.sh` / systemd）。
- 一个 Web 面板覆盖：总览、实时监控、进程、服务、文件管理、网页终端、日志、计划任务、启动项、用户与组、容器（Docker）、网络、防火墙、设置、审计。
- 界面默认中文，可切 English / 日本語；语言选择持久化；后端错误用错误码，由前端翻译。
- 对不可用的平台能力优雅降级（接口返回 capability，界面隐藏或标注"当前系统不可用/需要管理员权限"）。
- 所有写操作有确认、有审计日志；不引入命令注入。
- 零第三方依赖：无需 pip/npm 安装；前端无构建步骤。

### 非目标（v1 不做）
- 多节点/集群、被管节点 Agent、远程 SSH 纳管（终端里可自行 ssh）。
- 软件商店/一键部署、网站（nginx 站点）与数据库专项管理——列为后续扩展方向。
- Windows 计划任务的高级触发条件编辑（v1 支持查看/启用/停用/运行/删除/新建基础任务）。
- 自带 HTTPS 证书管理（面板本身 HTTP，文档给出 nginx 反代 HTTPS 方案）。

### 反目标（做成这样算失败）
- 只有 Linux 能跑、Windows 只是占位。
- 需要先装 Python 第三方包或 Node 才能启动。
- 界面只有中文硬编码或只有英文。
- 通过 `shell=True` 拼接用户输入执行命令。
- 默认密码可登录却不提示修改。

## 3. 约束

- Python ≥ 3.9（仅标准库：`http.server`、`socket`、`subprocess`、`ctypes`、`pty`、`winreg` 等按平台导入）。
- 单进程；默认监听 `0.0.0.0:8098`（可在配置/命令行改）；配置 `config.json` 与数据目录 `data/` 位于项目根或 `--data-dir`。
- 系统时区按本机；界面时间用浏览器本地时区 + `Intl` 格式化。
- 需要管理员/root 的模块在非提权时只读或返回 `needs_admin`，界面顶部显示提示条。
- 品牌与视觉延续绫音系列：暖纸 `#f2eee5` / 墨黑 `#0b0b0c` + 橙 `#ff6b45` / `#a53a17`，Inter + 等宽数字，深浅双主题；产品名暂定「绫音运维面板 / AYANE PANEL」（可随时改）。

## 4. 方案选择（Approach）

### 4.1 总体架构
- **A. Python 标准库 HTTP 服务 + 原生 SPA（选定）**：`ThreadingHTTPServer` + 手写路由；前端 `static/` 原生 HTML/CSS/JS 单页应用；WebSocket 终端手写 RFC6455。理由：符合零依赖与跨平台；不需要构建工具链。
- B. 复用 8099 `ayane-host-monitor` 代码——用户选"全新独立项目"，排除；只借鉴其功能清单与交互经验。
- C. FastAPI/Flask 等框架——违反零依赖，排除。

### 4.2 平台抽象
- **A. 平台适配层（选定）**：`ayane_panel/platforms/{base,linux,windows,detect}.py`，每个能力模块（进程/服务/日志/任务/启动项/用户/网络/防火墙/系统指标）在 `linux.py`、`windows.py` 各实现同一组函数；业务层只调统一接口，不写散落的 `if os.name`。缺失能力抛 `Unsupported`，API 统一转换为 `capability` 标记。
- B. 每模块内部 `if sys.platform == ...` 分支——重复、难测，排除。

### 4.3 终端实现（用户已确认：完整终端）

- Linux：`pty.fork()` + 用户 `$SHELL`（默认 bash），`TIOCSWINSZ` 处理 resize。
- Windows：ctypes 调用 **ConPTY**（`CreatePseudoConsole` + `CreateProcessW`，Win10 1809+），失败时回退到管道模式运行 `powershell.exe`（仅逐行命令，界面给出降级提示）。
- 传输：`/api/terminal/ws` WebSocket：
  - 服务端 → 客户端：**二进制帧 = PTY 原始输出字节**（客户端用 `TextDecoder("utf-8", {stream:true})` 流式解码，天然处理跨帧 UTF-8）；文本帧 JSON 仅作控制消息 `{"type":"exit","code":N}`、`{"type":"error","code":"..."}`。
  - 客户端 → 服务端：文本帧 JSON `{"type":"in","data":"..."}`、`{"type":"resize","cols":C,"rows":R}`、`{"type":"ping"}`。
- 前端 `terminal.js`：**自制轻量 VT/ANSI 模拟器**（不引 xterm.js），目标让 `vim`、`htop`、`top`、`less`、`sudo` 密码提示等常见全屏/交互程序正常可用：
  - 字符网格 + 回滚缓冲（默认 1000 行）；等宽字体渲染；
  - 状态机解析器支持跨 WebSocket 帧被截断的转义序列（DCS/OSC 忽略或最小处理）；
  - CSI：光标移动 `A/B/C/D/E/F/G/H/f`、清屏/清行 `J/K`、插入/删除行 `L/M`、插入/删除字符 `@/P`、滚动区域 `r` + `S/T`、`m` SGR 颜色（16 色 + 256 色 + 粗体/反显/下划线/暗淡）、`?1049h/l` 备用屏、`?25h/l` 光标显隐、`n` 光标位置查询回写响应；
  - 控制字符：`\r \n \b \t \a`、保存/恢复光标 `7/8`、`ESC c` 复位；
  - 输入：键盘事件 → 转义序列（方向键、Home/End/PgUp/PgDn、F1-F12、Ctrl 组合、Tab、Backspace），粘贴多行；`ResizeObserver` 计算行列并发送 resize；
  - 滚动回看用鼠标滚轮（在备用屏外）；
  - 测试：解析器用 vitest 之外的纯 JS 自测页面/单元脚本（Node 运行纯函数部分）+ Windows 实机用 PowerShell 交互 + 启动 `vim`/`htop`(若可用) 截图验证。

### 4.4 前端
- 原生 SPA（hash 路由 `#/dashboard` 等），无框架无构建；CSS 变量做主题令牌；图表用 Canvas 手绘 sparkline（60 点环形缓冲），不引第三方图表库。
- i18n 引擎：`static/js/i18n.js` + `i18n-data.js`，键为语义 key（`nav.dashboard`、`proc.killConfirm`），`t(key, vars)`，`data-i18n` / `data-i18n-attr` 属性，`localStorage["ayane-panel-lang"]`、`?lang=`，`<html lang>` 同步；数字/日期用 `Intl`。

## 5. 详细设计

### 5.1 目录结构

```
linux windows面板/
├── panel.py                     # 入口：python panel.py [--host --port --config --data-dir --set-password]
├── ayane_panel/
│   ├── __init__.py              # 版本号
│   ├── config.py                # 配置读写、PBKDF2 密码哈希、默认配置、随机首启密码
│   ├── auth.py                  # 登录页/会话 Cookie(HMAC 签名)/CSRF/登出/改密
│   ├── audit.py                 # 审计日志 data/audit.jsonl
│   ├── httpd.py                 # ThreadingHTTPServer、路由表、JSON、静态、gzip、Range、错误处理
│   ├── sampler.py               # 指标采样线程（CPU/内存/磁盘/网络/负载/进程 Top）
│   ├── files.py                 # 文件管理：列表/搜索/读/写/新建/删除/重命名/上传分片/下载 Range/目录 zip 流
│   ├── terminal.py              # WebSocket 服务端 + 会话（调用 platforms 终端）
│   ├── api/                     # 各模块 API 处理函数（薄层：参数校验 → 平台调用 → 审计）
│   │   ├── system.py  procs.py  services.py  logs.py  tasks.py  startup.py
│   │   ├── users.py   docker.py network.py  firewall.py  files_api.py
│   │   └── settings.py terminal_api.py auth_api.py
│   └── platforms/
│       ├── base.py              # Capability、错误类型、数据结构约定
│       ├── detect.py            # 选择 linux/windows 后端、is_admin()
│       ├── linux.py             # Linux 实现（/proc、systemd、crontab、/etc/passwd、ufw/firewalld/nft、ip、ss、docker CLI）
│       ├── windows.py           # Windows 实现（ctypes + PowerShell/sc/net/netsh/docker CLI）
│       └── parsers.py           # 纯函数解析器（/proc/stat、ss、netstat、ufw、netsh、Get-Service JSON 等），便于单测
├── static/
│   ├── index.html
│   ├── css/panel.css            # 令牌、布局、组件、深浅主题、响应式
│   └── js/
│       ├── i18n.js  i18n-data.js（zh→en/ja 词典）
│       ├── api.js               # fetch 封装、CSRF、错误码翻译、401 跳登录
│       ├── ui.js                # toast、modal、表格、确认框、图标(SVG)
│       ├── charts.js            # sparkline / 环形仪表
│       ├── terminal.js          # xterm 风格最小终端（textarea + 行缓冲输出 + 键盘转发 + resize）
│       └── app.js               # 路由 + 各页面视图
├── tests/                       # unittest（stdlib）
├── deploy/                      # ayane-panel.service（Linux）、install-windows-service.ps1/bat（任务计划）、nginx 反代示例
├── config.example.json
├── start.bat  start.sh
├── README.md
└── docs/
```

### 5.2 配置（`config.json`）

```json
{
  "host": "0.0.0.0",
  "port": 8098,
  "username": "admin",
  "password_hash": "pbkdf2_sha256$<salt_hex>$<hash_hex>",
  "session_hours": 12,
  "refresh_seconds": 2,
  "default_lang": "zh",
  "default_theme": "auto",
  "allow_basic_auth": false,
  "docker_bin": "",
  "audit_log": true,
  "data_dir": "data"
}
```

- 首次启动无 `config.json`：自动生成随机强密码（控制台打印一次），写入 PBKDF2 哈希；默认 `host=0.0.0.0`、`port=8098`，启动日志打印访问地址与首次密码提示。
- `python panel.py --set-password [用户]` 交互式改密（Windows/Linux 通用）。
- 配置 `config.json` 权限 600（POSIX）。
- 会话密钥持久化到 `data/session_secret`（随机 32 字节）。

### 5.3 认证与安全

- 登录：`POST /api/auth/login {username,password}` → 校验 PBKDF2 → 下发 `ayane_panel_session` Cookie（`HttpOnly; SameSite=Lax; Path=/`，值 = `base64(payload).sig`，HMAC-SHA256，payload 含用户、过期时间、CSRF token）。
- 除 `/api/auth/login`、`/api/health`、静态资源与登录页外，全部 API 需有效会话；未登录 API 返回 401 JSON（页面跳登录视图）。
- 所有非 GET API 需 `X-CSRF-Token` 头，与 Cookie 中签名值内 csrf 比对，不符 403。
- 可选 Basic Auth（`allow_basic_auth: true`）供脚本调用，仅在有明确配置时开启。
- 登录失败限速：同 IP 5 分钟内 10 次失败后暂时 429。
- 命令执行规范：`subprocess.run([argv...], shell=False)`；用户输入只以参数形式传递，数值型（PID/端口/信号）强校验；PowerShell 调用用 `-NoProfile -NonInteractive -Command` 固定脚本 + 通过参数/环境变量传值，禁止把用户输入拼进脚本字符串。
- 路径操作：`os.path.realpath` 规范化；文件接口按管理员全盘权限设计（面板即管理工具），但上传/重命名/删除校验非法文件名与穿越；zip 打包跳过符号链接与临时 `.part`。
- 审计：所有写操作记录到 `data/audit.jsonl`（时间、用户、IP、action、target、ok），UI「设置 → 审计日志」可分页查看。

### 5.4 功能模块与平台能力矩阵

| 模块 | 页面能力 | Linux 实现 | Windows 实现 |
| --- | --- | --- | --- |
| 总览 / 监控 | CPU 总体+每核、频率/负载、内存/交换、磁盘用量与 IO、网络速率、在线时长、主机信息、Top 进程、历史 sparkline（浏览器端 60 点） | `/proc/stat`、`/proc/meminfo`、`/proc/loadavg`、`/proc/uptime`、`/proc/diskstats`、`/proc/net/dev`、`os.statvfs` | ctypes：`GetSystemTimes`、`GlobalMemoryStatusEx`、`GetTickCount64`、`GetDiskFreeSpaceExW`、`GetIfTable2`（iphlpapi）；磁盘卷枚举 `GetLogicalDrives`；失败回退 PowerShell |
| 进程 | 列表（PID/名称/用户/CPU%/内存/命令行/状态）、排序搜索、结束进程（可选强杀） | `/proc/[pid]/{stat,status,cmdline,io}` 两次采样算 CPU% | ctypes：`CreateToolhelp32Snapshot` + `OpenProcess` + `GetProcessTimes`/`GetProcessMemoryInfo`；结束 `TerminateProcess`（或 `taskkill /PID /F`） |
| 服务 | 列表（名称/显示名/状态/启动类型）、启动/停止/重启/启用/禁用 | `systemctl list-units --all --type=service --output=json` + `list-unit-files`；操作 `systemctl start/stop/restart/enable/disable`（无 systemd 时只读 `service --status-all`） | PowerShell `Get-Service`（Name/DisplayName/Status/StartType）→ JSON；`Start-Service`/`Stop-Service`/`Restart-Service`/`Set-Service -StartupType` |
| 日志 | 日志源列表 + 最近 N 行，按关键字过滤，自动刷新开关 | `journalctl`（可按 unit、优先级、时间窗，`-o short-iso`）+ `/var/log` 常见文件 tail | PowerShell `Get-WinEvent`（System/Application/Security 通道，Level/时间/关键字过滤）+ 自定义文件 tail |
| 文件管理 | 双栏（本机待上传队列 / 服务器目录），列表、面包屑、盘符（Win）、新建文件夹/文件、编辑文本、下载（Range 流式）、目录 zip 流打包下载、分片断点续传上传（8MB，暂停/续传/取消）、重命名、删除、复制路径、搜索、chmod（仅 POSIX） | 通用 | 通用（盘符列表、路径分隔符处理、隐藏部分系统只读提示） |
| 终端 | 完整网页终端（自制 VT/ANSI 模拟器，支持 vim/htop/less 等全屏交互程序），新建/关闭会话，resize，复制输出 | `pty.fork` + `$SHELL` | ConPTY（ctypes），失败回退 PowerShell 管道模式（界面提示降级） |
| 计划任务 | 列表、启用/停用、立即运行、删除、新建；**跨平台统一结构化表单**：类型 `once`（一次，日期+时间）/ `daily`（每天 HH:MM）/ `weekly`（每周几 + HH:MM）/ `boot`（开机）/ `logon`（登录，仅 Windows）；字段：名称、类型、时间/日期/星期、命令 | 转成 crontab 行写入运行账号（默认 root）的 crontab：once → `M H D M *`、daily → `M H * * *`、weekly → `M H * * 1,3,5`、boot → `@reboot`、logon → 不支持；另列 `/etc/cron.d` 只读 + systemd timers 只读 | `schtasks /Create /TN <名> /TR <命令> /SC ONCE|DAILY|WEEKLY|ONSTART|ONLOGON [/ST HH:MM] [/SD 日期] [/D 星期] /F`；`/Change /ENABLE|/DISABLE`、`/Run`、`/Delete /F`；列表 `Get-ScheduledTask`（名称/路径/状态/动作/触发器摘要） |
| 启动项 | 列表、启用/停用（可支持的类型） | `systemctl list-unit-files --state=enabled`（可 disable/enable）；`/etc/rc.local` 存在则显示；`~/.config/autostart/*.desktop` 列表（只读） | 注册表 `HKCU/HKLM (Software\Microsoft\Windows\CurrentVersion\Run, RunOnce, WOW6432Node)` 读写删除（winreg）+ 启动文件夹列表 + 登录触发的计划任务（只读） |
| 用户与组 | 列表（用户名/UID/组/状态/家目录/说明）、新建用户、删除、锁定/解锁、改密、加入/移出组（本地组） | `/etc/passwd` + `getent group`；`useradd`/`userdel`/`usermod -L|-U`/`chpasswd`/`gpasswd` | PowerShell `Get-LocalUser`/`Get-LocalGroup`/`Get-LocalGroupMember`；`New-LocalUser`/`Remove-LocalUser`/`Enable-LocalUser`/`Disable-LocalUser`/`Set-LocalUser`/`Add-LocalGroupMember`/`Remove-LocalGroupMember` |
| 容器 | Docker 状态、容器列表（状态/镜像/端口/创建时间）、启动/停止/重启/删除、日志查看、镜像列表 | `docker` CLI（ps -a --format json、images、start/stop/restart/rm、logs --tail、stats --no-stream） | 同左（Docker Desktop 或 Docker Engine on Windows）；未安装则返回 `unavailable` 状态卡片 |
| 网络 | 网卡与 IP/掩码/MAC/状态、默认网关、DNS、监听端口（端口/地址/进程）、连接摘要 | `ip -j addr`、`ip route`、`/etc/resolv.conf`、`ss -tulpn` | PowerShell `Get-NetIPConfiguration`/`Get-NetAdapter` → JSON；`netstat -ano` + 进程名映射 |
| 防火墙 | 状态（启用/关闭、默认策略）、规则列表（名称/方向/动作/端口/协议/启用）、启用/禁用防火墙、新增规则、删除规则 | 自动探测：ufw（`ufw status verbose`、`ufw allow/delete/--force enable|disable`）→ firewalld（`firewall-cmd --list-all --json` 等）→ nft（`nft -j list ruleset`，增删规则能力受限时只读）；不同后端 capability 不同 | PowerShell `Get-NetFirewallProfile` + `Get-NetFirewallRule`/`Get-NetFirewallPortFilter`；`Set-NetFirewallProfile -Enabled`、`New-NetFirewallRule`、`Remove-NetFirewallRule`、`Enable/Disable-NetFirewallRule`；netsh 回退 |
| 设置 | 改密、默认语言/主题、刷新间隔、监听地址（需重启提示）、审计日志查看 | 通用 | 通用 |

通用 API 约定：成功 `{"ok":true,"data":...}`；失败 `{"ok":false,"code":"err.xxx","message":"..."}`（`message` 英文备用，前端按 `code` 翻译）；能力：`GET /api/capabilities` 返回各模块 `{available:bool, reason:"unsupported|needs_admin|not_installed"}`，前端据此隐藏按钮/显示提示。

### 5.5 指标采样

- `sampler.py` 后台线程每 `refresh_seconds`（默认 2s）采样一次，存最近 300 点环形缓冲（约 10 分钟）与最近一次完整快照；`/api/stats` 直接读快照（毫秒级返回）。
- CPU% 由两次采样差值计算（每核 + 总体）；网络速率、磁盘 IO 同样差值；Windows 侧首次采样后平滑。
- `/api/health` 无需认证，返回 `{"status":"ok","version":...}` 用于探活。

### 5.6 前端页面与视觉

- 登录页：居中卡片，品牌、用户名/密码、语言切换、错误提示。
- 主框架：左侧导航（分组：概览 / 系统 / 运维 / 网络 / 设置），顶部栏（页面标题、主机名 + OS 徽标、刷新间隔、语言切换 中/EN/日、主题切换、用户/登出）；窄屏侧栏抽屉化。
- 各页面统一结构：页头（标题 + 说明 + 主操作按钮）→ 提示条（needs_admin/unavailable）→ 内容卡片（表格/卡片/工具）。表格支持搜索过滤、分页或"显示更多"、行内操作、危险操作红色确认弹窗。
- 终端页：深色终端区域（xterm 风格配色、等宽字体）、连接状态、新建会话按钮。
- 文件页：双栏布局（左上传队列 / 右目录浏览器），拖放上传，行内进度条。
- 国际化：所有可见文字走 `t()`；日期时间 `Intl.DateTimeFormat(lang)`；数字/字节单位按语言格式化（`B/KB/MB/GB`）；后端错误码映射到词典（`err.needs_admin` 等）。
- 无障碍：键盘可操作弹窗、focus 样式、对比度满足 4.5:1、`prefers-reduced-motion` 降级。

### 5.7 运行账号与 Windows 实现要点

- **运行账号（已定）**：
  - Windows 安装模式默认：计划任务**在管理员账号登录时以最高权限启动**（`-/RL HIGHEST`，交互式会话），这样启动项（HKCU Run）、计划任务、终端（ConPTY 需要交互会话）都作用于管理员账号本身。无头服务器场景可改用 SYSTEM 开机启动（文档化备选，并在界面提示 HKCU/终端模块受限）。
  - Linux 安装模式默认：systemd 单元以 **root** 运行（同宝塔/1Panel 惯例，全部模块可用）；文档说明可用普通用户运行但服务/用户/防火墙等写操作会 `needs_admin`。
  - 界面顶部展示"当前运行账号 + 是否提权"，未提权时给出 `needs_admin` 提示条。
- 提权检测：`ctypes.windll.shell32.IsUserAnAdmin()`；非管理员时服务/防火墙/用户/计划任务等写操作返回 `needs_admin`，界面顶部提示"以管理员身份运行"。
- PowerShell 调用统一封装：`powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -OutputFormat Text -Command <固定脚本>`，输出 `ConvertTo-Json -Depth 4 -Compress`；设置 `Console.OutputEncoding=UTF8` 头；带超时（默认 20s）与错误包装；启动时探测可用性并缓存。
- 路径：统一 `pathlib`/`os.path`；盘符列表 `string.ascii_uppercase` + `os.path.exists("X:\\")`。
- 控制台编码：子进程输出以 UTF-8 读取（PowerShell 输出强制 UTF-8；Linux 命令 `LANG=C.UTF-8` 或二进制解码兜底）。
- Windows 服务安装：`deploy/install-windows-service.ps1`（计划任务 `schtasks /Create /SC ONSTART /RU SYSTEM` 或 NSSM 说明，零依赖优先任务计划）。
- Linux systemd：`deploy/ayane-panel.service`。

### 5.8 测试与验收（用户已确认：先 Windows 实测）

- 验收口径：**本机 Windows 11 真实跑通**全部模块与界面；**Linux 端以解析器/单元测试验证**，真机部署到 192.168.1.10 留作后续单独运维动作（届时另行征得同意，不作为 v1 完成标准）。
- `python -m unittest discover -s tests -v`（仅标准库）：
  - 配置与密码哈希、会话签名/过期、CSRF、登录限速；
  - `parsers.py` 纯函数：/proc/stat、/proc/meminfo、ss、netstat、ufw、netsh、Get-Service、Get-NetFirewallRule 等样例输出解析；
  - 文件：分片上传/续传/偏移 409/取消/隐藏 `.part`、Range 206/416、目录 zip 流、路径穿越防护；
  - API 冒烟：临时数据目录 + 随机端口起真实服务，登录 → 各 GET 接口 200/结构校验 → 写操作审计记录；
  - 审计日志、错误码；终端 VT 解析器纯函数测试（Node 跑 `terminal.js` 的解析部分）。
- 在本机 Windows 11 实际启动面板验证 Windows 后端（真实 API 返回进程/服务/网络/防火墙等数据）与界面（无头 Edge CDP 截图，三语切换、深浅主题、终端跑交互程序；注意清理孤儿 msedge 进程）。
- README：功能介绍、启动方式（Win/Linux）、配置说明、首次密码、systemd/任务计划安装、nginx HTTPS 反代示例、安全说明、i18n 扩展方法、截图。

### 5.9 本机实测的安全边界（已定）

在本机 Windows 11 上做真实验证时，允许的"写"仅限以下**临时、唯一命名、用完立即清理**的对象，以及单元测试里的 mock：

- 临时文件/目录（项目 `data/`、临时目录）；
- 临时计划任务（名称带 `AyanePanelTest-<随机>`，测完删除）；
- 临时防火墙规则（名称带 `AyanePanelTest-<随机>`，测完删除）；
- 临时注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 下的测试值（测完删除）；
- 自己启动的测试进程（如 `python -c "import time; time.sleep(...)"`）可被结束。

不允许：改动/停止系统现有服务、创建或删除本机用户/组、切换防火墙总开关或配置、修改真实启动项、改动系统注册表其它位置、动 `192.168.1.10` 或其它主机。这些模块的写路径靠单元测试（mock 子进程）+ 实机只读验证覆盖。

## 6. 实现顺序（建议计划）

1. 骨架：config/auth/httpd/审计/静态壳 + 登录 + i18n 引擎 + 主题 + 路由。
2. 平台层 base/parsers + 系统指标 + 总览/监控页（先 Windows 实机、Linux 解析器测试）。
3. 进程、服务、日志。
4. 文件管理（复用成熟交互设计，重写干净实现）+ 终端（Linux pty / Windows ConPTY）。
5. 计划任务、启动项、用户与组。
6. 容器、网络、防火墙。
7. 设置页、审计页、README、部署脚本、整体测试与 Windows 实机验证。

## 7. 留给实现者的决定

- 具体 CSS 组件命名、sparkline 实现细节、终端最小实现的渲染细节。
- PowerShell 脚本的具体写法与超时值（在约束内）。
- 表头文案措辞、图标选择。
