# Feishu KB Daemon

[简体中文](#简体中文) | [English](#english)

> 一句话定位：Windows 无公网飞书长连接守护服务，把手机/电脑发给飞书机器人的多平台视频、图文链接与灵感碎碎念，自动蒸馏排版并原子落盘到本地 Obsidian 知识库。

---

## 简体中文

### 解决什么痛点

- **手机收藏散落、剪藏链路割裂**：刷到 B 站、抖音、YouTube、X、小红书、小黑盒或公众号干货时，收藏夹常年吃灰；传统方案要么依赖公网 Webhook 穿透，要么无法统一把视频、图文与随手批注沉淀为本地 Markdown。
- **视频解析成本高且长视频易超时**：直接把整段视频喂给大模型 Token 成本极高；长视频容易触发拉流超时或上下文 `length` 截断；不同平台图文防盗链与分享口令噪声多、手动整理耗时。
- **配置切换与代理环境繁琐**：日常需要在 DeepSeek、Gemini、千帆等模型间切换，且本机开/关系统代理或 TUN 网卡时，静态代理环境变量极易导致连接失效。

### 核心特性

- **零公网无窗后台守护与防丢机制**：
  - 基于 `lark-oapi` WebSocket 长连接收信（无需公网 IP 或内网穿透），配合 `msvcrt` 单实例文件锁防止双开抢消息；
  - **快慢双队列隔离**：图文 / 纯文字 / 引用补备注走 2 并发快队列，视频走单线程串行慢队列护显存；
  - **SQLite WAL 幂等账本**：支持链接规范化查重、异常断电未完成任务自动重放，以及开机/重连后 **72 小时**私聊历史回补。
- **上游零侵入复用边界**：
  - 通过外部 CLI 与独立配置合并的方式零侵入调用开源项目 [`video-extractor`](https://github.com/2576172800yy-png/video-extractor)（`vext.exe` + 2×2 封面脚本），可选搭配 `twitter-cli` 与 `ego-browser` 完成强 JS 页面及无头 X 推文抓取。
- **超长视频与低成本多模态解析**：
  - 超过 **45 分钟或 400 MB** 的超长视频自动触发 `<=480p` 预下载（含 B 站 UPOS 6 镜像轮询与无损合流兜底），转本地直通 + 动态抽帧参数；
  - 长文稿触发 **Map-Reduce** 分段解析防 `length` 截断，并将关键画面细节与口播时间轴合并为文末折叠逐字稿（`> [!quote]-`）；
  - 通用 OpenAI 兼容层支持 DeepSeek 官方 / Google Gemini / 百度千帆 / ChatGPT 及中转站一键切换；实测 **DeepSeek V4.1 Flash** 解析 13 分钟视频（含 3×3 拼贴图墙）单次约 **¥0.034**，消除拼贴错位幻觉。
- **脏口令清洗、全量原图与双溯源备注**：
  - 自动剥离抖音/小红书分享口令噪声、追踪参数与短链 302 重定向（小红书短链保留给浏览器防风控 404）；
  - 按图床域名注入精确 Referer（B 站、微信、小红书、小黑盒、X），尝试去压缩原图并本地化至 `./assets/`，采用原子落盘与失败回滚；
  - 支持发送时末尾 `// 备注` 以及事后在飞书内引用原消息或机器人回执，原地追加到 `> [!tip] 我的灵感与备注` 高亮块。
- **自带轻量桌面配置面板与动态代理**：
  - 内置 `tkinter/ttk` 图形配置面板（`scripts/open_settings.vbs`），支持 4 平台预设卡、动态拉取可用模型、自适应思考强度、分平台独立密钥记忆、一键全面体检与日志脱敏视图；
  - 通过 `winreg` 实时读取 Windows 系统代理并做 0.3s TCP 探活，彻底屏蔽陈旧静态代理环境变量，支持海外超时可执行中文提示。

### 架构与运行流程

```mermaid
flowchart TD
    A["飞书私聊消息 (实时 WebSocket / 72h 开机回补)"] --> B["SQLite WAL 幂等入队 & 解析器"]
    B -- "引用原消息或回执" --> C["快队列: 原地追加 > [!tip] 备注"]
    B -- "纯文字" --> D["快队列: LLM 轻排版 -> 文字摘录文件夹"]
    B -- "图文 / 短链展开" --> E["快队列: 无头抓取 / twitter-cli / Ego 兜底"]
    E -- "检测到 X 视频推文" --> F["慢队列 (单线程串行): 视频流水线"]
    B -- "视频链接" --> F
    E -- "全量原图本地化 + LLM 整理" --> G["原子落盘 Obsidian (图文收藏文件夹)"]
    F -- ">45min 或 >400MB 自动预下载" --> H["外部 CLI: video-extractor (vext) + 2x2 封面"]
    H -- "Map-Reduce / 单次多模态解析" --> I["原子落盘 Obsidian (视频解析文件夹)"]
```

### 目录结构说明

```text
feishu-kb-daemon/
├─ config/
│  ├─ settings.example.toml   # 知识库目录、外部工具与模型默认配置模板
│  └─ vext_long_video.toml    # 超长视频抽帧与拉流覆盖配置
├─ docs/
│  └─ FEISHU_BOT_SETUP.md     # 飞书自建机器人与 WebSocket 长连接配置保姆级教程
├─ scripts/
│  ├─ open_settings.vbs       # 无黑框启动轻量桌面配置面板
│  ├─ start_silent.vbs        # 无黑框后台守护启动脚本（可放入 shell:startup）
│  └─ run_cli.ps1             # 前台控制台启动与自检脚本
├─ src/kb_daemon/
│  ├─ main.py                 # 守护进程入口（--check / --ws-probe / 单实例锁）
│  ├─ feishu_bot.py           # 飞书 WebSocket 长连接、卡片/富文本解析与 72h 回补
│  ├─ queues.py               # 快慢双队列调度与 X 视频平滑降级
│  ├─ router.py               # 脏口令清洗、// 备注提取、短链展开与路由
│  ├─ llm_deepseek.py         # 通用 OpenAI 兼容客户端（多平台思考参数 & Map-Reduce）
│  ├─ vault_writer.py         # NNN_ 编号原子落盘、哨兵替换与 [!tip] 原地追加
│  ├─ net_proxy.py            # winreg 系统代理动态探测与海外超时诊断
│  ├─ db.py                   # SQLite WAL 幂等账本
│  ├─ config.py               # 配置加载与日志密钥动态脱敏
│  ├─ config_store.py         # 多平台预设记忆、进程启停与体检逻辑
│  ├─ config_gui.py           # Tkinter 轻量桌面配置面板
│  ├─ processors/             # 视频 / 图文 / 纯文字处理流水线
│  └─ scrapers/               # 通用无头、B站专栏/动态、twitter-cli、Ego 抓取通道
├─ tests/
│  └─ test_core.py            # 25 项核心单元测试（无需外网与真实密钥）
├─ .env.example               # 飞书凭证与 4 平台 LLM 环境变量模板
├─ requirements.txt           # Python 运行依赖清单
├─ USAGE.md                   # 图形面板操作、飞书发法与 PowerShell 运维手册
└─ ROADMAP.md                 # 后续二期演进方向备忘
```

### 3 步快速复现运行

1. **克隆仓库并准备 Python 环境**
   ```powershell
   git clone https://github.com/2576172800yy-png/feishu-kb-daemon.git
   cd feishu-kb-daemon
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
   > 视频解析需提前准备好外部工具 [`video-extractor`](https://github.com/2576172800yy-png/video-extractor)（`vext.exe` 与 `generate_cover_grid.py`）；可选按需配置 `twitter-cli` 与 `ego-browser`。

2. **配置飞书机器人与本地配置文件**
   - 飞书开放平台从零建机器人、开权限、启用长连接与避开企业审批坑的完整图文步骤，请直接查看：**[飞书机器人长连接配置保姆级教程](docs/FEISHU_BOT_SETUP.md)**；
   - 复制并填写本地配置：
   ```powershell
   Copy-Item .env.example .env
   Copy-Item config\settings.example.toml config\settings.toml
   ```
   - 在 `config\settings.toml` 中填写你的 Obsidian 知识库路径与 `vext.exe` / 封面脚本路径；
   - 在 `.env` 中填入飞书自建应用凭证（`FEISHU_APP_ID` / `FEISHU_APP_SECRET`）及所选大模型 `LLM_API_KEY`。

3. **自检、打开面板或后台启动**
   ```powershell
   # 1) 运行环境、代理与飞书凭证自检
   .\scripts\run_cli.ps1 --check

   # 2) 运行核心单元测试（25 passed）
   $env:PYTHONPATH = "$PWD\src"
   .\.venv\Scripts\python.exe -m pytest -q tests\test_core.py

   # 3) 打开图形配置面板 / 无黑框后台常驻
   Start-Process wscript.exe "`"$PWD\scripts\open_settings.vbs`""
   Start-Process wscript.exe "`"$PWD\scripts\start_silent.vbs`""
   ```

### 延伸文档与已知局限性

- 飞书机器人与长连接配置教程见 [docs/FEISHU_BOT_SETUP.md](docs/FEISHU_BOT_SETUP.md)，日常操作与 PowerShell 运维命令见 [USAGE.md](USAGE.md)，未来扩展方向见 [ROADMAP.md](ROADMAP.md)。
- **已知局限性**：
  - 守护进程锁（`msvcrt`）、系统代理探测（`winreg`）及 `.vbs` 无窗启动脚本面向 **Windows** 环境设计；
  - 强 JS 页面（小红书、小黑盒及未配置 Cookie 时的 X）依赖本机已安装的 `ego-browser` 与对应站点登录态。

---

## English

### Overview & Motivation

**Feishu KB Daemon** is a Windows background daemon (no public IP or webhook tunnel required) that connects to a Feishu/Lark bot over WebSocket and turns shared video links, web articles, social posts, and quick thoughts into structured Markdown notes stored atomically in your local Obsidian vault.

### Key Features

- **Zero-Public-IP Daemon & Reliability**: Uses `lark-oapi` WebSocket long-polling, a single-instance `msvcrt` file lock, isolated fast/slow thread pools (2 workers for articles/text/remarks, 1 serial worker for videos), and an idempotent SQLite WAL ledger with **72-hour** startup message backfill.
- **Non-Intrusive Upstream Integration**: Invokes the external CLI from [`video-extractor`](https://github.com/2576172800yy-png/video-extractor) (`vext.exe` + 2×2 cover grid generator) without modifying upstream code, with optional `twitter-cli` and `ego-browser` fallbacks.
- **Long-Video Pipeline & Cost-Efficient Multimodal LLM**: Videos exceeding **45 min or 400 MB** are pre-downloaded at `<=480p` (with Bilibili UPOS mirror fallback) and processed locally; long transcripts switch automatically to **Map-Reduce** summarization. Works with any OpenAI-compatible API (DeepSeek, Google Gemini, Baidu Qianfan, OpenAI/relays). Tested with **DeepSeek V4.1 Flash** at ~¥0.034 per 13-minute video using 3×3 contact sheets.
- **Clean Scraping & Dual-Source Remarks**: Strips noisy share text from Douyin/Xiaohongshu, resolves redirects safely, downloads full-resolution images with per-host `Referer` headers into `./assets/`, and supports inline `// remark` or quoting either the original message or bot receipt in Feishu to append `> [!tip]` blocks in place.
- **Built-in Desktop Config GUI & Live System Proxy**: Includes a lightweight `tkinter/ttk` configuration panel (`scripts/open_settings.vbs`) with 4 provider presets, dynamic model fetching, health checks, redacted log viewer, and real-time Windows proxy detection via `winreg`.

### Quick Start

1. **Clone & Install Dependencies**
   ```powershell
   git clone https://github.com/2576172800yy-png/feishu-kb-daemon.git
   cd feishu-kb-daemon
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
   > Install [`video-extractor`](https://github.com/2576172800yy-png/video-extractor) separately for video extraction; `twitter-cli` and `ego-browser` are optional for X/JS-heavy pages.

2. **Configure Feishu Bot & Local Settings**
   - Follow the step-by-step setup guide in [docs/FEISHU_BOT_SETUP.md](docs/FEISHU_BOT_SETUP.md) (covers creating a free personal Feishu team to avoid enterprise approval bottlenecks, required scopes, WebSocket long-connection order, and publishing).
   ```powershell
   Copy-Item .env.example .env
   Copy-Item config\settings.example.toml config\settings.toml
   ```
   Update `config\settings.toml` with your Obsidian vault path and tool binaries, and fill your Feishu and LLM credentials in `.env`.

3. **Verify & Launch**
   ```powershell
   .\scripts\run_cli.ps1 --check
   Start-Process wscript.exe "`"$PWD\scripts\open_settings.vbs`""
   Start-Process wscript.exe "`"$PWD\scripts\start_silent.vbs`""
   ```

### License

This project is licensed under the [MIT License](LICENSE).
