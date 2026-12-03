# 飞书 → Obsidian 个人知识库守护服务使用手册（USAGE）

- **首次部署准备**：
  1. 按 **[飞书机器人长连接配置教程](docs/FEISHU_BOT_SETUP.md)** 创建飞书机器人、开通最小权限、启用长连接并发布版本；
  2. 复制 `config/settings.example.toml` 为 `config/settings.toml`，填好 Obsidian 知识库根目录及外部工具（`vext.exe`、封面脚本等）的本机路径；
  3. 复制 `.env.example` 为 `.env`（或直接启动图形配置面板），填入飞书凭证与大模型 API Key。
- **图形配置面板（首选）**：双击或运行无黑框脚本 `scripts/open_settings.vbs`（可自行在桌面创建快捷方式）
- **知识库分类目录**：在 `config/settings.toml` 配置的 `vault.root` 下，自动按形态归档到 `视频解析文件夹/`、`图文收藏文件夹/`、`文字摘录文件夹/`
- **自启方式**：如需 Windows 开机静默自启，Win+R 输入 `shell:startup` 后，将 `scripts/start_silent.vbs` 的快捷方式放入即可，无黑框后台常驻。

---

## 零、图形界面配置与运维（首选推荐）

平时无需敲任何命令，直接打开轻量桌面配置面板即可（关闭窗口后不占内存，不影响后台继续收信）：

1. **顶部状态栏与快捷操作**：一眼查看后台服务运行态（含 PID）、当前生效模型与实时网络出口，支持一键「重启服务」「停止 / 启动服务」「打开知识库目录」。
2. **模型与 API 一键秒切**：内置 `DeepSeek 官方`、`Google Gemini`、`百度千帆`、`ChatGPT / 中转站` 4 套预设卡片；支持点击「拉取可用模型」实时从平台获取最新模型列表，并按平台自适应展示对应的「思考与推理强度」挡位（如 Gemini 4 支持 `low / medium / high / xhigh`，千帆支持 `low / medium / high / max` 及混合思考开关）。各平台填写过的地址和 API Key 会独立记住在本地 `data/llm_profiles.json`，切走再切回来无需重填。支持先「测试连通性」看耗时或平台原始报错，再「保存并自动重启生效」。
3. **飞书凭证、代理与增强设置**：支持修改飞书 `App ID` / `App Secret` 并一键测活、切换「跟随系统代理 / 强制直连 / 固定代理」、选填 X (Twitter) Cookie，并可快捷打开使用手册、程序目录与开机自启文件夹。
4. **运行日志与一键体检**：内置最近 80 行中文无乱码日志视图，支持「一键全面体检」生成直观的中文健康诊断卡，也可一键用记事本打开完整日志。

---

## 一、日常手机 / 电脑飞书发法

直接给飞书自建机器人发私聊消息即可（手机端任何 App 点「分享 → 飞书 → 发给机器人」同样生效）：

1. **直接发链接（自动识别视频 / 图文）**
   - 支持 **B站、抖音（含脏口令整段粘贴）、YouTube、X (Twitter)、小红书、小黑盒、微信公众号** 及常见网页文章。
   - **单条多链接**：一条消息里放多个链接会自动逐一入队、分别建档；发过一次的链接会自动查重不重复生成。
   - **X (Twitter) 智能分流**：纯文字、多图帖、X Article 长文进入 `图文收藏文件夹/`；检测到含视频的推文会自动转入视频解析流程（生成 2×2 封面、结合原推文文案深度还原、文末附带逐字稿），若该视频流暂不可提取则平滑降级为图文收藏。
2. **发链接时顺带写灵感备注（`// 备注`）**
   - 在消息末尾加上 `// 你的想法或批注`，例如：
     `https://www.bilibili.com/video/BV1xx411c7mD // 这个架构拆解适合参考`
   - 抖音/小红书脏口令分享文案后直接空格加 `// 备注` 也能精准识别。
3. **事后随时引用补备注**
   - 在飞书里**长按或右键「引用」你之前发过的原消息**，**或者引用机器人的完成回执**，直接发一段文字即可原地追加到对应笔记的 `> [!tip] 我的灵感与备注` 高亮块中（可多次追加）。
   - **备注落盘位置规范**：
     - **视频解析笔记**：统一落在正文之后、文末折叠逐字稿（`> [!quote]-`）**正上方**；
     - **图文收藏 / 纯文字摘录**：统一落在文档**最末尾**。
4. **纯文字摘录**
   - 不含链接的纯文字消息会整理后归档到 `文字摘录文件夹/`（支持 `// 备注`）。
5. **暂不支持的消息类型**
   - 直接发图片、语音、文件等非文本消息时，机器人会明确回复提示，不会静默吞消息。

---

## 二、大模型 API 切换说明

**推荐方式**：直接打开图形配置面板（`scripts/open_settings.vbs`），在首页点击对应平台预设卡片填入 Key，点「测试连通性」确认通畅后点「保存并自动重启生效」即可。

**手动修改方式（进阶备选）**：配置模板保存在 [`.env.example`](.env.example)，实际生效配置保存在 `.env`。只需修改 `.env` 中的以下键（向下兼容旧 `DEEPSEEK_*`）：

- `LLM_BASE_URL`：接口地址（OpenAI 兼容格式）
- `LLM_API_KEY`：对应平台的 API Key
- `LLM_MODEL`：模型名称
- `LLM_THINKING_MODE`：思考协议类型：`deepseek`（DeepSeek 官方）、`openai_effort`（Google Gemini / ChatGPT / 千帆 V2 标准推理强度）、`qianfan_enable`/`qianfan_disable`（千帆混合思考）、`off`（完全关闭）。
- `LLM_REASONING_EFFORT`：推理强度挡位（留空由平台决定，可选 `none` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`；注意 Gemini 3/4 不支持 `none`）。
- `LLM_USE_PROXY`：默认填 `system`（自动跟随系统代理）；若国内模型想强制直连可填 `off`。

**切换步骤**：
1. 在项目根目录打开 `.env`，参照 `.env.example` 里的 4 套模板替换上面几个变量并保存；
2. 跑一次自检确认配置与飞书凭证正常，再重启静默后台服务（命令见第四节）。

---

## 三、网络与代理自适应说明

- 默认 `PROXY_OVERRIDE=` 留空：每次请求与调用 `vext.exe` 前，服务都会实时读取 Windows 系统代理开关与端口并做短超时探活（完全忽略陈旧的静态环境变量）。
- **开梯子（系统代理）**：自动走当前活动系统代理，换端口或换代理软件**无需改任何配置、无需重启服务**。
- **关代理或开 TUN 虚拟网卡**：自动切为无代理直连，国内飞书、B 站、公众号、DeepSeek 照常秒通。
- **海外超时提醒**：若未开代理且无 TUN 时发送 X / YouTube 等海外链接导致超时，机器人会明确回执提示「连接海外超时，请确认代理或 TUN 已开启后重发」，且不写入查重记录，开代理后直接重发即可。

---

## 四、常用 PowerShell 运维命令（在项目根目录执行）

### 1. 查看后台进程是否在跑
```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'kb_daemon\.main' } | Select-Object ProcessId, Name, CommandLine
```

### 2. 查看日志（带 UTF-8 防乱码）
```powershell
# 查看最新 30 行
Get-Content '.\logs\daemon.log' -Encoding UTF8 -Tail 30

# 实时滚动盯日志（Ctrl+C 退出查看，不影响后台服务）
Get-Content '.\logs\daemon.log' -Encoding UTF8 -Tail 30 -Wait
```

### 3. 运行环境 / 代理 / LLM / 飞书自检
```powershell
$env:PYTHONPATH = "$PWD\src"
& ".\.venv\Scripts\python.exe" -m kb_daemon.main --check
```

### 4. 停止并重新静默启动（修改 `.env` 或升级后用）
```powershell
# 停止后台守护进程
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'kb_daemon\.main' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

# 无黑框静默启动（自带单实例锁，防双开）
Start-Process wscript.exe -ArgumentList "`"$PWD\scripts\start_silent.vbs`""
```

### 5. 临时切前台带控制台调试（需先停掉后台进程）
```powershell
& ".\scripts\run_cli.ps1"
```

---

## 五、Cookie 过期与登录态维护

1. **X / Twitter**：`.env` 中 `TWITTER_AUTH_TOKEN` 与 `TWITTER_CT0` 为可选项；留空或过期时会自动降级走本地 Ego 浏览器抓取。如需保持无头极速抓取，从浏览器更新这两个 Cookie 值写入 `.env` 并重启服务即可。
2. **Ego 浏览器站点登录态（小红书 / 抖音 / X 等）**：若某站点出现登录墙提示，直接在 Ego 浏览器内**仅退出重登该单个站点**即可，严禁执行整库清理命令（会清空所有已登录站点）。
3. **B 站 / YouTube 高级字幕或限流**：若遇到需要登录态字幕或严格风控，将 Netscape 格式 Cookie 导出至 `~/.config/video-extractor/cookies.txt`，并将同目录 `config.local.toml` 中的 `[cookies].mode` 设为 `"cookies_file"`、填入该文件绝对路径（勿修改 `video-extractor` 源码仓库）。
