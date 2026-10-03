# SoVoice

本地优先的个人媒体与语音能力平台。SoVoice 以媒体收件箱为首页，订阅 YouTube/Bilibili 创作者和稍后再看内容，优先取得原语言平台字幕、必要时运行本地 ASR，并通过 Hub + Worker 把转写、总结和语音生成能力提供给 Web、扩展、HTTP、CLI、MCP 与 RSS 阅读器。

分类、总结和语音设计校验只使用用户显式配置的 OpenAI-compatible API。总结只发送冻结模板和从 SRT 临时转换的带时间戳正文；显式视频类型分类另发送标题和主文稿。原始音视频不会发送给分析引擎，失败时也不会静默切换提供方。

## 平台下载能力

截至 2026-09-24，使用项目安装的 `yt-dlp 2026.08.19`，绕过产品入口直接测试公开链接、未加载登录 Cookie：

| 平台 | 底层下载验证 | 产品接入状态 |
| --- | --- | --- |
| B站、YouTube | 已成功下载媒体片段 | 已接入媒体收件箱 |
| TikTok、X、小宇宙、喜马拉雅、Apple Podcasts | 已成功下载媒体片段 | 下载能力已验证，媒体收件箱尚未接入 |
| 小红书 | 分享笔记样例已完整下载，确认包含音视频流 | 后续支持目标，媒体收件箱尚未接入 |
| 抖音 | 单视频短链接可识别，但当前样例要求新鲜 Cookie；搜索页不支持 | 后续支持目标，下载待验证 |
| 快手 | 当前单视频链接和热榜详情页均返回不支持 | 待评估适配 |

以上是样例验证，不代表全站所有内容均可下载；前两行仅验证小片段下载，不代表完整文件验收。
小红书分享链接可能需要保留分享参数；文档不保存真实分享令牌、Cookie 或测试媒体。
搜索页、热榜页与单条媒体链接分别处理，不将搜索或榜单页面视为可直接下载的视频。
当前 Web、扩展、CLI、MCP 共用的媒体提交入口仍只接受 B站和 YouTube；扩展平台的底层验证不等于已完成产品接入。
本地音视频另可上传转写。

## 安装

```bash
git clone https://github.com/soso-li/SoVoice.git
cd SoVoice
uv venv --python 3.12 .venv
uv pip sync --python .venv/bin/python3 requirements/qwen3-asr-macos.lock
```

需要本地命令：

- `ffmpeg` / `ffprobe`：音频标准化和时长探测
- `yt-dlp`：随项目依赖安装，并始终通过 `.venv/bin/python3 -m yt_dlp` 调用
- `mlx-audio`：默认本地 ASR 后端，用 `mlx-community` Qwen3 ASR + ForcedAligner 生成精细时间戳

锁文件已包含 `yt-dlp` 的默认组件、`curl-cffi` 与 EJS 支持；不要在项目 `.venv`
中单独升级依赖，更新后重新同步锁文件。

若仍然遇到带 `pot` 的媒体 URL 403，需要按 yt-dlp 的 PO Token Guide 配置
PO-token provider（例如 `bgutil-ytdlp-pot-provider` 或 `yt-dlp-getpot-wpc`）。
这些 provider 依赖本机网络、浏览器或额外服务，项目默认不会自动启用。

相关配置默认关闭，只在明确配置后生效：

```toml
[download.providers.ytdlp]
proxy = ""                         # 可选：传给 yt-dlp 的 --proxy；空字符串表示禁用继承代理
remote_components = "ejs:github"  # 或 ejs:npm
cookies_from_browser = ""          # 例如 chrome；会读取本机浏览器 cookies
impersonate = ""                   # 例如 Chrome-133:Macos-15
po_token_env = "YTDLP_PO_TOKEN"     # 值需符合 yt-dlp po_token 格式，如 mweb.gvs+...
```

## 启动后端

先复制公开示例，并按本机环境填写未跟踪的配置：

```bash
cp config.example.toml config.toml
cp config.local.sh.example config.local.sh
```

`config.toml`、`config.local.sh`、凭据文件、数据库和 `jobs/` 均被 Git 忽略。公共仓库不会保存 API Key、个人路径、媒体数据或局域网设置。

日常使用可在 Finder 里双击项目根目录的 `SoVoice.command`。它会在后台启动服务并打开网页。公开默认只监听 `127.0.0.1:8765`。

终端里只需要：

```bash
cd /path/to/SoVoice
./scripts/start-web.sh
```

启动脚本等价于：

```bash
.venv/bin/python3 -m sovoice web --base-dir "$PWD" --host 127.0.0.1 --port 8765 --profile mlx_audio_4bit_bf16
```

启动脚本只使用项目的 `.venv/bin/python3`；依赖由 `requirements/qwen3-asr-macos.lock` 固定。

如需改 host、port 或 profile，也可直接运行原始命令：

```bash
cd /path/to/SoVoice
.venv/bin/python3 -m sovoice web --base-dir "$PWD" --host 127.0.0.1 --port 8765 --profile mlx_audio_4bit_bf16
```

安装后也可用：

```bash
sovoice web --host 127.0.0.1 --port 8765 --profile mlx_audio_4bit_bf16
```

服务默认 API：

- `POST /api/media` 创建或复用媒体条目
- `GET /api/media` / `GET /api/media/{media_id}` 列出媒体和读取详情
- `POST /api/media/{media_id}/retry` 安全重试失败的处理阶段
- `POST /api/media/{media_id}/complete` 在摘要完成后标记条目已完成
- `POST /api/media/{media_id}/classify` / `POST /api/media/{media_id}/summarize` 请求视频类型分类和总结
- `GET /api/media/{media_id}/artifacts/{kind}` 读取规范产物
- `DELETE /api/media/{media_id}` 删除媒体及其结果
- `GET /api/rss/subscriptions` / `POST /api/rss/subscriptions` 管理创作者订阅；创建时提交 YouTube 创作者主页/视频或 Bilibili UP 主主页/视频 `source_url`，Bilibili 自动 Feed 解析失败后可用 `feed_url` 高级覆盖 RSSHub Feed
- `POST /api/rss/subscriptions/{id}/refresh` 手动刷新订阅
- `DELETE /api/rss/subscriptions/{id}` 删除订阅
- `GET /api/watchlater/status` / `POST /api/watchlater/refresh` 查看和刷新 Watch Later 自动入队
- `POST /api/asr/transcribe` 直接转写上传的本地音视频
- `POST /api/asr/align` 直接对齐“音频 + 文本”
- `POST /api/asr/segment` 直接做语义分段
- `GET /api/asr/models` 列出内置本地 ASR profile
- `GET /api/prompt-presets` 从 `templates/*.md` 动态读取 Web/插件共用 Prompt
- `GET /api/capabilities` 查看后端 profile、ASR 模型和策略能力
- `GET /api/preflight` 检查 ffmpeg、yt-dlp 和本地 ASR 依赖安装状态
- `GET /api/workers` 查看 Worker 版本、模型 revision、能力、槽位和在线状态
- `POST /api/workers/register` 注册 Worker 描述；`POST /api/workers/{id}/heartbeat` 续租
- `POST /api/workers/{id}/leases/claim` 领取处理阶段，再通过租约路径提交完成或失败结果

Media API 的规范产物 key 为 `main_transcript` 和 `srt`；详情响应中的 `transcript_segments` 提供时间轴。直接 ASR 接口还会返回对齐、分段和质量检查所需的诊断产物。

## 局域网身份与 HTTPS

本机回环地址可直接使用 HTTP。任何跨设备请求都必须通过 HTTPS 进入 Nginx Proxy Manager，再由受信上游 HTTP 转发到 SoVoice；直接访问局域网 HTTP 端口会返回 `426 https_required`。SoVoice 只采信 `gateway.trusted_proxies` 中实际 TCP 对端提供的 `X-Forwarded-For` 和 `X-Forwarded-Proto`，不要把整个局域网网段加入受信代理。

临时开发时可在本机 `config.local.sh` 中设置 `SOVOICE_HOST=0.0.0.0` 和 `SOVOICE_ALLOW_INSECURE_LAN=1`，让 RFC1918/本机 IPv6 局域网浏览器直接访问。该模式不会放行公网来源，但不应作为正式部署；正式跨设备使用应通过 NPM HTTPS。浏览器在普通局域网 HTTP 下仍会限制麦克风和 Web Crypto，因此录音及本地上传需要 HTTPS。

```toml
[gateway]
trusted_proxies = ["127.0.0.1/32", "::1/128", "172.18.0.0/16"] # 按 NPM 实际地址/容器网段修改
realtime_proxy_buffering_disabled = true # 在 NPM 确认关闭缓冲后设置
```

在 NPM 为实时流路由关闭 `proxy_buffering` 和 `proxy_cache`。Web 设置页的“网关”栏目会检查当前连接协议、可信代理以及该确认项。

CosyVoice 离线能力默认关闭。在 Apple Silicon Worker 的独立环境中用 `python -m pip install -e '.[cosyvoice3]'` 安装固定 commit 的生产运行时；重新做硬件资格验证时以 `requirements/cosyvoice3-macos.lock` 复现完整环境。只有运行 Worker 的 M2 Max 与离线硬件、运行时和质量报告逐项匹配时，才在该 Worker 的配置中设置 `[offline_tts] gate_report = "docs/evidence/cosyvoice3-m2-max-2026-07-13.json"`；缺少报告、模型 pin、依赖锁或真实机器身份不匹配时，Worker 不注册音色建档或离线 TTS。生产建档保存模型生成的 192 维说话人特征；生成链路通过活动租约同时取得该特征和参考 WAV，并调用固定 CosyVoice revision。Fake 后端只用于测试配置。

公共仓库中的资格报告仅保留可复核的模型、运行时和性能结果；白名单导出会自动替换声音授权、参考/输出资产哈希、Profile/Usage ID、设备标识和真实平台 fixture 等可关联元数据。报告间的完整性哈希仅根据脱敏后的公开文件重新计算。未经脱敏的真实报告与内部验收文档只保留在私有仓库。

CosyVoice 实时能力默认关闭。只有真实 M2 Max、30 分钟稳定性、NPM HTTPS、离线让路和 ASR/TTS 并发报告全部通过后，才把报告路径写入 `[realtime_tts] gate_report`。可用 `PYTHONPATH=src python -m sovoice.cosyvoice3_realtime <report.json>` 验证；任何缺项或失败都会保持 Worker 不注册 `realtime_tts`。

管理员可在同一页面创建 `User`、`Worker` 和 `Reader` 身份。凭证只在创建或轮换后显示一次，数据库只保存 SHA-256 摘要；吊销会同时使已有 User 浏览器会话失效。私有局域网浏览器在显式启用 `--allow-insecure-lan` 后自动取得本地 User 会话。Worker 和 Reader 使用各自独立凭证。

- User：管理 Web/API 与客户端身份。
- Worker：只能注册自身能力、领取自身租约并提交对应结果。
- Reader：只能通过 `/api/reader/associations` 管理归属自身的外部条目关联，并读取这些关联按动作允许的主文稿、SRT 与 Markdown 总结；不能访问管理、订阅、设置或 Worker API。

身份管理 API 为 `GET/POST /api/identities`、`POST /api/identities/{id}/rotate`、`DELETE /api/identities/{id}`；安全诊断为 `GET /api/security/diagnostics`。Reader 使用 `GET/POST /api/reader/associations`、`GET /api/reader/associations/{external_item_id}/result` 和 `DELETE /api/reader/associations/{external_item_id}`。`/v1` 与 `/mcp` 使用具备明确角色的身份凭证；`[gateway] api_token_env` 仅供高级部署配置。

Reader 提交体为 `{"external_item_id":"...","url":"https://...","action":"transcribe|summarize","metadata":{"title":"...","creator":"...","published_at":"..."}}`。身份来自 Reader Bearer 凭据，不能由请求体覆盖。返回值包含稳定关联、媒体与目标状态、`poll_url`、Web `detail_url/open_url`、`should_open` 和当前可用结果；Reader 主动轮询并写入自己的数据库。接口不接受 `callback_url`、Webhook、数据库地址或其他未声明字段。

默认使用 all-in-one：Web 服务会启动本机 Worker，但仍通过同一套持久化租约协议工作。只运行 Hub、等待其他设备上的 Worker 时改为：

```toml
[worker]
mode = "hub"
worker_id = "local-worker"
```

租约由心跳续期。Hub 重启后保留当前租约；租约过期后任务重新排队，旧 Worker 的迟到提交会被拒绝。Worker 执行仍使用 Pipeline 的持久化步骤状态，因此重启后会跳过已经验证完成的步骤。

远程设备使用管理员创建的 Worker 身份启动同一执行核心；凭证从环境变量读取，不出现在进程参数中：

```bash
export SOVOICE_WORKER_CREDENTIAL='sovoice_worker_...'
sovoice worker --hub https://sovoice.example.com --worker-id mac-worker --profile mlx_audio_4bit_bf16
```

远程 Worker 重启时会重新取得仍属于自己的有效租约；若租约已过期，则重新领取阶段并复用本机 workspace 中 Pipeline 已验证的步骤和产物。

## ASR 策略

默认 `mlx_audio_4bit_bf16` profile 使用 `mlx-community/Qwen3-ASR-1.7B-4bit`、`mlx-community/Qwen3-ForcedAligner-0.6B-bf16`、`auto` 语言提示和 `silero_vad` 策略。所有音频先由 Silero VAD 检测，只把语音窗口送入 Qwen；相邻语音间隔不超过 3 秒且合并后不超过 60 秒时会合并，长静音不会占用 ASR 输入。60 秒为 Qwen 最大输入长度；质量失败的窗口继续用同一 Silero VAD 入口递归拆分。可选 profile：

- `mlx_audio_4bit_bf16`：默认快速，4-bit ASR + BF16 ForcedAligner
- `mlx_audio_8bit_bf16`：质量优先，8-bit ASR + BF16 ForcedAligner
- `fixed_chunks`：仅用于故障诊断的固定 60 秒切片策略
- `fake`：测试路径，不下载真实视频也不运行真实 ASR

插件不会硬编码模型或 yt-dlp 参数；这些都由后端 profile 和 `config.toml` 决定。
`mlx_audio_*` profile 会先用 `mlx-audio` ASR 生成文本，再用 Qwen3 ForcedAligner 对每个 VAD chunk 做字/词级对齐，避免只得到整段时间戳。

当前默认用 `mlx_audio_4bit_bf16`。若转写触发 token 上限、异常重复或现有对齐质量门，Pipeline 会先用 Silero VAD 最多递归拆分两层；仍失败时仅把当前任务升级一次到内置 8-bit 模型，后续 chunk 保持 8-bit。空 chunk 直接跳过，不触发升级；也仍可手动选择 `mlx_audio_8bit_bf16`。`words.json` 只在 MLX ForcedAligner 返回真实字/词时间戳时生成。
`silero-vad` 与 `onnxruntime` 已包含在 `requirements/qwen3-asr-macos.lock`；依赖不可用时任务会明确失败，并可通过 `/api/preflight` 查看状态。浏览器实时录音使用本地托管的 Silero VAD v5 与 ONNX Runtime Web，只用语音结束事件触发 partial，完整 PCM 音频仍会上传用于最终转写和对齐。

直接调用 CLI：

```bash
sovoice transcribe <file> --profile mlx_audio_4bit_bf16
sovoice align <file> --text "已有文本"
sovoice segment --text "第一段。第二段。"
sovoice models
```

访问需要 User 身份的远程 Hub 时，通过 `SOVOICE_USER_CREDENTIAL` 环境变量提供凭据；不要把凭据写入命令参数或提交到配置文件。

## 加载插件

1. 打开 `chrome://extensions` 或 `edge://extensions`。
2. 开启 Developer Mode。
3. 选择 Load unpacked。
4. 选择克隆后的 `SoVoice` 目录。

插件默认连接 `http://127.0.0.1:8765`，默认 profile 是 `mlx_audio_4bit_bf16`。可在插件 Options 页面修改后端地址、profile、复制格式和当前 Prompt 选择。
Web 控制台和插件共用 `GET /api/prompt-presets` 读取 `templates/*.md`。Prompt 由本地 Markdown 文件管理，网页和插件只读，不提供新增、编辑或保存入口。

Prompt Markdown 文件可选 front matter：

```md
---
name: Bibigpt 总结
order: 10
---

# Prompt 内容
```

## Watch Later 自动入队

Watch Later 默认关闭。YouTube 走 `yt-dlp --flat-playlist` 读取 `https://www.youtube.com/playlist?list=WL`，需要在
`[download.providers.ytdlp]` 配置 `cookies_from_browser` 或 `YTDLP_COOKIES`。Bilibili 走自建 RSSHub 的
watchlater feed。

```toml
[watchlater]
enabled = true
ttl_minutes = 15
max_new_items_per_refresh = 20

[watchlater.youtube]
enabled = true
playlist_url = "https://www.youtube.com/playlist?list=WL"

[watchlater.bilibili]
enabled = true
feed_url = "http://127.0.0.1:1200/bilibili/watchlater/你的UID"
```

手动刷新：

```bash
sovoice watchlater-refresh --platform all --limit 20
```

Web 后端启动时会按 TTL 后台刷新；不会修改或清空平台上的稍后再看列表，只用本地
`media.sqlite3` 中的持久接管游标与条目状态去重。新条目直接进入
Media/Target/Stage Worker 流程，刷新响应通过 `media_ids` 和 `media` 返回结果。

## LLM 分类与总结

设置页的“LLM 处理”栏目分别配置视频类型分类和总结所用的平台、提供方与具体模型。平台支持 `local_api` 和 `cloud_api`，统一使用 OpenAI-compatible Chat Completions 合约。API Key 只由 Hub 读取，顺序为提供方的 `SOVOICE_*_KEY` 环境变量，再到 `[secrets] file` 指定的 `0600` 凭据文件（默认 `~/.config/sovoice/secrets.toml`）。配置文件只保留引用，编辑时不会回显原值。

普通 MLX Worker 不声明 LLM 能力，只使用 Hub 签发的 Worker 凭据拉取本地推理任务；云端分类、总结和语音设计校验均由 Hub 内部分析执行器完成。`mac_keychain` 仅可在交互式会话中显式配置，不再按操作系统自动选择。

新安装默认关闭自动分类和自动总结。开启自动总结会同时开启自动分类；关闭自动分类会同时关闭自动总结。自动开关只作用于之后由创作者订阅和 Watch Later 新建的媒体，不取消已有处理，也不补扫历史媒体。媒体列表和详情中的“分类/重新分类”及“总结/重新总结”按钮始终可以单次执行，并使用当时的全局默认选择。

分类和总结分别创建审计运行。总结会等待当前主文稿对应的分类版本；重新分类后已有总结保持不变，并显示“需要重新总结”。所有 API 提供方都由同一持久队列和 Worker 租约调度，任何引擎失败都不会静默切换平台或模型。

## 使用流程

1. 启动本地后端。
2. 打开 YouTube 或 Bilibili 视频页。
3. 点击页面右上角浮动的 `字幕助手`。
4. 点击 `生成/查看字幕`。
5. 插件会规范化当前 URL，创建或复用媒体条目，并展示转字幕、分类与总结的处理状态。
6. 完成后可预览/下载 TXT、MD、SRT 字幕产物。
7. 默认 `复制 Prompt+字幕` 会复制“预设 Prompt + Markdown 字幕”。
8. 插件从媒体详情的 `transcript_segments` 渲染时间戳列表，点击时间戳会跳转当前页面的 `video` 元素播放位置。

如果后端未启动，插件会显示清晰错误并提示启动命令。

失败的媒体处理会显示结构化诊断，包括失败步骤、分类、简短原因、建议动作和可复制的完整错误详情。

## 本地测试路径

项目内置 fake 下载和 fake ASR，用于不依赖真实下载和模型的测试：

```bash
.venv/bin/python3 -m sovoice web --base-dir "$PWD" --host 127.0.0.1 --port 8765 --profile fake
```

测试也会通过 API runtime overrides 使用 fake provider/backend，验证媒体创建、队列执行和字幕产物。

## 测试

```bash
npm run test:extension
.venv/bin/python3 -m pytest -q
npm run test:all
npm run test:beta
```

`npm run test:extension` 覆盖 Manifest V3 静态校验、URL 规范化、Prompt 复制包、离线提示、插件与后端 API contract。`pytest` 覆盖媒体 API、URL 规范化，以及 fake 下载/ASR 的端到端流程。
`npm run test:beta` 是 beta 快速门禁，会跑后端测试、插件静态校验、diff 检查和 direct CLI 烟测。

## 许可

SoVoice 源码目前不授予公开复制、修改或再分发许可，详见 [LICENSE](LICENSE)。仓库内第三方浏览器资源继续适用其原许可证，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
