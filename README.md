# Token Monitor

轻量 Windows 桌面小插件，只监控阿里云百炼 Token Plan 的配额用量。

依赖：`pystray` + `Pillow` + `requests`。用量卡片是 Pillow 绘制的无边框原生窗口，
不加载浏览器内核。启动后驻留系统托盘，左键打开卡片。

## 快速开始

```powershell
cd "C:\Users\Admin\Documents\token-monitor"
pip install -r requirements.txt
python monitor.py
```

首次启动会自动从 `config.example.json` 复制一份 `config.json`。百炼的鉴权见下文。

## 交互

- **左键单击托盘图标**：打开用量卡片。卡片显示当月已用百分比、剩余百分比、
  已用／总额 Credits（绝对值，取自网关的 `per1MonthUsedCredits`／`per1MonthTotalCredits`）、
  分段进度条、重置时间，以及其他配额窗口。有额度包时，provider 行右侧显示
  额度包剩余 Credits 和剩余百分比。卡片下方是每日 token 热力图，见下文。
- **关闭卡片**：Esc、再点托盘图标，或点击屏幕其他位置。
- **卡片底部**：左侧刷新按钮，右侧 View details，打开百炼 Token Plan 订阅页。
- **热力图悬停**：鼠标移到某一天的格子上，标题行左侧显示日期，右侧显示当日
  tokens 与缓存命中率；移开恢复为「Daily tokens」与近 30 天缓存命中率。
- **右键菜单**：Show usage、Refresh now、Reload config、Bailian login (browser)
  （登录进行中时变成 Cancel login）、Open config folder、Quit。
- **托盘图标**：透明背景的 Windows 原生风格线性图标，柱状比例对应当月已用比例。

状态颜色：

- 白/灰图标 — 用量 < 60%
- 黄色小点 — 60% ≤ 用量 < 85%
- 红色小点 — 用量 ≥ 85%
- 灰色斜线 — 还没拿到数据，或最近一次抓取失败

## 每日用量热力图

卡片底部固定显示近 20 周的每日 token 热力图，网格左右与上方文字列对齐。每列是一周，每行是周一至周日；
格子颜色按当日总 tokens 相对窗口最大值的平方根分 4 档，最高档与卡片薄荷绿一致。

数据口径：

- **指标**是网关返回的每日 `total_tokens`（一般接近 input + output，另可能包含
  image_tokens 等其它类型；input 含缓存命中部分），不是 Credits。不同模型的
  Credits 单价不同，所以热力图表示活跃度，不是费用。
- **缓存命中** = `cached_tokens / input_tokens`，与 Token Plan 用量详情页的缓存命中率
  一致。标题行右侧显示近 30 天汇总值（先加总再相除）；悬停单日显示当日值。
- **数据来源**是百炼控制台 Token Plan 个人版「用量详情」页同一 Console 接口
  （`platform-model.getModelMonitorDataWithOss`，带 `productMode: TokenPlanPersonal`）。
  只统计 Token Plan 套餐调用（`workspace_id=token-plan`）；按量计费 API Key 的
  模型用量、以及未带该参数的监控数据都不在这里。网关只保留最近 30 天。
- **历史累积**：每次拉到的最近 30 天每日点会覆盖合并进同目录的
  `usage-history.json`；本地保留最近 140 天（与 20 周热力图窗口一致，约 15 KB，
  不会占盘）。超过 30 天的日期只存本地，逐日累积后热力图会自然填满。
  换账号时删除该文件，避免旧账号历史混入。文件带数据源标记，旧版本用错口径
  生成的历史会被自动忽略。没有记录的日期（历史开始前，或本机长时间未运行
  留下的空档）是「无数据」底色；有记录但用量为零的日期是「零用量」底色。
- **刷新节奏**：日用量在配额刷新之后、锁外拉取，每 15 分钟最多一次；失败不影响
  配额与托盘。当日为部分日，数值随刷新增长。
- **不含按量计费**：「模型用量」页里按量计费 API Key 的 57M/98% 不会出现在这里；
  与 Token Plan 是两套账。
- **每日 Credits 拿不到**：Token Plan 用量接口只返回当前订阅周期的累计值，
  没有按日拆分。热力图不改用本机 Credits 差分，避免漏掉未运行的时段。

## 启动与内存

卡片是原生窗口：Pillow 直接画成位图，由 Windows 贴到屏幕上。不加载浏览器内核，
打开卡片没有初始化等待，关闭后也不占用额外进程。

实测（Python 3.12，本机，冻结 exe，完成一次额度抓取后，整组进程）：

| 阶段 | 耗时 | 工作集 |
| --- | --- | --- |
| 托盘就绪，未开卡片 | 约 0.5 秒 | 约 55 MB |
| 卡片打开 | 即时 | 约 60 MB |

任务管理器"内存"列（私有工作集）约 33 MB。卡片打开后不再增长，也没有 `msedgewebview2` 子进程。

上一版用 WebView2 渲染卡片。打开一次后 Python 进程约 107 MB，另有 6 个
`msedgewebview2.exe` 合计约 320 MB；隐藏卡片不会释放，首次打开还要等约 3.5 秒。

## 配置说明

`config.json` 顶层字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `refresh_interval_seconds` | int | 后台刷新间隔，默认 300 |
| `request_timeout_seconds` | int | 单次请求超时，默认 10 |
| `providers` | array | 要监控的 provider 列表 |

provider 字段：

| 字段 | 说明 |
| --- | --- |
| `name` | 显示名 |
| `type` | `bailian_token_plan`（或 `bailian`） |
| `disabled` | 设为 true 时不抓取 |
| `details_url` | 卡片 View details 打开的地址 |
| `failure_pause_cycles` | 连续失败时跳过多少轮再重试，默认 5 |

其他 `type` 会报错并显示在卡片上，不会静默忽略。

### 阿里云百炼 Token Plan

百炼没有开放 `sk-sp-` API Key 的额度查询接口；`sk-sp-` 只用于模型调用。
本程序直接调用 `bl usage token-plan` 使用的同一个 Console 网关，不依赖 Node 进程。
鉴权有两种方式，推荐用 AccessKey 自动续期。

#### 方式一：AccessKey 自动续期（推荐）

配置阿里云 AccessKey 后，程序会调用 `GenerateCLIAccessToken` 换取临时令牌。
临时令牌约 20 分钟有效，程序在过期前自动刷新，不需要浏览器登录。

主账号的 AccessKey 可直接使用。RAM 用户需要同时满足：

- RAM 系统策略 `AliyunTokenPlanReadOnlyAccess`
- RAM 系统策略 `AliyunBSSReadOnlyAccess`
- 自定义策略允许 `modelstudio:GenerateCLIAccessToken`
- 百炼控制台「账号管理」里的管理员或订阅套餐权限

自定义策略内容：

```json
{
  "Version": "1",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "modelstudio:GenerateCLIAccessToken",
      "Resource": "*"
    }
  ]
}
```

建议新建只读 RAM 用户，不要使用带写权限的密钥。AccessKey 只发送到
`modelstudio.<region>.aliyuncs.com`。

配置方式二选一。交给百炼 CLI 保存：

```powershell
bl auth login --open-api --access-key-id <AccessKey ID> --access-key-secret <AccessKey Secret>
```

或者直接写进 `config.json`：

```json
{
  "name": "Bailian Token Plan",
  "type": "bailian_token_plan",
  "access_key_id": "LTAI...",
  "access_key_secret": "..."
}
```

#### 方式二：Console 会话（会过期）

不配置 AccessKey 时，回退到 `bl auth login --console` 写入的会话。
该会话约 24 小时过期，过期后需要重新登录：

```powershell
npm install -g bailian-cli
bl auth login --console
```

过期时卡片显示 `console session expired; run: bl auth login --console`，
并给出 Login 按钮。额度包（用量包）通过同一个 Console 网关的 `addon/summary`
读取，无需额外配置；卡片在 provider 行右侧显示 `Add-on 剩余 / 剩余%`。右键菜单里的 `Bailian login (browser)` 会在后台执行同一条命令，
浏览器登录完成后自动重载配置并刷新。登录超过 5 分钟会超时，菜单里可以取消。

#### 鉴权字段

| 字段 | 说明 |
| --- | --- |
| `access_key_id` / `access_key_secret` | 阿里云 AccessKey，配置后自动续期 |
| `security_token` | STS 临时凭证的 token，可选 |
| `access_token` | 直接指定 Console 令牌，优先于 `~/.bailian/config.json` |
| `console_region` | `cn-beijing`（默认）或 `ap-southeast-1` |
| `console_site` | `domestic`（默认）或 `international` |
| `bailian_config` | 自定义 `bl` 配置路径 |

## 失败处理

抓取失败时卡片保留上一次的百分比和窗口数据，同时显示错误和 Retry / Login 按钮。
托盘图标变成灰色斜线。

日用量抓取失败只写日志，保留上次的历史与热力图，不影响配额显示。
`usage-history.json` 读写失败也不影响配额与托盘。

连续失败会进入节流：默认跳过 5 轮再重试一次。点 "Reload config" 会清空节流状态，
相当于一次干净的全部重试。

## 日志

`tokenmonitor.log` 记录抓取失败、登录失败、卡片和托盘的异常。1 MB 轮转，保留一份。
位置与 `config.json` 相同：源码运行时在项目目录，打包后 exe 在
`%APPDATA%\TokenMonitor`。

## 测试

```powershell
pip install pytest
python -m pytest -q
```

## 打包为单个 exe（可选）

```powershell
pip install -r requirements.txt pyinstaller
python -m PyInstaller TokenMonitor.spec --noconfirm
```

输出在 `dist\TokenMonitor.exe`。exe 图标用 `credits-monitor-icon.ico`。
第二次启动同一个程序会直接退出，不会叠出第二个托盘图标；升级时先退出旧实例，
再启动新 exe。

## 常见问题

- **托盘没反应**：Windows 11 下默认会隐藏未识别图标，右键任务栏上的"隐藏的图标"
  小箭头里可以调出。也可能是刚启动，等一秒再点。
- **卡片报错**：左键打开卡片看错误文字。多数是 Console 会话过期，点 Login 即可。
- **卡片打不开**：查看 `tokenmonitor.log`。卡片是原生窗口，渲染失败会记录异常；
  卡片起不来时托盘图标、刷新和通知仍然工作。
- **升级后启动没反应**：旧实例还在运行（单实例互斥）。先在托盘菜单里 Quit，
  再启动新 exe。
