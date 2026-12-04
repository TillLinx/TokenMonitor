# Token Monitor

轻量 Windows 桌面小插件，只监控阿里云百炼 Token Plan 的配额用量。

依赖：`pystray` + `Pillow` + `requests` + `pywebview`。用量卡片用 Windows 自带的
WebView2 渲染。启动后驻留系统托盘，左键打开卡片。

## 快速开始

```powershell
cd "C:\Users\Admin\Documents\token-monitor"
pip install -r requirements.txt
python monitor.py
```

首次启动会自动从 `config.example.json` 复制一份 `config.json`。百炼的鉴权见下文。

## 交互

- **左键单击托盘图标**：打开用量卡片。卡片显示当月已用百分比、剩余百分比、
  分段进度条、重置时间，以及其他配额窗口。
- **关闭卡片**：右上角 ×、Esc、再点托盘图标，或点击屏幕其他位置。
- **卡片底部**：左侧刷新按钮，右侧 View details，打开百炼 Token Plan 订阅页。
- **右键菜单**：Show usage、Refresh now、Reload config、Bailian login (browser)
  （登录进行中时变成 Cancel login）、Open config folder、Quit。
- **托盘图标**：透明背景的 Windows 原生风格线性图标，柱状比例对应当月已用比例。

状态颜色：

- 白/灰图标 — 用量 < 60%
- 黄色小点 — 60% ≤ 用量 < 85%
- 红色小点 — 用量 ≥ 85%
- 灰色斜线 — 还没拿到数据，或最近一次抓取失败

## 启动与内存

卡片窗口在第一次点托盘时才创建，不在启动时创建。WebView2 初始化要几秒、占几十 MB，
启动时创建会让托盘图标晚出现十秒左右。

实测（Python 3.12，本机）：

| 阶段 | 耗时 | 进程内存 |
| --- | --- | --- |
| 托盘图标出现 | 0.4 秒 | 22 MB |
| 卡片首次打开 | 约 3.5 秒 | 约 100 MB |

卡片打开后窗口常驻，内存保持约 100 MB，直到退出程序。

WebView2 的 profile 存在 `%APPDATA%\TokenMonitor\webview`。pywebview 默认的
private 模式每次启动都用一个刚创建就被删掉的临时目录，初始化会从约 2 秒变成约 9 秒，
还可能直接失败。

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
并给出 Login 按钮。右键菜单里的 `Bailian login (browser)` 会在后台执行同一条命令，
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

输出在 `dist\TokenMonitor.exe`。PyInstaller 会把 pywebview 和 WebView2
所需的 .NET 组件打进 exe；目标机仍需要 Microsoft Edge WebView2 Runtime
（Windows 10/11 通常自带）。exe 图标用 `credits-monitor-icon.ico`。
第二次启动同一个程序会直接退出，不会叠出第二个托盘图标。

## 常见问题

- **托盘没反应**：Windows 11 下默认会隐藏未识别图标，右键任务栏上的"隐藏的图标"
  小箭头里可以调出。也可能是刚启动，等一秒再点。
- **卡片报错**：左键打开卡片看错误文字。多数是 Console 会话过期，点 Login 即可。
- **卡片打不开**：确认系统有 Microsoft Edge WebView2 Runtime。缺失时安装
  Evergreen Runtime 后重启程序。卡片起不来时托盘图标、刷新和通知仍然工作。
- **第一次点卡片要等几秒**：WebView2 首次初始化约 3.5 秒，之后再开是即时的。
