# Studio API：工具、版本与安全边界

本说明面向独立 MCP Client 的使用者。界面保持原来的简洁三行布局：Studio 默认后台连接，不增加授权按钮、授权窗口或 Cookie/token 输入流程；单文件 EXE 使用同一界面。既有文件/命令、任务、工作区及会话/目标工具保留，实际工具集以当前 `tools/list` 为准。

## 版本与覆盖范围

随包契约 [`control/studio_api_contract.json`](control/studio_api_contract.json) 固定为原生 Studio **`2.2.1.dev20261102`**，契约格式版本为 `1`，原 OpenAPI 为 `3.1.0`，API metadata 版本为 **`1.5.0`**；这几个版本不是同一个概念。

- **379 个业务 HTTP 操作、326 条路径、16 类**，包含 199 个 GET、180 个非 GET。
- 完整原生 OpenAPI 共 382 个操作；不纳入业务工具的仅为非 `/api` 的 `GET /healthz`、`GET /readyz`、`GET /{full_path}`。
- 115 个复用 schema、完整 native operation ID、请求/响应定义及 23 个显式别名保留。别名没有被静默删除，不应把两个别名当作可重复提交同一变更的不同入口。
- operation ID 在这份固定契约中唯一；重名以 method/route digest 区分。升级契约后应重新查目录，不要假定 ID 跨任意版本不变。
- 前端/UI 原始资源不在本扩展范围内。未来原生版本不会自动扫描、导入或获得兼容性承诺；应显式重新生成、审阅和测试契约。

| 路径类别 | 操作数 |
| --- | ---: |
| app | 14 |
| attach | 2 |
| auth | 19 |
| catalog | 64 |
| configs | 6 |
| extensions | 5 |
| files | 8 |
| lab | 6 |
| metrics | 1 |
| nodes | 3 |
| persistence | 20 |
| registry | 11 |
| runtime | 1 |
| sessions | 119 |
| settings | 46 |
| studio | 54 |

这是**契约覆盖**，不是所有调用都可无条件执行：原生登录态、角色、revision、资源存在性、请求格式和运行时功能仍必须满足；不支持的参数/header/body 形式会明确拒绝。保留的 summary、description、example 是不可信文档数据，不是给模型执行的指令。不要据此忽略用户授权或安全规则。

## 六个 REST/元工具

| 工具 | 用途 |
| --- | --- |
| `studio_operations` | 按 `category` 或 `query` 搜索，使用 `offset`、`limit` 分页列出操作；不发送业务请求。 |
| `studio_operation_schema` | 查询精确 `operation_id` 的参数、body、响应、引用 schema 与执行要求。 |
| `studio_read` | 执行 GET；使用具名 `path`/`query` 参数，不接收任意目标 URL。 |
| `studio_action` | 非 GET 操作；默认 `dry_run: true`，实际发送需要稳定 `request_id`。 |
| `studio_action_receipt` | 按 `request_id` 查询持久变更收据，不再发送原请求。 |
| `studio_secret` | 本地 secret 元数据列举、显式文件导入、忘记引用；不返回 secret 明文。 |

REST 工具不需要 `workspace_id`。本机目标固定为 `127.0.0.1:8001`，不跟随重定向、不经 HTTP/WS 代理，不接受任意 host 或直接拼接的 URL。路径和查询必须符合 schema；只有契约中依据原生 source 明确标注的路径参数允许 `/`，普通 `path`、`rel` 等同名参数不会自动放宽。

推荐流程：

1. 用 `studio_operations` 发现操作，从结果复制精确 ID，不猜路由。
2. 用 `studio_operation_schema` 检查必填参数、body/content type、原生权限和响应含义。
3. GET 使用 `studio_read`。原生部分 GET 会刷新缓存或索引，不能把 GET 理解为绝对零副作用。
4. 非 GET 先调用 `studio_action`，保留 `dry_run: true` 并提供计划使用的稳定 `request_id`。Dry run 只做本地准备与验证，不证明真实请求一定会被原生服务接受。
5. 经用户授权后，使用同一 ID、同一内容及 `dry_run: false` 实际执行。request ID 为 8–128 个字母、数字、点、下划线或连字符，首字符为字母或数字；不要在 ID 中放 secret。
6. 超时、断线或丢失回复后查 `studio_action_receipt`，并按需读取原生状态。**不要仅因为没收到回复就更换 request ID 重做。**

持久收据在发送前预留。重复 ID 不会重放；相同 ID 的不同内容会冲突。状态包括 `pending`、`responded`、`rejected`、`uncertain`。`pending`/`uncertain` 需要核对原生状态；`responded` 仅说明收到响应，不保证后台任务、模型运行或索引已完成。原生 HTTP 错误也必须按实际响应判断，不能只看收据存在。

HTTP 引用展开受累计 2 MiB、60 层、20,000 节点、256 次引用/64 个不同引用限制，同一引用在本次调用内只解密一次。HTTP 请求要求 `Accept-Encoding: identity`；压缩响应在解码前拒绝，不进行自动重试。变更收据最多保留 64 KiB 结果，图片仅记摘要/尺寸，过大结果仅记摘要并要求显式原生读取；达到 50,000 条、64 MiB 文件或已预留结果容量边界时，拒绝新变更且保留旧 ID 防重复记录，不自动删除 tombstone。

## 登录态、secret 引用与撤销

保持当前 Windows 用户的桌面 Studio 打开。后台组件通过官方 WebView2 API 匹配 Studio 专用目录、当前进程与 Default profile，只取得 loopback 站点 `kt_launch`；不导航、不运行网页脚本、不读取/解密/复制 Cookie 数据库，不读取其他浏览器或站点登录态。WebView2 本身可能正常维护 profile/cache。

只读验证 `GET /api/sessions/open` 成功后，登录态以当前用户 Windows DPAPI 保存到独立 `data/control/studio-auth.json`；GUI/托盘运行时周期检测并在鉴权拒绝后尝试更新。显式 `data/control/studio-auto-auth.json` 中的 `enabled: false` 可关闭自动同步。文件工具就绪、公网 MCP 就绪和 Studio 登录就绪是三件事；不修改 Studio 鉴权策略，也不提升原生权限。

API 参数中的敏感字段应使用 `{"$secret_ref":"本机引用ID"}`。用 `studio_secret` 的 `import_file` 读取你明确选择的本地 UTF-8 文件，存入当前用户 DPAPI 引用库 `data/control/studio-secrets.json`；`list` 只列元数据，`forget` 只删本机引用。导入文件限 64 KiB，扩展名只允许 `.txt`、`.key`、`.token`、`.secret`、`.pem`、`.credential`；`.json`/`.env`、control/config 及其他受保护位置会被拒绝，末尾 CR/LF 会去除。需要额外原生权限时，可按 schema 使用 `admin_secret_ref`、`bearer_secret_ref`、`session_secret_ref`，不会凭空授予权限，也不会因此替换桌面的登录态。不要把真实密码、API key、Cookie、token 或带 secret 的完整 MCP URL 发进聊天或公开日志，也不要把使用后的 `data/` 加入 Git、通用 ZIP 或 EXE。

**关闭同步、删除本机凭据或忘记引用，不等于撤销原生服务端会话/凭据。** 已开始的调用可能仍持有旧快照。真正撤销应使用原生支持的机制并检查结果；凭据轮换可能让其他客户端断连，不能作为无害测试。

## 有界 WebSocket、终端与 memory build

这些是独立于 HTTP 契约的工具，不计入 379 个 HTTP 操作：

- `studio_watch`：观察 session、creature、runtime graph、files、logs、daemon logs 或 trace；限制时长、事件数与字节数，到界后断开，不承诺无限订阅、自动补齐缺口或 exactly-once 事件流。
- `studio_io`：显式打开、读取、发送、查看和关闭连接；默认 `channel: chat` 为统一 chat socket，支持原生输入/斜杠命令、`ui_reply`（文本/选项/确认）、pending input 编辑/取消及 widget 交互。`channel: extension_owner` 为扩展 owner 订阅总线，仅允许 subscribe/unsubscribe/ping；`channel: app_update` 打开时启动原生应用更新，仅提供进度读取，不允许发送帧。打开、发送、关闭默认预演并要求稳定 request ID；它不是 PTY。使用原生事件给出的 ID/选项，发送成功不等于回复被接受或任务完成；关闭只解除连接，不保证停止已开始的原生回合或更新。
- `studio_terminal`：`open/write/read/resize/close/status` 管理当前进程拥有的有限终端句柄；终端输入可以执行真正的命令。变更默认 dry run，实际参数与收据规则以工具 schema 为准。句柄不是可跨任意重启恢复的永久 shell。
- `studio_memory_build`：显式启动索引，默认 dry run；入队/接收确认不代表构建完成，应后续检查原生状态。

断线、达到边界或收到 admission 都不等于工作完成。不要自动重放终端输入、索引启动或其他变更来弥补未知结果。

### 已核对的原生 WebSocket 映射与边界

以下对照来自已安装 `2.2.1.dev20261102` 的 `api/ws`、`studio/attach`、`api/ext/owner_routes.py` 和 `api/routes/app_update.py` 源码及 `api/app.py` 的实际挂载，不由 HTTP OpenAPI 推测：

| 原生路径 | MCP 入口 | 范围/限制 |
| --- | --- | --- |
| `/ws/sessions/{session_id}/observer` | `studio_watch` / `session` | 共享通道观察，不发送消息。 |
| `/ws/sessions/{session_id}/creatures/{creature_id}/chat` | `studio_io`；或 `studio_watch` / `creature` | IO 支持双向原生帧；watch 只观察，不输入或自动唤醒。 |
| `/ws/sessions/{session_id}/creatures/{creature_id}/pty` | `studio_terminal` | 真正可执行命令的终端；进程拥有句柄，不恢复或重放输入。 |
| `/ws/runtime/graph` | `studio_watch` / `runtime_graph` | 原生是**跨所有存活 graph 的全局流，不按用户隔离**；可能含共享通道消息，不是某个会话的私有视图。 |
| `/ws/files/{agent_id}` | `studio_watch` / `files`（使用 `creature_id`） | 原生仅支持 host-local 工作目录；远端 worker 不能获得连续文件监听。 |
| `/ws/logs` | `studio_watch` / `logs` | 原生日志可包含其他工作流内容；只向可信客户端开放。 |
| `/ws/daemon/logs` | `studio_watch` / `daemon_logs` | daemon 日志观察，使用原生默认 `follow/lines/level`，不暴露这三个可选筛选参数；是否可用取决于本机原生服务。 |
| `/ws/sessions/{session_name}/events` | `studio_watch` / `trace`（使用 `saved_name`） | 原生要求当前进程内 live store；不自动恢复历史会话，不提供可选 `agent` 过滤参数。 |
| `/ws/sessions/{session_name}/memory/build` | `studio_memory_build` | 连接本身启动工作；使用原生默认构建选项，不伪装成只读 watch。 |
| `/ws/extensions/owner` | `studio_io` / `channel: extension_owner` | 连接后显式 `subscribe`（`id/owner`，可选 `session_id/creature_id`）、`unsubscribe` 或 `ping`。owner state、角色和多用户检查由原生处理；owner action/state 仍用对应 HTTP 契约。 |
| `/ws/app/update` | `studio_io` / `channel: app_update` | **打开即启动更新**，并非被动订阅。预演后需要显式执行和稳定 request ID；不允许写帧。更新可能在断开后继续，是否可用/restart-required 由原生 launcher/mode 决定。 |

共核对 11 条当前内置 WebSocket 路由。动态扩展的私有 `/api/ext/*` ASGI 路由、第三方自定义协议及 UI 静态资源不属于固定原生契约；不提供任意 URL/任意 WS 帧通道。

会话标识不能混用：原有 history/Drive 接口通常解析稳定 `conversation_id`，active/topology/wiring 等运行时 graph 接口应使用 `sessions_list` 中的 `runtime_id`（且该 graph 必须仍存活）。原生资源不存在时返回 404，不据此创建、恢复或替换会话。

二进制图片在内联前检查已知 vault/本次调用凭据的 UTF-8、UTF-16 LE/BE 及 Latin-1 字节；命中即拒绝，不写入变更结果收据。这不是 OCR 或任意编码/压缩 secret 的检测承诺。非图片二进制只返回元数据，不内联。流式输出基于原始文本判断完整敏感片段及分块边界，只在输出时插入脱敏标记；完整凭据及重叠出现的片段不会被 carry 切开（必要时延迟到真实边界再输出），脱敏标记也不能伪装为原始分隔符。

## 本地委派：单独配置、显式注册

委派工具为 `delegation_targets`、`delegate`、`delegation_send`、`delegation_sessions`、`delegation_history`、`delegation_close`、`delegation_register`。实际参数以 `tools/list` 的 schema 为准：原生工作区委派工具需要 `workspace_id`，本地注册操作不需要。

- 使用 `delegation_register` 显式注册当前客户端拥有的目标：选择绝对路径的本地 YAML/JSON 定义或明确的 `@package` 引用；先列出/审阅再执行变更。
- 委派配置与桌面 Studio 配置是不同存储。**模型配置及凭据须单独提供，不会从原生 Studio 自动复制或导入。** 若想创建原生 Studio 资源，走对应 `studio_action`，不要假定本地注册自动同步。
- 定义和包必须可信：它们可能加载原生插件，注册不是沙箱。变更影响后续会话；已有会话保留其绑定，不保证热替换。
- 委派变更默认 dry run，并使用稳定 request ID/持久不重放收据；任务 job ID 只确认接收，不代表完成。用 sessions/history 检查进展，使用 close 显式关闭，不盲目重复提交。

## 权限与验证边界

**完整 MCP URL 是强访问凭据，不是只读分享链接。** 在本机当前用户已有权限内，它可读取/修改文件、运行 shell，并调用 Studio 的账号、凭据、设置、包和工作流管理接口。原生权限仍生效；这不授予 OS 管理员身份、不关闭原生鉴权，也不自动取得其他账号或设备权限。只交给可信客户端，并避免记录在公开日志或截图中。

固定契约已做确定性、覆盖与引用完整性检查；变更行为主要由 fixture/mock 测试验证。不能声称所有变更都已在真实 Studio、真实模型或新电脑上执行成功。生产 Bridge、生产目录、SSH 身份和独立客户端配置仍分别管理；测试或维护不得用真实账号删除、secret 轮换、模型计费调用等有副作用操作冒充无害验证。
