# GUGU WebUI — API 文档（REST 重构基线）

> **契约权威来源：本仓库以后端 OpenAPI 为准** —— 启动服务后访问
> `GET /openapi.json`（Swagger UI：`/docs`、ReDoc：`/redoc`）可导出全量路由、
> 请求/响应模型与参数约束；本文档是其按业务域的说明性配套，若与 OpenAPI 出现
> 分歧，一律以 OpenAPI 为准。
>
> 所有 `/api/*` 成功端点（除图标/文件等二进制响应外）在 OpenAPI 中均声明统一
> `response_model`（`ApiSuccessEnvelope` / `PageEnvelope`），并有
> `tests/snapshots/openapi_routers.json` 快照测试守护，防止无意破坏契约。

## 通用约定

### 1. 统一响应外壳（全库唯一）

**成功（2xx）**

```json
{ "status": "success", "message": "可选提示", "data": { } }
```

- `status` 只允许 `success | error`，**绝不**用于承载业务状态。
- 业务负载一律放在 `data` 内；纯提示类响应可省略 `data`，只带 `message`。
- 业务状态改独立字段：服务器在线 → `data.online: bool`；配对状态机 →
  `data.phase: "pending|accepted|denied"`；验证码 → `data.verified: bool`。

**失败（非 2xx）**

```json
{ "status": "error", "message": "人类可读信息", "code": "机器码", "data": { } }
```

- `code` 示例：`http_401`、`validation_error`、`plugin_not_found`、
  `task_not_found`、`super_admin_required`。业务上下文放在 `data`（例如模组
  上传冲突的 `data.warnings`）。
- 参数校验失败（FastAPI 422）也走该外壳：`code = "validation_error"`，
  `data.errors` 为明细数组，不再输出裸 `{"detail": [...]}`。
- 铁律：`status: "error"` 必须配非 2xx；2xx 不携带错误语义。

### 2. 分页列表

分页响应统一为：

```json
{ "status": "success", "data": { "items": [], "total": 0, "offset": 0, "limit": 50 } }
```

当前已统一的分页端点：`GET /api/players`、`GET /api/chat/messages`、
`GET /api/mods/trash`、`GET /api/audit_logs`。其余列表（`data.plugins`、
`data.packages`、`data.pages`、`data.versions`、`data.files`、
`data.servers` 等）为一次性全量数组，仍放于 `data` 下各自的具名键。

### 3. 命名与数据格式

- 路径 `kebab-case`、查询参数 `snake_case`；资源用复数名词与层级表达从属
  （如 `GET /api/plugins/{id}/versions`）。
- 动作语义：状态切换 → `PUT .../enabled`（body `{enabled: bool}`）；一次性
  副作用命令 → `POST /api/server/commands|controls`、`POST /api/pip/tasks`
  （任务创建返回 `task_id` 后轮询子资源）。
- 时间字段（`ts`、`timestamp`、`released_at`、`last_update_time`、
  `expires_at`、`deleted_at`、`modified_at`、`start_time/end_time/access_time`、
  `last_seen`、`created_at`、`session_seconds` 等）**统一为 epoch 秒**；前端在
  `utils/format.ts` 集中格式化（`formatEpoch`/`formatEpochDate`/`formatDuration`，
  见 `pnpm test:format`）。日志行的内嵌时间字符串属于“日志内容”，不作字段契约。
- 任务状态枚举统一：`running | completed | failed`（PIM 与 pip 一致；
  无 `pending/success/error`）。
- 无意义的重复字段已移除：版本 `date/created_at/release_date` 只留
  `released_at`；在线插件的假 `update_time` 只留 `last_update_time`；
  自更新 `success` 双键、QQ 登录 `ret` 魔数、玩家 `isLocal` 驼峰等均已废除。

### 4. HTTP 状态码语义

| 场景 | 状态码 |
|---|---|
| GET / PUT / POST 成功 | 200 |
| 创建成功 / 任务创建 | 200（含 `data.task_id`）或 201 |
| 参数/业务校验失败 | 400 |
| 未登录 | 401 |
| 无权限（非管理员 / 非超管） | 403 |
| 资源不存在 | 404 |
| 依赖冲突（已存在 / 被依赖） | 409 |
| 上传超限 / 内容不支持 | 413 / 415 |
| 频率限制 | 429 |
| 服务端 / 上游错误 | 500 / 502 / 503 |
| 参数类型 / 枚举校验失败 | 422（统一错误体） |

### 5. 认证方式

1. **浏览器会话**：Cookie `token`（唯一凭证，用户名取自服务端 token 记录，
   不读取 session 中的 `username`）。token 有效期在接口层校验（默认 1 天，
   `remember` 为 365 天），过期即 401 并从库中清除。
2. **子服模式**（`panel_role: slave`）：请求头 `X-Panel-Token`，值为
   `config.json` 中 `panel_master.allowed_tokens` 已启用项的 `token`；可选配
   `allowed_master_ips` 限制来源 IP。此时用户名为 `__panel__`，管理员校验放行
   （权限由主服侧判定）。
3. **脚本/会话签名**：session cookie 由随机生成并持久化到 SQLite 的密钥签名
   （`app_state` 中 `secrets/session_secret_key`），不再使用固定密钥。

权限分三级：`登录`（`get_current_user`）、`管理员`（`get_current_admin`）、
`超级管理员`（`get_super_admin`，仅模组永久清理与上传上限修改等少数动作）。
未登录访问需登录接口 → **401**；已登录但权限不足 → **403**（非 API 页面
401/403 会重定向到登录页）。

登录类接口按失败次数限流（滑动窗口 5 分钟）：同一 IP + 账号 5 次失败，或同一
IP 合计 20 次失败后，返回 **429** `too_many_attempts`（`data.retry_after` 秒数，
表单登录响应另带 `Retry-After` 头）。成功登录清除该账号的失败计数。另有不区分
IP 的上限：临时登录码全站 5 分钟 100 次失败；两步验证码同一账号 15 分钟 10 次失败。

**客户端 IP**（限流、`allowed_master_ips`、配对请求记录均使用）：默认取 TCP 对端
地址，忽略 `X-Forwarded-For` / `X-Real-IP`；仅当对端属于配置项 `trusted_proxies`
时才采信转发头（取 `X-Forwarded-For` 最右侧的非可信地址）。独立运行时 uvicorn
以 `proxy_headers=False` 启动。部署说明见 [公网部署安全指南](公网部署安全指南.md)。

**跨站请求防护**：带 `Origin` 头的 `POST/PUT/PATCH/DELETE` 请求，`Origin` 必须与
请求 `Host`（可信代理的 `X-Forwarded-Host`）或配置项 `allowed_origins` 一致，否则
**403** `origin_mismatch`；`Origin: null` 一律拒绝。无 `Origin` 的请求（非浏览器
客户端）与携带 `X-Panel-Token` 的请求不做此校验。所有响应附带
`X-Content-Type-Options: nosniff`、`X-Frame-Options: SAMEORIGIN`、
`Referrer-Policy: same-origin`。HTTPS 访问（含可信代理声明
`X-Forwarded-Proto: https`）时 `token` cookie 带 `Secure`。

**API 文档**：`/docs`、`/redoc`、`/openapi.json` 需登录（未登录重定向登录页）。

### 6. 多服面板代理（主服）

`panel_role: master` 时，对**可代理**的请求可指定目标：请求头
`X-Target-Server`（值为 `panel_slaves[].id`）或查询参数 `serverId`（转发时从
出站查询剔除）。未指定或 `local` 表示本地执行。

**始终仅在主服本地处理、绝不代理**的清单（`is_proxy_candidate_path`，
由 `tests/test_proxy_local.py` 全量路由扫描守护）：

- 精确路径：`/api/login`、`/api/login/qq_qr/start`、`/api/login/qq_qr/status`、
  `/api/login/options`、`/api/login/totp`、
  `/api/logout`、`/api/auth/me`、`/api/servers`、`/api/panel_merge_config`、
  `/api/audit_logs`、`/api/i18n/languages`、`/api/plugins/online`
  （含旧路径兜底 `/api/online-plugins`）
- 前缀：`/api/pairing/*`、`/api/auth/totp*`

主服转发到子服时不携带浏览器的 `Origin` / `Referer` / `Cookie`，并按主服解析出的
客户端 IP 重写 `X-Forwarded-For`。

### 7. 前端页面（非 API）

`GET /login`、`/index`、`/home`、`/mc`、`/mcdr`、`/plugins`、
`/online-plugins`、`/settings`、`/about`、`/chat`、`/player-chat`、
`/terminal`、`/operation-logs`、`/players`、`/mods` 等由服务端返回 React SPA
的 `index.html`（权限与对应 `Depends` 一致）；非 `/api/*` 的未知路径同样回退
SPA 由前端路由处理。

### 8. 操作审计

多数写操作（插件开关/重载/安装/卸载/更新、服务器控制/命令、配置保存、玩家
白名单/OP/封禁/踢出、模组操作、pip 任务、面板合并配置等）会写入审计，通过
`GET /api/audit_logs` 查询（见下文）。

---

## 认证 / 会话 / 语言

### POST /api/login — 表单登录

- 参数（`application/x-www-form-urlencoded`）：`account`、`password`，
  可选 `temp_code`（临时登录码）、`remember`。
- 属“保持现状”项（表单 + Cookie 会话为常规做法，不纳入 REST 外壳）。
- 当 `disable_other_admin` 为真时，**账号密码与临时码登录都只允许
  `super_admin_account`**（其他账号或 `tempuser` → **403**）。该判断在密码校验
  **之后**：密码错误一律 **401**，不透露哪个账号是超级管理员。
- 账号已启用两步验证：密码正确时返回 **401** `totp_required`，
  `data = {ticket, expires_in}`，不签发 token；再调用 `POST /api/login/totp`。
  临时登录码由控制台签发，不要求两步验证码。
- 失败次数超限 → **429** `too_many_attempts`（见“认证方式”）。
- 登录页为 `GET /login`；QQ 扫码登录：`POST /api/login/qq_qr/start`
  （返回 `code` + `qrUrl`）→ 轮询 `GET /api/login/qq_qr/status?code=...`。
  `code` 记录在发起它的浏览器会话（签名 session cookie）中，其他会话或其他来源的
  `code` → **403** `qq_qr_session_mismatch`；`start` 每 IP 5 分钟最多 10 次。
  配置 `qq_qr_login_enabled: false` 时两个接口均 **403** `qq_qr_disabled`。
  账号启用两步验证时 `status` 返回 **401** `totp_required`（另带 `state`）。

### POST /api/login/totp — 两步验证第二步

- 无需登录。表单参数：`ticket`（来自 `totp_required` 响应）、`code`（6 位）。
- 成功：与 `/api/login` 相同的成功体并写入 `token` cookie。
- 验证码错误 → **401** `totp_invalid`（`data.remaining_attempts`）；票据过期、
  已使用或错误 5 次后 → **401** `totp_ticket_invalid`，需从第一步重新登录。
  同一验证码（同一 30 秒时间步）不能重复使用。

### GET /api/login/options — 登录方式开关

- 无需登录。`data`：`{qq_qr_enabled, temp_code_enabled}`，登录页据此隐藏入口。

### 两步验证管理（权限：登录；仅限账号密码登录的正式账号）

只能管理**当前登录账号**自己的绑定；临时码用户、子服 Panel Token → **400**
`totp_account_unsupported`。密码错误返回 **400** `invalid_password`（不用 401，
避免前端误判为登录失效），并计入登录失败次数。

- `GET /api/auth/totp` → `data: {supported, enabled}`
- `POST /api/auth/totp/setup`，body `{password}` → `data: {secret, otpauth_uri,
  expires_in}`；生成待确认密钥（10 分钟内有效），确认前旧绑定仍然有效。
- `POST /api/auth/totp/enable`，body `{code}` → 启用，并注销该账号其它全部会话
  （保留当前会话），`data.revoked_sessions` 为注销数量。审计 `auth.totp_enable`。
- `POST /api/auth/totp/disable`，body `{password, code}` → 关闭。审计
  `auth.totp_disable`。
- 验证器丢失：MCDR 控制台执行 `!!webui 2fa reset <账号>`（同时注销该账号全部会话）。

### GET /api/auth/me — 当前登录用户（检查登录状态）

- 权限：登录。未登录 → **401** `http_401`。
- `data`：`{username, nickname, is_admin, is_super_admin}`（`nickname` 来自
  QQ 昵称表，无则 `null`）。
- 旧路径 `/api/checkLogin`（顶层平铺）已下线。

### POST /api/logout — API 登出

- 返回 `{"status":"success","message":"Logged out"}`。页面登出仍走
  `GET /logout`（302 重定向登录页）。

### GET /api/i18n/languages — 语言列表

- 无需登录。`data.items`：`[{code, name}, ...]`。
- 旧路径 `/api/langs`（裸数组）已下线。前端当前无消费方，为可保留的过渡接口。

---

## 服务器域

### GET /api/server/status — 服务器状态

- 权限：WebUI 登录态，或公开聊天页的有效会话（query `session_id`）。
  `data = {online: bool, version: string, players: string}`。
- 旧 `/api/get_server_status`（顶层 `status: "online|offline"` 双义）已下线。

### POST /api/server/controls — 启停控制

- 权限：管理员。body `{"action": "start"|"stop"|"restart"}`。
- 非法动作 → **400** `invalid_action`；执行失败 → **400** `control_failed`。
- 旧 `/api/control_server` 已下线。

### POST /api/server/commands — 发送命令

- 权限：管理员。body `{"command": "..."}`（≤2000 字符；空 → **400**
  `invalid_command`）。
- `data` 可选：`{feedback, capture?, timed_out?, note?}`，`message` 为提示。
- 语义：`!` 开头为 MCDR 命令（捕获源权限 4 直接执行）；其余为游戏命令 ——
  RCON 已连接时优先 RCON 并回传直接反馈，否则「直接执行 + 输出捕获」，
  **均不需要 RCON**。`feedback` 可能为空（无回显）。
- 保护：禁止 `!!MCDR plugin reload/unload/disable guguwebui`（含 `!!mcdr` 与
  `plg` 别名、大小写与多余空格变体）与服务器停机命令 `stop`（含 `/stop`）
  → **403** `forbidden_command`；执行失败 → **400** `command_failed`。
- 旧 `/api/send_command` 已下线。

### GET /api/server/command-suggestions — 命令补全

- 权限：登录。query `input`（可选，≤200）。`data.suggestions`：
  `[{command, description}]`。

### GET /api/server/logs — 日志（快照 + 增量统一）

- 权限：登录。query：`cursor`（0=尾部快照；>0=该 counter 之后增量）、
  `max_lines`（1–500，默认 100）。
- `data = {logs: [{line_number, content, source: "mcdr"|"minecraft", counter}],
  total_lines, next_cursor, new_logs_count}`。
- 旧 `/api/server_logs`、`/api/new_logs`（含 `start_line`）已下线合并。

### GET /api/server/rcon-status — RCON 状态

- 权限：登录。`data = {rcon_enabled, rcon_connected, rcon_info?}`
  （`rcon_info` 含 `list_response` / `player_info` / `error`）。

### POST /api/server/rcon-setup — 一键启用 RCON

- 权限：管理员。写入 RCON 配置并尝试连接；**不回传密码**（安全要求），
  `data` 仅含 `{rcon_host, rcon_port}` 等非敏感项。
- 旧 `/api/setup_rcon` 已下线。

### 监控（MonitorService，权限：登录）

- `GET /api/monitor/overview`：最新快照。`data = {ts, online, uptime, tps,
  mspt, cpu:{system,minecraft}, memory:{total,available,used,percent,minecraft,
  swap_total,swap_used,swap_percent}, disk:{path,total,used,percent},
  load:{load1,load5,load15}, network:{rx,tx}}`。`ts/uptime` 为 epoch 秒。
  TPS/MSPT 经 RCON 采样（每秒记录；RCON 不可用或命令不支持时为 `null`）。
- `GET /api/monitor/history?metric=cpu&range=1h`：时间序列。`metric ∈
  cpu|memory|network|tps|mspt|load|disk`，`range ∈ 10m|30m|1h|6h|12h|1d|3d|7d`
  （非法值 422 `validation_error`）。`data = {metric, range, sample, points:
  [{t(epoch 秒), ...}]}`（≤1h 秒级采样、更久 1 分钟均值；服务端降采样 ≤1500 点）。
- `GET /api/monitor/table?range=1h`：统计表。`data = {range, stats: {指标:
  {avg, min, max}}}`。
- 监控服务缺失时 **503** `monitor_unavailable`。

---

## 配置域

### GET /api/plugins/{plugin_id}/config-files — 插件配置文件列表

- 权限：管理员（列表内容可指向敏感配置文件）。`data.files`：
  `[{path, name, has_web}]`。
- 旧 `/api/list_config_files` 已下线。

### GET /api/config-files — 加载配置文件

- 权限：管理员（可读目录包含 WebUI 自身 `config.json`，其中有 AI Key、
  面板 token、SSL 密钥口令等敏感字段）。query：`path`（必填；受 SafePath
  约束，含 `./`、`..` 与嵌套斜杠，故放查询参数而非路径段）、`translation`、
  `type`（auto/json/yml/yaml/properties/html）。
- `data = {path, type, content, config_data?}`；缺文件 → **404**
  `config_file_not_found`（不再返回 `{}`）；越权路径 → **403`
  `path_not_allowed`。
- 旧 `/api/load_config`、`/api/load_config_file`（含任意路径 raw 版）已下线。

### PUT /api/config-files — 保存配置文件

- 权限：管理员。query `path` 同 GET。body 二选一：`content`（原文，旧
  save_config_file 语义）或 `config_data`（结构化，旧 save_config 语义）；
  同时/都不给 → **400** `invalid_body`。
- 保护文件（WebUI 自身 config.json）→ **403** `protected_file`；缺文件 →
  **404** `config_file_not_found`（旧 `"fail"` 状态值已废除）。

### GET/PUT /api/web-config — WebUI 配置

- GET 权限：登录；PUT 权限：管理员。PUT body 为结构化字段（`WebConfigSaveRequest`，
  未给字段不修改，无 `action` 分派），覆盖 host/port/super_account、
  ssl_*、ai_*、public_chat_*、chat_*、icp_records、panel_*、`qq_qr_login_enabled`、
  `trusted_proxies`、`allowed_origins` 等。
- GET 的 `data.ai_api_key` 恒为空串，以 `ai_api_key_configured` 判断是否已配置。
- GET 额外返回 `data.repository_sources`：已登记来源摘要
  `[{repo_id, name, name_key, is_official, is_loose, allow_install}]`，供旧版页面
  下拉与绑定弹窗只按 `repo_id` 展示仓库名称；该字段**不含仓库地址**（设置页
  旧仓库配置弹窗仍读取原有 `mcdr_plugins_url` / `pf_plugin_catalogue_url` /
  `repositories` 字段）。
- 旧 `/api/get_web_config`、`/api/save_web_config`（action 翻转）已下线。

### GET /api/config/icp-records — ICP 备案

- 公开。`data.icp_records`：`[{icp, url}]`。

### GET/PUT /api/custom-assets/{kind} — 自定义 CSS/JS

- `kind ∈ css|js`。GET 权限：登录 → `data.content`；PUT 权限：管理员，body
  `{content}`。
- 旧 `/api/load_file`、`/api/save_file` 已下线。

---

## 插件域

### GET /api/plugins — 已安装插件列表

- 权限：登录。`data.plugins`：完整本地元数据数组（含 id/name/version/
  status/author/link/dependencies/repository/图标等，由
  `PluginService.get_plugins_list` 提供）。
- 只读取本地插件元数据并立即返回，不访问 PIM 清单/仓库或网络；`version_latest`
  为当前版本占位、`repository` 为 `null`，页面应再调用下方
  `GET /api/plugins/update-status` 异步合并来源与更新信息。
- 单项请用子资源（见下），**无 `plugin_id` 查询参数**。

### GET /api/plugins/update-status — 本地插件来源与更新状态（批量）

- 权限：登录。query 只接受 `refresh`（可选布尔，`1/true` 绕过缓存）与
  `serverId`；未知/重复/非法参数 → **422** `invalid_query` 或
  `validation_error`。
- 一次批量返回所有本地插件的来源与最新版本，避免本地插件页 N+1 查询：
  `data = {items: [{plugin_id, version_latest, repository, origin_status,
  origin_label, origin_repo_id}], checked_at, cached}`；`repository` 为
  `{repo_id, is_official, name_key, name}`（不返回 `url`），无来源时为 `null`。
- 来源优先级与 `GET /api/plugins/{plugin_id}/repository` 一致（已验证 >
  手动绑定 > 自动推断 > 已配置来源顺序 `official` → `pf` → 自定义）；
  `version_latest` 只取该来源**允许安装且兼容宿主的最新稳定版本**（跳过预发布与
  不兼容版本；简化目录按版本号比较），找不到时保持当前版本。
- 后端合并为一次 PIM 清单扫描、一次绑定读取与按来源批量推断/版本查询，结果在
  进程内缓存 45 秒（`cached: true`）；安装/更新/卸载/启停/重载与来源绑定/
  解绑会立即失效缓存，`refresh=1` 可强制重算。
- 配置非法 → **503** `repository_config_invalid`；PIM 不可用 → **503**
  `pim_unavailable`。

### GET /api/plugins/{plugin_id} — 单个插件

- 权限：WebUI 登录态，或公开聊天页的有效会话（query `session_id`）。
  `data.plugin`；不存在 → **404** `plugin_not_found`。

### GET /api/plugins/online — 在线插件目录

- 权限：管理员。query 只接受 `repo_id`（推荐）或旧兼容参数 `repo_url`（可选）
  与 `serverId`；同时提供 `repo_id` 与 `repo_url` → **422** `invalid_query`；
  未知/重复参数 → **422** `invalid_query`。
- 仓库来源来自旧版 `config/guguwebui/config.json`（`mcdr_plugins_url`、
  `repositories: [{name, url}]`）与内置 PF 目录；`repo_id` 为已登记来源的稳定
  标识（`official` / `pf` / `custom-<摘要>`）；`repo_url` 仅兼容旧客户端，必须
  与某个已配置来源地址完全一致；未知来源 → **404** `repo_not_found`；省略时
  合并所有已配置来源。
- 返回 `data.items` 目录数组，字段：`id`、`name`、`version`、
  `latest_version`、`description`、`authors`、`dependencies`、`labels`、
  `repository_url`、`link`、`license`、`license_url`、`downloads`、
  `readme_url`、`last_update_time`（epoch 秒或 null）。不返回仓库地址列表或
  物理路径；恒走主服本地（不代理）。
- 单个来源不可达且无可用缓存时跳过该来源（指定 `repo_id`/`repo_url` 时返回空数组）；
  `config.json` 不可读/非法 → **503** `repository_config_invalid`；PIM 连接
  不可用 → **503** `pim_unavailable`。旧 `/api/online-plugins`（裸数组）已下线。

### GET /api/plugins/web-pages — 注册的插件网页

- 权限：登录。`data.pages`：`[{id, path, name, icon}]`。旧 `/plugins/web_pages`
  已下线。
- `GET /api/plugins/web-pages/{plugin_id}/icon`：图片图标（二进制）；未配置/
  越界/缺失 → **404**。

### PUT /api/plugins/{plugin_id}/enabled — 启用/禁用

- 权限：管理员。query 只接受 `serverId`（或 `X-Target-Server` 头）；body 仅
  接受 `{enabled: bool}`（严格布尔；未知字段/非法类型 → **422**
  `validation_error`）。`true` 加载、`false` 卸载。
- 由 PIM 2 引擎生成并执行 `enable`/`disable` 任务，路由同步等待任务完成
  （最长约 20 秒）：成功返回 `message`；失败/超时 → **400**
  `plugin_action_failed`。写审计 `plugin.toggle`。
- `plugin_id = "guguwebui"` → **400** `webui_self_operation`；`pim_helper`
  → **409** `pim_host_managed`。旧 `POST /api/toggle_plugin` 已下线。

### POST /api/plugins/{plugin_id}/reload — 重载

- 权限：管理员。query 只接受 `serverId`（或 `X-Target-Server` 头）；body 为
  空或 `{}`（未知字段 → **422** `validation_error`）。
- 由 PIM 2 引擎执行 `reload` 任务并同步等待（最长约 20 秒）：成功返回
  `message`；失败/超时 → **400** `plugin_action_failed`。写审计
  `plugin.reload`。
- 保护对象规则同启用/禁用。旧 `POST /api/reload_plugin` 已下线。

### POST /api/plugins/{plugin_id}/install|update|uninstall — 安装/更新/卸载

- 权限：管理员。query 只接受 `serverId`（或 `X-Target-Server` 头），目标服
  标识会透传到计划、任务执行器、绑定与任务查询。
  - `install` / `update`：body 可省略、`{}` 或仅含
    `{version?, repo_id?, repo_url?}`（未知字段/非法类型 → **422**
    `validation_error`；`repo_id` 与 `repo_url` 同时提供 → **422**
    `invalid_query`）；`version` 缺省由引擎求解最新兼容版本；`repo_id` 指定
    已登记来源，`repo_url` 仅兼容旧客户端；两者都缺省时按配置来源顺序查找
    首个收录来源；
  - `uninstall`：body 为空或 `{}`（未知字段 → **422**）；卸载任务由引擎
    求解并联动处理依赖方（默认禁用依赖方）。
- 返回 `data.task_id`，任务由 PIM 2 引擎求解、固定摘要并执行；前端轮询
  `GET /api/pim/tasks/{task_id}` 获取进度。
- 错误：
  - `plugin_id = "guguwebui"` → **400** `webui_self_operation`（文案
    “不允许安装/更新/卸载 WebUI 自身”）；
  - `plugin_id = "pim_helper"` → **409** `pim_host_managed`；
  - 未知 `repo_id` / `repo_url` → **404** `repo_not_found`；
  - 计划/执行失败（阻断、来源/版本/摘要解析失败、卸载未安装等）→ **500**
    `pim_task_create_failed`；
  - 外部提供方缺少对应能力或连接不可用 → **503** `pim_unavailable`；
  - 未知/重复查询参数 → **422** `invalid_query`。
- 安装/更新无实际变更（已安装或已是最新版本）时创建真实已完成任务并返回
  `task_id`，任务消息为“插件 X 已安装 / 已是最新版本 / 已是版本 V”。指定
  版本的更新无变化时，任务快照记录经校验的 `version` 并在投影中输出
  “已是版本 V”；旧外部提供方未返回 `version` 时回落为“已是最新版本”。
- 写审计：`pim.install_plugin`、`pim.update_plugin`、`pim.uninstall_plugin`
  （详情只含 `plugin_id`、`version`、`task_id`，不记录 URL 或路径）。

### PIM 子域（版本 / 仓库 / 任务 / 安装）

当前旧版 HTTP 接口是唯一对外实现，直接驱动 `src/guguwebui/PIM/` 内部引擎
（求解、计划、任务、执行器、摘要复验、回滚与仓库解析）。不再提供
`/api/pim/v2/*`、`/api/pim/inventory`、`/api/pim/v2/repositories` CRUD、
`/api/pim/v2/legacy-import`、`/api/pim/v2/authorizations`、
`/api/pim/v2/protection` 或 `/api/pim/v2/external/update|disable` 等路由；
也不存在 `repositories.json` 或旧配置导入接口。

- `GET /api/plugins/{plugin_id}/repository`（登录；query 只接受 `repo_id` 或旧
  兼容参数 `repo_url`（可选）与 `serverId`；同时提供 → **422**
  `invalid_query`；未知来源 → **404** `repo_not_found`）：
  返回 `data = {repository, origin_status, origin_label, origin_repo_id}`，
  其中 `repository` 为 `{repo_id, url, is_official, name_key, name}`
  （`name_key` 为 `official | loose_repo | custom`；官方/PF 的 `name` 为
  `null`，自定义来源返回配置名称；`url` 仅为旧客户端兼容保留，旧版页面只
  显示仓库名称不展示地址），`origin_repo_id` 为解析出的来源 ID。指定
  `repo_id`/`repo_url` 时仅在该来源内推断。`origin_status` 判定顺序：
  1. `verified`：PIM 来源记录与当前文件指纹/版本匹配；
  2. `bound`：管理员手动绑定与当前文件指纹/版本匹配；
  3. `inferred`：按 `official` → `pf` → 自定义来源顺序在目录中推断；
  4. `unknown`：未找到来源（`repository`、`origin_label` 与 `origin_repo_id`
     为 `null`，仍返回 **200**）。
  文件变化、版本变化或绑定来源不再配置时，已验证/绑定失效并回落。配置非法 →
  **503** `repository_config_invalid`；PIM 不可用 → **503** `pim_unavailable`。
- `POST /api/plugins/{plugin_id}/repository`（管理员；query 只接受 `serverId`）：
  body 为 `{repo_id}`（推荐）或旧兼容 `{repo_url}` / `{name}` 三者其一（严格
  字符串；未知字段、同时提供多个、空值或非字符串 → **422**
  `validation_error`）。`repo_id` 必须是已登记来源 ID（格式非法 → **422**，
  未登记 → **404** `repo_not_found`）；`repo_url` 必须与已配置来源地址完全
  一致；`name` 匹配已配置来源名称/`repo_id`（官方与 PF 也接受
  `official`/`loose_repo`/`PF`），未匹配 → **404** `repo_not_found`；插件未
  安装 → **404** `plugin_not_found`；无法取得文件指纹 → **400**
  `binding_unavailable`；多个副本无法确定 → **409** `duplicate_copies`；
  `guguwebui` → **400** `webui_self_operation`，`pim_helper` → **409**
  `pim_host_managed`。
  - 绑定键为 `plugin_id + version + 文件指纹 sha256`，保存在共享 SQLite
    `pim_bindings` 表；同一插件只保留当前文件对应的绑定，文件或版本变化即失效。
  - 绑定只影响来源展示与更新检查来源；安装/更新仍经 PIM 计划与摘要复验。
  - 成功返回 `data = {repository, origin_status: "bound", origin_label,
    origin_repo_id, binding}` 并写审计 `pim.plugin_repository_bind`（只含
    `plugin_id`/`repo_id`/`version`/结果，不含 URL 或路径）；外部提供方缺少
    绑定能力 → **503** `pim_unavailable`。
- `DELETE /api/plugins/{plugin_id}/repository`（管理员；query 只接受
  `serverId`）：解除该插件的手动绑定，返回 `data = {plugin_id, removed}` 并写
  审计 `pim.plugin_repository_unbind`；保护对象与外部缺能力规则同上。
- `GET /api/plugins/{plugin_id}/versions`（登录；query 只接受 `repo_id`（推荐）
  或旧兼容参数 `repo_url`（可选）与 `serverId`；同时提供 → **422**
  `invalid_query`）：`data.versions` 条目统一
  `{version, tag_name, prerelease, released_at, download_url, download_count,
  size, description}`（`released_at` 为 epoch 秒或 null；旧
  `date/created_at/release_date` 均已移除）。
  - `repo_id`/`repo_url` 未登记 → **404** `repo_not_found`；省略时按来源顺序
    查找收录来源，找不到 → 返回 `[]`；
  - 指定来源中无该插件/版本或来源不可达且无缓存 → 返回 `[]`；
  - 配置非法 → **503** `repository_config_invalid`；PIM 不可用 → **503**
    `pim_unavailable`。
- `GET /api/pim/tasks`（登录；query 只接受 `limit` 1–200 默认 50、`offset`
  ≥0 默认 0、`plugin_id`、`stage`（PIM 阶段枚举）、`active` 布尔与
  `serverId`）：`data = {items, total, offset, limit, active}`，`items` 为任务
  投影（不含 `events`，其余结构化字段同下）。`active=1` 时按
  `queued/preparing/applying/verifying/rolling_back` 逐阶段取活跃任务，按
  `started_at` 倒序合并后分页；否则调用 PIM `list_history` 支持分页与
  插件/阶段过滤。非法参数 → **422** `validation_error`；PIM 不可用 → **503**
  `pim_unavailable`；PIM 错误按 `task_not_found` 404、权限/跨服 403 等映射。
- `GET /api/pim/tasks/{task_id}`（登录；query 只接受 `serverId`）：
  `data.task_info` 为兼容旧版并透传 PIM 结构的任务投影：
  `{id, plugin_id, action, status, stage, stage_label, active, progress,
  message, start_time, end_time, access_time, all_messages, error_messages,
  plan_id, version, event_seq, started_at, finished_at, updated_at,
  initiator, approver, executor, items, warnings, error, recovery, events}`。
  - 兼容旧字段：`status` 只有三种值（真实 `succeeded` 映射 `completed`；
    `queued/preparing/applying/verifying/rolling_back` 映射 `running`；其余终态
    映射 `failed`）；`message`、`all_messages`、`error_messages` 仍按旧格式
    输出可读中文行与错误码列表，不返回路径、仓库地址、令牌或任意异常文本；
  - 结构化字段（透传 PIM 白名单快照与事件）：`stage_label` 为中文阶段标签，
    `active` 表示是否处于活跃阶段；`items` 为逐项结果
    `{plugin_id, action, status, from_version, to_version, repo_id, sha256,
    error}`；`warnings` 为 `{code, message, plugin_id?, plugin_ids?,
    repo_id?}`；`error` 为 `{code, message, stage?, plugin_id?,
    item_index?}`；`recovery` 为 `{state, transaction_id, code, message}`；
    `events` 为 `{seq, at, stage, stage_label, code, label, message,
    plugin_id?, item_index?, progress?}`；`initiator/approver/executor` 为
    PIM 白名单主体与执行方信息；
  - 不存在、或不是 PIM 2 引擎任务（例如旧安装器任务 ID）→ **404**
    `task_not_found`；跨服/跨主体 → **403** `cross_server` /
    `cross_subject`。
  - `GET /api/pim/tasks/bootstrap-{suffix}` 为隐藏的管理员路由（不进入
    OpenAPI），查询当前 WebUI 生命周期内最近 16 条、30 分钟内的成功
    bootstrap 安装任务；不存在 → **404** `task_not_found`。
- `POST /api/pim/tasks/{task_id}/cancel`（管理员；query 只接受 `serverId`；
  body 为空、`{}` 或 `null`，未知字段 → **422** `validation_error`）：调用
  PIM `cancel_task` 请求取消任务（排队/准备阶段直接取消，写入阶段在安全检查点
  停止，不会强杀），返回 `data.task_info`（同任务投影，不含事件）。写审计
  `pim.cancel_task`（成功/失败均记录 `task_id`、`plugin_id`、`action`、
  `server_id`、结果与错误码）。错误：不存在 → **404** `task_not_found`；
  终态/不可取消 → **409** `task_terminal` / `task_not_cancellable`；
  权限/跨服 → **403**；PIM 不可用 → **503** `pim_unavailable`。
- `DELETE /api/pim/tasks`（管理员；query 只接受 `serverId`）：清除当前管理员、当前服务器下已结束的历史任务记录及其事件与已完成事务，返回 `data = {cleared, remaining}`；进行中的任务、`recovery_required` 任务及其关联事务会保留，避免破坏人工恢复现场。写审计 `pim.clear_tasks`（含 `server_id`、`cleared`、`remaining` 与结果，不含敏感数据）。PIM 不可用或外部提供方缺少 `clear_history` 能力 → **503** `pim_unavailable`。
- `GET /api/pim/tasks/{task_id}/events`（登录；query 只接受 `after_seq` ≥0
  默认 0、`limit` 1–200 默认 200、`wait` 0–10 秒默认 0 与 `serverId`）：调用
  PIM `wait_task_events` 长轮询增量事件，返回
  `data = {task_info, events, state, after_seq, event_seq}`；`task_info` 同任务
  投影（不含 `events`），`events` 仅包含 `seq > after_seq` 的新事件（结构同
  任务投影的 `events`），`state ∈ events|terminal|timeout`，`event_seq` 为任务
  当前事件序号。参数非法 → **422**；不存在/权限/不可用错误映射同上。
- `GET /api/pim/recovery`（管理员；query 只接受 `serverId`）：返回 PIM 人工
  恢复诊断 `data = {required, items, hidden, instructions}`；`items` 为白名单
  投影的待恢复项（含 `recovery_id`、`classification`、`plugin_id`、`error`、
  `recovery`、`entries`、`runtime`、`uncertain_items`、`backup_summary`、
  `quarantine_summary`、`staging_present`、`actions`、`instructions`、
  `confirmation`），不含绝对路径或任意异常文本。外部提供方缺少恢复能力或
  PIM 不可用 → **503** `pim_unavailable`。
- `POST /api/pim/recovery/{recovery_id}/resolve`（管理员；query 只接受
  `serverId`；body `{action: "mark_resolved"|"cleanup_only"|"cancel_unchanged",
  confirmation: 64 位小写十六进制, idempotency_key?}`，未知字段/非法值 →
  **422** `validation_error`；省略 `idempotency_key` 时服务端生成
  `webui-*`）：调用 PIM `resolve_recovery` 确认处理恢复项，返回
  `data = {recovery_id, action, resolved, transaction_id, required, task_info}`
  （`task_info` 为处理后的任务投影或 `null`）。写审计
  `pim.recovery_resolve`（记录 `recovery_id`、`action`、`server_id`、结果、
  错误码与任务 ID，不记录 `confirmation`）。错误：不存在 → **404**
  `recovery_not_found`；确认不匹配/无需恢复 → **409**
  `recovery_confirmation_mismatch` / `recovery_not_required`；不允许的动作/
  验证失败 → **400** `recovery_action_not_allowed` /
  `recovery_verification_failed`；权限/跨服 → **403**；PIM 不可用 → **503**
  `pim_unavailable`。
- `GET /api/pim/status`（管理员；query 只接受 `serverId`）：在旧字段
  `pim_status: "installed"|"not_installed"` 与 `message` 基础上补充
  `provider: "embedded"|"external"|null`、`health`、`reason_code`、
  `external_version`、`bundle_version` 与 `recovery_required`
  （`true|false|null`，外部提供方缺少状态能力或不可用时为 `null`）。其中
  `pim_status` 仍只表示本机插件目录中是否存在 `pim_helper`；不返回维护预览或
  授权摘要。
- `POST /api/pim/bootstrap`（管理员；query 只接受 `serverId`）：body 为空、
  `{}` 或 `null`（未知字段 → **422** `validation_error`）。从当前 WebUI
  随包资源组装并安装外部插件 `pim_helper`，等待 MCDR 加载、核对并握手；
  不接收路径、下载地址或确认摘要，不覆盖已有副本。
  - 已安装时返回成功消息（无 `task_id`）；
  - 成功安装返回 `message` 与 `data.task_id`（`bootstrap-*`）；
  - 冲突/正忙/准备失败 → **409** `pim_conflict` / `pim_busy` /
    `pim_prepare_failed`；状态锁等待超时 → **503** `writer_busy`；安装/加载
    失败 → **500** `pim_bootstrap_failed`（`data.stage` 标识阶段）；结构化
    错误保留 `code`、`status_code` 与 `data`；
  - 成功与失败均写审计 `pim.install_pim_bootstrap`（记录 `server_id`、结果、
    消息/任务 ID 或错误码，不记录路径或 URL）。
- 仓库配置来源（旧版方案）：
  - 配置文件为 `<MCDR 配置目录>/guguwebui/config.json`，只读取
    `mcdr_plugins_url`（可选，覆盖官方目录地址）、`repositories`
    （`[{name, url}]`）与内置 PF 地址 `PF_PLUGIN_CATALOGUE_URL`；
  - 来源顺序固定为 `official` → `pf` → `custom-<sha256(url)[:12]>`，同址
    去重；所有来源均允许安装；非法地址条目跳过；不存在配置时使用默认官方与
    PF；
  - 每次请求重新读取配置，新增/删除/修改来源即时生效并清理旧来源缓存；
    `config.json` 无法读取、非 JSON 对象、重复键或超过 256 KiB → **503**
    `repository_config_invalid`；
  - 不读取 `repositories.json`，不提供仓库 CRUD 或旧配置导入；
  - 来源状态与手动绑定见上文 `GET/POST/DELETE /api/plugins/{plugin_id}/repository`：
    绑定仅影响来源展示与更新检查，写入仅管理员可调用，保存在共享 SQLite
    `pim_bindings` 表。
- PIM 2 内部状态（任务与事件、写前事务、计划与幂等/受理记录、安装来源记录、
  手动来源绑定、写入者代次、保护项与调用授权、仓库目录缓存、GitHub Release 缓存）保存在
  WebUI 共享 SQLite 数据库 `<MCDR 配置目录>/guguwebui/guguwebui.sqlite3`
  的 `pim_` 前缀表中；数据库由 MCDR 配置根定位，内置与外部提供方共享同一
  库，开启 WAL、`busy_timeout` 与短事务。`pim_helper/v2/` 仅保留运行期
  非数据文件（`writer.lock`、任务 `staging/`、`backups/`、`quarantine/`
  与缓存刷新 `.lock`）。这些都属于内部实现，不是对外配置面；不提供
  `authorizations.json` / `protection.json` 的对外配置入口，也不要手工编辑
  数据库或运行期文件。数据库不可用或状态损坏时返回 `state_unavailable`，
  未知更高版本状态返回 `state_version_unsupported` 且只读拒写。
- 第三方插件 Python 只读 API：通过 `server.get_plugin_instance('pim_helper')`
  发现入口，`get_api(major=2)` 获取只读句柄；公开方法为 `describe()`、
  `list_installed(offset=0, limit=None)`、`list_repositories()`、
  `search(repo_id, q='', offset=0, limit=50)`、
  `versions(repo_id, plugin_id, version=None, offset=0, limit=50)`、只读
  `list_bindings()` 与 `get_status()`。
  `list_repositories()` 返回 `{repo_id, name, priority, allow_install}`，不含
  `url`；`list_bindings()` 只返回绑定键与 `repo_id`，不含地址；公共句柄不提供
  变更、审批、任务历史/事件订阅、恢复、授权、保护、来源绑定写入或仓库写入接口
  （内部方法调用返回 `permission_denied` 或 `admin_required`）。
  外部重载后旧句柄失效，需要重新发现；WebUI 重载不会停止外部服务。
- 游戏内 `!!pim` 只读命令随外部 `pim_helper` 加载注册：`help`、`status`、
  `local`、`search`、`versions`（`help` 权限 0，其余权限 2）；变更类命令尚未
  实现。

### 插件后端 API 代理（扩展点，保持现状）

`/api/plugin/{plugin_id}` 与 `/api/plugin/{plugin_id}/{subpath}`：第三方插件
`register_plugin_page(api_handler=...)` 注册的自定义接口。方法/入参/返回由插件
自定，**不纳入统一外壳**；`auth` 注入 `{username, auth_via, is_admin,
is_super_admin, is_panel}`；支持 multipart 文件解析；错误语义
404/415/400/413 由插件注册规则决定。

---

## 玩家域（权限：管理员）

数据源为 `whitelist.json` / `ops.json` / `banned-players.json` /
`banned-ips.json` / `usercache.json` 与 RCON 实时查询；服务器离线时文件类操作
退化为直接改写（重启生效，`message` 会说明）。

- `GET /api/players`：分页列表（`search`/`filter ∈ all|online|offline|bot|op`/
  `offset`/`limit ≤200`/`exclude_bots`）。`data.items`（分页统一；旧
  `data.players` 已下线）+ `total/offset/limit/online_count/bot_count/
  server_running`。条目字段：name/uuid/online/is_bot/ips/ip/is_op/whitelisted/
  banned/session_seconds/total_playtime/last_seen(epoch 秒)/position/dimension。
- `GET /api/players/bots`：`data = {bots, total, server_running}`。
- `GET /api/players/whitelist`：`data = {enabled, members:[{name,uuid}],
  server_running}`。
- `GET /api/players/ops`：`data = {ops:[{name,uuid,level?,
  bypassesPlayerLimit?}], server_running}`。
- `GET /api/players/bans`：`data = {players:[{name?,uuid?,reason?,created?,
  expires?,source?}], ips:[...], server_running}`（时间字段来自原版封禁文件，
  属文件内容）。
- 在线情况统计（会话日志驱动，数据存于 `guguwebui_static/player_stats.json`
  的 `sessions`，保留 90 天；`range ∈ 10m|30m|1h|6h|12h|1d|3d|7d`，非法值
  422 `validation_error`；`exclude_bots` 排除无 IP 玩家/假人）：
  - `GET /api/players/stats/overview?range=1h&exclude_bots=`：`data =
    {range, current_online, avg_online, peak_online, peak_ts(epoch 秒),
    active_players, total_sessions}`。
  - `GET /api/players/stats/online-history?range=1h&exclude_bots=`：`data =
    {range, sample: "1m", points: [{t(epoch 秒), value}]}`（扫描线精确
    并发数，按分钟分桶，服务端降采样 ≤1500 点）。
  - `GET /api/players/stats/daily?range=7d&exclude_bots=`：`data =
    {range, points: [{date: "YYYY-MM-DD", players, sessions, playtime}]}`。
  - `GET /api/players/stats/players?exclude_bots=&limit=`：`data =
    {players: [{name, uuid?, online, sessions, total_playtime, avg_session,
    first_seen?, last_seen?}], total}`（累计时长来自聚合含历史，会话次数/
    平均每次来自会话日志）。
- `PUT /api/players/whitelist`：body `{enabled}` 开关；`POST
  /api/players/whitelist/reload`：重载。
- `PUT/DELETE /api/players/whitelist/{name}`：增删成员（自动重载）。
- `PUT/DELETE /api/players/{name}/op`：设/撤 OP。
- `POST /api/players/{target}/ban`：body `{type: "player"|"ip", reason?}`；
  `type` 非法 → **400** `invalid_type`。
- `POST /api/players/{target}/unban`：body `{type}`（改文件，重启生效）。
- `POST /api/players/{name}/kick`：body `{reason?}`。

动作失败错误码：`server_not_running`(400)、`command_failed`(400)、
`ban_not_found`(404)、`file_write_failed`(500)。
写审计：`whitelist.*`、`player.op|deop|ban|ban_ip|unban|unban_ip|kick`。
旧动作路径（POST 集合 + body 带 name/target）全部下线。

---

## 模组域（权限：管理员，工作目录 `mods/` 顶层 `.jar`/`.jar.disabled`）

文件操作响应统一 `{status, message?, data}`，`data` 含操作状态字段
`{server_running, needs_restart, effective_after: "restart"|"next_start",
warnings}`。

- `GET /api/mods`：`data = {mods, server_running, mods_path}`。条目
  `modified_at` 为 **epoch 秒**，含元数据/依赖/冲突/大小/警告等。
- `GET /api/mods/icon?filename=`：受限大小图标二进制（不走外壳）。
- `POST /api/mods/upload`（multipart：`file`/`enabled`/`acknowledge_warnings`）：
  超限 **413**、重名 **409**、损坏 **400**；兼容性警告首请求返回 **409** 且
  错误体 `data.warnings` 供二次确认，确认后带 `acknowledge_warnings=true`
  重提。成功 `data` 含 `mod` 与操作状态。
- `PUT /api/mods/{filename}/enabled`：body `{enabled, acknowledge_warnings?}`
  （旧 `POST /mods/toggle` + body filename 已下线）。
- `POST /api/mods/trash`（body `{filename}`）→ `GET /api/mods/trash`
  （分页外壳，`data.items`，`deleted_at` 为 epoch 秒）→ `POST
  /api/mods/trash/{id}/restore`、`DELETE /api/mods/trash/{id}?confirm=true`
  （仅超管；非超管 403 `super_admin_required`；缺 confirm 400
  `confirm_required`）。
- `GET /api/mods/configs?mod_id=&associated_only=`：`data.files`。
- `GET /api/mods/config?path=`：`data = {path, content?, config_data?}`；
  `PUT /api/mods/config`：body `{path, content?, config_data?}`。
  JSON/YAML/Properties 可结构化保存；JSON5/TOML/CFG/CONF 仅原文。路径限定
  `config/`、`defaultconfigs/`、`<level>/serverconfig/` 等安全根。
- `GET /api/mods/settings`：`data = {upload_max_mib, upload_max_bytes}`；
  `PUT /api/mods/settings`（仅超管）：body `{upload_max_mib}`（1–4096，越界
  **400** `invalid_value`）。

---

## 聊天 / pip / 任务型接口

### 公开聊天

聊天会话体系与 Web 管理端登录相互独立：验证码在游戏内由
`!!webui verify <code>` 绑定 → `PUT /chat/accounts/{name}/password` 签发
`session_id`（或用已有密码 `POST /chat/sessions` 登录）。时间字段
`timestamp` 为 epoch 秒。

公开聊天页是匿名入口，会话除下列 `/chat/*` 接口外，还可读取两个只读接口用于
页面展示：`GET /api/server/status?session_id=`（在线人数/版本）与
`GET /api/plugins/{plugin_id}?session_id=`（页脚版本号）。其余需要登录的接口
不接受聊天会话，管理类接口仍只认 WebUI 登录态。

- `POST /api/chat/verifications`：生成验证码 → `data {code, expire_minutes}`。
  未启用公开聊天 → **403** `public_chat_disabled`。
- `GET /api/chat/verifications/{code}`：查绑定 → `data {verified: bool,
  player_id?, message?}`；码不存在/过期 → **404** `verification_not_found` /
  **400** `verification_expired`。
- `PUT /api/chat/accounts/{name}/password`：body `{code, password}`；路径
  `name` 必须与码绑定玩家一致（否则 **400** `verification_mismatch`）；
  成功后**直接签发会话**，`data` 含 `session_id/player_id/uuid`。验证码猜测
  类失败计入 IP 级限流（**429** `too_many_attempts`）。
- `POST /api/chat/sessions`：body `{player_id, password}` → `data` 含
  `session_id`。账号不存在 **404** `user_not_found`；密码错 **401**
  `invalid_password`；IP 超限 **429** `ip_limit_exceeded`；失败次数超限
  **429** `too_many_attempts`（`data.retry_after`）。
- `GET /api/chat/session/{session_id}`：`data {valid, player_id?, uuid?}`；
  不存在 **404** `session_not_found`、过期 **401** `session_expired`。
- `DELETE /api/chat/session/{session_id}`：登出（幂等）。
- `GET /api/chat/messages`：权限为 WebUI 登录态，或启用公开聊天时携带
  `session_id` 的聊天会话（否则 **403** `public_chat_disabled` /
  **401**）。分页外壳（query `limit`(1–200)/`offset`/`after_id`/`before_id`）
  → `data.items`（新→旧）。
- `GET /api/chat/messages/incremental?after_id=&player_id=`：同上权限，
  轮询增量 → `data {messages, last_message_id, online: {web, game, bot}}`；
  聊天会话访客的心跳固定记为会话绑定的玩家，不能替他人上报在线。
- `DELETE /api/chat/messages`（管理员）：清空。
- `POST /api/chat/messages`：body `{message, player_id, session_id?}` 广播到
  游戏。需 `public_chat_to_game_enabled`（**403** `chat_to_game_disabled`）；
  Web 管理端已登录且 username==player_id 走管理员通道；否则校验会话
  （401 `invalid_session` / `session_player_mismatch` / `session_expired`，
  **429** `rate_limited`）。

旧路径 `/chat/get_messages|get_new_messages|check_session|check_verification|
send_message|set_password|logout|login|generate_code|clear_messages` 全部下线。

### pip 包管理（仪表盘）

- `GET /api/pip/packages`（管理员）：`data.packages: [{name, version}]`。
- `POST /api/pip/tasks`（管理员）：body `{action: "install"|"uninstall",
  package}`。非法 action → **400** `invalid_action`；空包名 → **400**
  `invalid_package`。返回 `data.task_id`，写审计 `pip.install|uninstall`。
- `GET /api/pip/tasks/{task_id}`（管理员）：`data.task_info`，结构同 PIM 任务
  （`status: running|completed|failed`；`all_messages` 逐行收集 pip
  stdout/stderr，`error_messages` 为错误子集）。不存在 → **404**
  `task_not_found`（前端停止轮询）；终态 30 分钟无访问回收。
- 任务终态只取 `completed|failed`，不再有“成功但永不结束”的轮询
  死循环；轮询条件显式三态判定。

---

## 审计 / WebUI 自身更新

### GET /api/audit_logs（管理员）

- query `offset`/`limit`（默认 0/50，上限 500）。分页外壳：`data.items`，
  条目 `{id, ts(epoch 秒整型), operation_type, summary, detail?, account?}`。
- 恒主服本地（不代理）。旧顶层 `records` 平铺已迁入 `data.items`。

### POST /api/self_update（管理员）

- 向 MCDR 发送 `!!MCDR plugin install -U -y guguwebui` 指令，
  返回 `{"status":"success","message":...}`（旧 `success` 双键已移除）。

### GET /api/self_update_info（管理员）

- `data`：更新信息对象（未采集时 `{"available": false}`；否则含
  `available/current/latest` 等）。

### POST /api/deepseek（管理员，AI 查询）

- body `{query, system_prompt?, model?, api_key?, api_url?}`；上游响应原样放
  入统一外壳 `data`（OpenAI 兼容结构如 `choices[0].message.content`）。
  业务错误 400/500 走统一错误体；未登录 401。

---

## 多服面板与配对

响应外壳、`data.phase`（pending/accepted/denied）状态机、入参 Pydantic 模型
（校验失败 422）、`expires_at` 等时间 epoch 秒。配对类请求不经过代理，须在
目标机直连。

- `GET /api/servers`（登录）：`data.servers: [{id, name, enabled, local}]`
  （`local` 取代旧驼峰 `isLocal`）。
- `GET/PUT /api/panel_merge_config`（管理员）：读 `data {panel_role,
  panel_slaves, panel_master}`；写 body `{panel_role: "master"|"slave",
  panel_slaves?, panel_master?}`，失败 **500** `config_write_failed`。
  旧 `POST /panel_merge_config` 已下线。
- 子服侧：`POST /api/pairing/enable` → `data.expires_at`（epoch 秒）；
  `POST /api/pairing/disable`；非子服 → **400** `role_mismatch`。
- 子服侧 `POST /api/pairing/request`（无需登录，body `{master_name?}`）：
  窗口外 → **403** `pairing_window_closed`；成功 `data {phase: "pending",
  request_id}`（首个请求后窗口自动关闭）。
- 子服侧 `GET /api/pairing/pending`（管理员）→ `data.pending`；
  `POST /api/pairing/accept|deny`（body `{request_id}`；accept 生成 token 写入
  `panel_master.allowed_tokens`，请求不存在 **404** `request_not_found`）。
- `GET /api/pairing/status?request_id=`（公开）：`data.phase`（accepted 时含
  `token`）。
- 主服侧 `POST /api/pairing/connect_request`（管理员，body
  `{slave_name, base_url}`）：请求子服 `/pairing/request`，不可达/拒绝 →
  **400** `pairing_request_failed`；成功 `data {phase: "pending",
  connect_id}`。
- 主服侧 `GET /api/pairing/connect_status?connect_id=`（管理员）：轮询子服
  `/pairing/status`；accepted 时把子服写入 `panel_slaves` 并返回
  `data {phase, server:{id,name,base_url}}`；`connect_id` 不存在 → **404**
  `connect_not_found`。跨服读取统一走 `data.phase` 契约。

---

## 保持现状 / 不做统一外壳的例外

- `/api/plugin/{plugin_id}/...`：第三方插件扩展点（见上）。
- `POST /api/login`：表单登录 + Cookie 会话；QQ 扫码端点（`code/qrUrl/state`
  顶层字段）随登录体系保留。
- 二进制响应：`/api/plugins/web-pages/{id}/icon`、`/api/mods/icon`、静态资源、
  自定义 css/js 不经外壳。
- SSE/长连接（未来日志实时推送）：另行设计，不属于本轮 REST 范围。

---

## 旧路径迁移速查（重构对照）

| 旧路径 | 新路径 |
|---|---|
| `GET /api/get_server_status` | `GET /api/server/status` |
| `POST /api/control_server` | `POST /api/server/controls` |
| `POST /api/send_command` | `POST /api/server/commands` |
| `GET /api/command_suggestions` | `GET /api/server/command-suggestions` |
| `GET /api/get_rcon_status` | `GET /api/server/rcon-status` |
| `POST /api/setup_rcon` | `POST /api/server/rcon-setup` |
| `GET /api/server_logs`、`/api/new_logs` | `GET /api/server/logs`（cursor 分页） |
| `GET /api/list_config_files?plugin_id=` | `GET /api/plugins/{id}/config-files` |
| `GET /api/load_config`、`/api/load_config_file*` | `GET /api/config-files?path=` |
| `POST /api/save_config`、`/api/save_config_file*` | `PUT /api/config-files?path=` |
| `GET /api/get_web_config` | `GET /api/web-config` |
| `POST /api/save_web_config` | `PUT /api/web-config` |
| `GET/POST /api/load_file`、`/api/save_file` | `GET/PUT /api/custom-assets/{kind}` |
| `GET /api/plugins`（?plugin_id= 过滤） | `GET /api/plugins/{plugin_id}` |
| `POST /api/toggle_plugin` | `PUT /api/plugins/{id}/enabled` |
| `POST /api/reload_plugin` | `POST /api/plugins/{id}/reload` |
| `GET /api/plugins/web_pages` | `GET /api/plugins/web-pages` |
| `GET /api/online-plugins`（裸数组） | `GET /api/plugins/online`（`data.items`，仓库源来自 `config.json`） |
| `GET /api/pim/plugin_repository` | `GET /api/plugins/{id}/repository` |
| `GET /api/pim/plugin_versions` | `GET /api/plugins/{id}/versions` |
| `POST /api/pim/install_plugin` | `POST /api/plugins/{id}/install`（旧接口直接驱动 PIM 2 引擎，返回 `task_id`） |
| `POST /api/pim/update_plugin` | `POST /api/plugins/{id}/update`（返回 `task_id`） |
| `POST /api/pim/uninstall_plugin` | `POST /api/plugins/{id}/uninstall`（返回 `task_id`） |
| `GET /api/pim/task_status?task_id=` | `GET /api/pim/tasks/{task_id}`（旧 `task_info` 投影，新增结构化字段与事件） |
| 本地插件页逐插件 `GET /api/plugins/{id}/repository` | `GET /api/plugins/update-status`（批量来源与更新状态，保留原接口兼容） |
| `GET /api/check_pim_status` | `GET /api/pim/status` |
| `GET /api/install_pim_plugin` | `POST /api/pim/bootstrap` |
| `GET /api/pip/list` | `GET /api/pip/packages` |
| `POST /api/pip/install`、`/pip/uninstall` | `POST /api/pip/tasks` |
| `GET /api/pip/task_status?task_id=` | `GET /api/pip/tasks/{task_id}` |
| `GET /api/checkLogin` | `GET /api/auth/me` |
| `GET /api/langs` | `GET /api/i18n/languages` |
| `POST /chat/generate_code` | `POST /api/chat/verifications` |
| `POST /chat/check_verification` | `GET /api/chat/verifications/{code}` |
| `POST /chat/set_password` | `PUT /api/chat/accounts/{name}/password` |
| `POST /chat/login` | `POST /api/chat/sessions` |
| `POST /chat/check_session` | `GET /api/chat/session/{id}` |
| `POST /chat/logout` | `DELETE /api/chat/session/{id}` |
| `POST /chat/get_messages` | `GET /api/chat/messages` |
| `POST /chat/get_new_messages` | `GET /api/chat/messages/incremental` |
| `POST /chat/send_message` | `POST /api/chat/messages` |
| `POST /chat/clear_messages` | `DELETE /api/chat/messages`（管理员） |
| `POST /players/ban|unban|kick`、`POST /players/op|deop`、`POST /players/whitelist/*`（集合） | `POST /players/{target}/ban|unban|kick`、`PUT/DELETE /players/{name}/op`、`PUT/DELETE /players/whitelist/{name}`、`PUT /players/whitelist`、`POST /players/whitelist/reload` |
| `POST /mods/toggle` | `PUT /mods/{filename}/enabled` |
| `POST /panel_merge_config` | `PUT /api/panel_merge_config` |
| 旧 `/api/audit_logs` 顶层 records | `/api/audit_logs`（data.items 分页） |

> 本表为 REST 重构收尾基线。所有旧路径均已
> 下线、**不保留别名**；`panel_merge/proxy.py` 的“不代理”本地清单、
> `tests/test_proxy_local.py`、`tests/test_contract.py` 与 OpenAPI 快照
> `tests/snapshots/openapi_routers.json` 共同守护该基线。
