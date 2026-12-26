# Dafeiyu v2 — 赛博生命架构设计书（给实现者 / GPT 的核心规范）

## 1. 设计目标与硬约束
1. **一脑多端**：`Dafeiyu Core` 是独立常驻生命内核；NeroNet + AstrBot 只是 QQ 通道适配器；B站/小黑盒/贴吧是感知器官；Web 控制台是主人的观察窗与指挥台。
2. **极低资源占用**：单进程 Python asyncio + 单文件 SQLite（WAL + FTS5），常驻目标 < 150MB 内存（加上 AstrBot/NeroNet 整体适配 2核 12G Linux 服务器）。
3. **静默不抢鼠标**：所有媒体访问 100% 后台静默（L1 纯 HTTP 优先，L2 按需无头 Playwright 用完即关，严禁键鼠模拟）。
4. **反风控优先**：读多写极少；写操作默认 `draft_only`（拟稿进控制台审批）或极低频 + 随机抖动；遇到登录过期/验证码/风控提示立即熔断该平台并在控制台通知主人接管，严禁绕过或硬刷验证码。
5. **OpenDesign 50元套餐精准控费**：周额度 150,000 credits，目标消耗控制在 1/3 ~ 2/3（默认软上限 75,000 credits/周，硬上限 100,000 credits/周，日软上限约 11,000 credits）。
   - T1 苦力层 `deepseek-v4.1-flash-eco` (0.27x)：网页摘要、信息筛选、群聊插话判断、普通记忆提炼。
   - T2 陪伴层 `deepseek-v4.1-flash` (0.5x) / `glm-5.3-flash` (1.0x)：主人私聊、熟人聊天、主动分享润色、每日日记反思。
   - T3 精品/视觉层 `deepseek-v4.1-flash` (0.5x vision) / `claude-haiku-5.5` (2.0x)：看图、周度深度反思。
   - 超日预算自动进入「省电陪伴模式」：停掉后台冲浪与群聊插话，但永远保留对主人的私聊回复（降级到 0.27x）。
6. **无痛迁移（2C12G Linux）**：代码与灵魂彻底分离，所有运行状态全在 `./data/` 目录（`soul.yaml`, `config.yaml`, `dafeiyu.sqlite3`, `browser_profiles/`, `backups/`）。
7. **备份与日志铁律（遵循上级 AGENTS.md）**：
   - 自动备份序列只保留最近一份经 `PRAGMA integrity_check` 验证完整的快照，先验证新备份再删除旧备份，启动时同步清理旧恢复包。
   - 不输出高频重复的调试噪音日志，仅记录状态变化、首次异常及真实操作失败。

## 2. 统一数据库契约（`data/dafeiyu.sqlite3`）
开启 `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;`。核心表：
- `kv_state(key TEXT PK, value_json TEXT, updated_at TEXT)`：保存生命状态机状态（`mood`, `energy`, `social_drive`, `sleep_schedule`, `interest_slots`, `platform_circuit_breakers` 等）。
- `relations(entity_id TEXT PK, platform TEXT, display_name TEXT, role TEXT, affinity REAL, profile_json TEXT, style_notes TEXT, last_interaction_at TEXT, updated_at TEXT)`：人物关系画像（`role`: `owner` / `close_friend` / `friend` / `group`）。
- `messages(id INTEGER PK, session_id TEXT, platform TEXT, sender_id TEXT, sender_name TEXT, direction TEXT, content TEXT, meta_json TEXT, created_at TEXT)`：短期对话流（用于上下文窗口与防抖追踪）。
- `episodes(id INTEGER PK, source TEXT, title TEXT, summary TEXT, inner_thought TEXT, emotion TEXT, tags TEXT, importance REAL, url TEXT, shared_with_owner INTEGER DEFAULT 0, created_at TEXT)` + `episodes_fts`（FTS5 虚拟表，索引 `title, summary, inner_thought, tags`）：跨平台统一经历库（QQ/B站/小黑盒/贴吧/网页/日记）。
- `followups(id INTEGER PK, target_entity_id TEXT, platform TEXT, topic TEXT, context_hint TEXT, due_after TEXT, status TEXT, created_at TEXT, completed_at TEXT)`：跨天惦记/待办追踪（陪伴感核心）。
- `evolution_pool(id INTEGER PK, kind TEXT, content TEXT, source_ref TEXT, status TEXT, weight REAL, created_at TEXT, reviewed_at TEXT)`：自我进化候选池（`kind`: `slang` / `expression` / `lesson` / `interest`；`status`: `pending` / `approved` / `rejected`）。
- `outbox(id INTEGER PK, platform TEXT, target_id TEXT, session_type TEXT, bubbles_json TEXT, reason TEXT, status TEXT, created_at TEXT, sent_at TEXT)`：主动外发队列（供 AstrBot 轮询发送或主人审批）。
- `owner_tasks(id INTEGER PK, command TEXT, status TEXT, result_summary TEXT, created_at TEXT, completed_at TEXT)`：主人控制台/私聊下达的任务队列。
- `budget_ledger(id INTEGER PK, model TEXT, tier TEXT, task_type TEXT, prompt_tokens INTEGER, completion_tokens INTEGER, multiplier REAL, credits_used REAL, created_at TEXT)`：OpenDesign 精确记账表。
- `activity_feed(id INTEGER PK, event_type TEXT, platform TEXT, title TEXT, detail TEXT, level TEXT, created_at TEXT)`：面向控制台「今日生活时间轴」的低噪事件流。

## 3. 核心 HTTP 接口契约（`core/app.py`，默认监听 `127.0.0.1:8765`）
所有 `/api/v1/*` 鉴权支持可选 `X-Dafeiyu-Token`（配置为空时本机直连免鉴权）。
- `GET /health`：返回状态、当前生命阶段、内存占用、今日额度占比。
- `POST /api/v1/chat/incoming`：AstrBot 插件调用，提交合并后的 QQ 消息（私聊/群聊、是否被 @、媒体描述等），返回 `{should_reply: bool, bubbles: list[str], delay_ms: list[int], facet: str, mode: str}`。
- `GET /api/v1/outbox/pending?platform=qq`：AstrBot 轮询待发送的主动消息（早晚安、跨天惦记、冲浪分享）。
- `POST /api/v1/outbox/{id}/ack`：AstrBot 回报发送成功或失败。
- `GET /api/v1/console/overview`：返回生命状态、兴趣槽、预算统计、各平台权限/熔断状态、内存占用。
- `GET /api/v1/console/feed?limit=50`：今日生活时间轴。
- `GET /api/v1/console/events`：SSE 实时推送状态变化与新动态。
- `GET /api/v1/console/memory?q=...&source=...`：检索统一经历记忆与人物画像。
- `POST /api/v1/console/memory/note`：主人手动补充/纠正一条记忆或人物备注。
- `GET /api/v1/console/evolution?status=pending` & `POST /api/v1/console/evolution/{id}/review`：审核新学到的语料/梗（`approved` / `rejected`）。
- `POST /api/v1/console/command`：主人下达指令（支持立即触发查资料/去逛某平台/写日记/调整状态）。
- `POST /api/v1/console/platform/{platform}`：动态切换平台模式（`off` / `read_only` / `draft_only` / `auto`）或清除风控熔断。
- `POST /api/v1/console/control`：一键静默/恢复、立即触发一次冲浪/反思/备份。
- `GET /`：提供 `console/index.html` 轻量控制台。

## 4. 根进程守护与掉线自愈（`supervisor.py`）
- 单一根进程统一托管 `dafeiyu-core`（必选）及可选子服务 `astrbot`、`neronet`（在 `config.yaml` 的 `supervisor.services` 中按需开关与配置命令/工作目录/健康探针）。
- 内置指数退避自愈（2s -> 5s -> 15s -> 30s 上限，稳定运行 60s 后重置计数），支持 QQ/NeroNet 掉线重连检测与单服务热重启。
- 定时把所有托管子进程的 `pid / status / uptime / restarts / rss_mb / last_error` 写入 `data/supervisor_state.json`，供控制台实时展示，并监听控制台触发的重载/重启信号（`data/supervisor_cmd.json`）。
- 收到 `SIGINT / SIGTERM` 或停止指令时，按逆序优雅关闭全部子进程并清理 PID 文件，绝不残留僵尸进程或弹窗。

## 5. 控制台「账号快速登录与状态检测中心」（`core/accounts.py`）
所有账号凭据统一收拢在 `data/accounts/`（如 `cookies.json`、`secrets.json`，权限隔离且随 `./data/` 一键迁移，API 返回始终脱敏）：
- `GET /api/v1/console/accounts`：返回全部平台（`opendesign`, `qq`, `bilibili`, `xiaoheihe`, `tieba`）的当前登录态、最后检测时间、账号昵称/摘要、风控熔断状态、是否已配置凭据。
- `POST /api/v1/console/accounts/check`：一键检测指定平台或全部平台真实连通性与登录态：
  - `opendesign`：探测 `/models` 连通性 + 预算账本状态；
  - `qq`：检查最近 AstrBot 心跳 / NeroNet 探针端口连通性；
  - `bilibili`：携带已存 Cookie 请求 `https://api.bilibili.com/x/web-interface/nav` 验证 `isLogin` 与用户名；
  - `xiaoheihe` / `tieba`：检查 Cookie 完整性 + 低噪探活 + 熔断状态。
- `POST /api/v1/console/accounts/bilibili/qr/start` 与 `GET /api/v1/console/accounts/bilibili/qr/poll?qrcode_key=...`：B站官方原生扫码登录（服务端无头可用，扫码确认后自动提取并保存 Cookie）。
- `POST /api/v1/console/accounts/{platform}/credentials`：快速导入 Cookie 字符串、OpenDesign API Key、主人 QQ 或 NeroNet 面板地址，保存后立即触发一次状态检测。
- `POST /api/v1/console/accounts/{platform}/open-login-window`：仅在主人主动点击且本机存在可用浏览器/Playwright 时，临时打开隔离 Profile 登录窗供主人人工扫码/处理风控（绝不静默弹窗抢鼠标）。
- `POST /api/v1/console/supervisor/restart/{service}`：向根进程发出重启单个子服务（如 `neronet`、`astrbot`、`core`）的请求，用于 QQ 掉线快速拉起。

## 6. 旧资产无损重构迁移工具（`tools/migrate_legacy.py`）
支持从旧部署目录 / 恢复副本中按需抽取并去重导入：
1. 人物关系与历史记忆片段 -> `relations` / `episodes`（自动建立 FTS5 索引）；
2. 定时提醒/问候配置 -> `reminders`；
3. 表情包图片与标签 -> `data/stickers/` + `stickers` 表。
支持 `--dry-run` 预演，永不修改源文件，严禁把旧版 71 个冗余库和调试垃圾带进 `dafeiyu-v2`。
