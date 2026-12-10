# 独立 MCP Client：Windows x64 便携版

## 直接使用

完整解压 `KohakuTerrarium-MCP-Client-Windows-x64-portable.zip` 到可写目录，然后双击 `Start-KT-MCP-Client.vbs`。不必另外安装 Python 或 KT，也不需要手填 kt_python、workspace_path、kt_home。

如果系统不允许 VBS，使用 `Start-KT-MCP-Client.cmd`。`Check-KT-MCP-Client.cmd` 只检查随包环境并初始化本地配置，不启动 endpoint、不请求服务器、不打印密钥。

请先关闭旧窗口再使用新的启动入口。直接执行 `python -m kt_mcp_client` 属于旧的源码运行入口，不负责便携版首次初始化。

公网 origin 和验证 key 输入框会回填本机上次完整连接验证成功的设置，key 以星号遮盖并使用 Windows DPAPI 加密保存。失败的尝试不会覆盖成功记录；旧版本升级兼容已有 profile。MCP 地址不会直接从缓存显示，仍需当前公网验证成功。开机静默自启直接读取本机配置。

公网 origin 右侧可点“粘贴”，验证成功的 MCP 地址右侧可点“复制”；剪贴板只在点击时访问。托盘退出会在后台停止本地 MCP 和 SSH 隧道，确认停止后才退出，不重复执行停止命令；停止失败会提示重试。

开机自启、状态和耗时集中在窗口右上角，下方只保留三行输入/地址。窗口高度随内容调整；较长的状态文字可点击查看完整详情。

同一配置目录只运行一个客户端：再次双击会唤回已有窗口，不会重复启动本机 MCP；开机自启发现已有实例时保持静默。不同配置目录可以分别运行。

## Studio 自动连接

保持原来的简洁三行界面：没有额外授权按钮，不弹授权窗口，不需要填写或复制 Cookie/token。保持本机桌面 Studio 打开，客户端默认在后台通过 **Windows WebView2 官方共享会话接口**连接当前 Windows 用户的 Studio。

后台组件不显示窗口、不加载网页、不运行脚本，也不读取/解密/复制 Cookie 数据库；只匹配 Studio 固定专用目录、正在运行的浏览器进程与 Default profile，然后取得本机 `127.0.0.1:8001` 的 `kt_launch`。不读取 Chrome/Edge 的其他登录态，不关闭 Studio 鉴权。WebView2 自身可能正常维护 profile/cache 元数据。

只读验证成功后以 Windows 当前用户 DPAPI 加密保存到 `data/control/studio-auth.json`，与公网 key、profile 分开。GUI/托盘运行时每 30 秒检测，Studio 重启导致登录态失效后会尝试自动更新，不会自动重发失败消息。显式设置 `data/control/studio-auto-auth.json` 的 `enabled: false` 可保留退出自动同步的选择。

此 MCP 可使用 Studio 业务 API，包括账号、包、会话和目标管理；请只把 MCP 地址交给可信客户端。Studio 未打开或系统环境不兼容时不会冒充连接成功，也不影响文件工具。公网 MCP 就绪不代表 Studio 已通过验证。关闭同步或忘记本机凭据不撤销 Studio 服务端会话。

## Studio API 与权限

随包静态契约固定为原生 Studio `2.2.1.dev20261102`，API metadata 版本为 `1.5.0`。覆盖 379 个业务 HTTP 操作、326 条路径、16 类，含 199 个 GET 和 180 个非 GET；完整 OpenAPI 的另 3 个操作是健康、就绪及前端 SPA 兜底，不包含在业务工具中。原始前端/UI 资源不随此扩展提供，未来原生版本不会自动导入。

使用六个分组工具 `studio_operations`、`studio_operation_schema`、`studio_read`、`studio_action`、`studio_action_receipt`、`studio_secret` 查目录、查 schema、执行和查收据，不为每条 HTTP 路由增加 GUI。实际变更前先 dry run，使用稳定操作 ID 与 request ID；结果不确定时不自动重放。敏感字段使用本地当前用户 DPAPI secret 引用，绝不把明文凭据发到聊天。另提供有界 WebSocket 观察、双向 chat/UI 回复、终端和 memory build；本地委派须显式注册配置并单独提供模型凭据，不复制原生配置中的凭据。详见 [STUDIO_API.md](STUDIO_API.md)。

完整 MCP URL 授予当前用户范围内的文件读写、shell 和 Studio 控制能力；它不是 OS 管理员提权，也不绕过原生鉴权。凭据轮换可能使其他客户端断连；删除本机 secret 不等于服务端撤销。契约和 mock 测试不能证明所有变更都已在真实服务执行。

## 随包内容

- `runtime/`：完整的独立 CPython 3.14.0、Tcl/Tk、KT 2.1.5 及其安装依赖。不是引用 C 盘 Python 的 venv。
- `tools/openssh/`：官方 Win32-OpenSSH 的客户端、所需 DLL 和许可证；不安装 SSH 服务。确切版本为 `10.0.0.0p2-Preview`，来源及 SHA256 在 `source.json`。
- `src/`：客户端源码，包括首次启动初始化逻辑。
- `control/`：独立 Studio 扩展及固定版本 `studio_api_contract.json`；不会引用生产 Bridge 的 control 目录或收据库。
- `STUDIO_API.md`：分组 API、流式工具、委派和授权边界说明。
- `server/`：独立 provisioning 服务源码及 Nginx、systemd、SSH 配置示例；不会自动部署到 VPS。
- `scripts/build_portable.py`：可重复执行的打包逻辑。
- `requirements-runtime.lock.txt`、`runtime/bundle-manifest.json`：本次运行依赖快照。
- `tests/`：原有测试与便携版初始化/打包边界测试。

运行环境通过 DLL 对应的 `python314._pth` 限制模块搜索，不使用系统旧 KT 或用户 site-packages。Tk/SSL/SQLite/Win32/KT 会在构建时实测。

## 首次运行创建的本地内容

```text
项目目录/
  data/
    profile.json              自动生成的本机配置
    last-successful-connection.json  上次成功的 origin 与 DPAPI 加密 key
    portable-location.json    安装位置标记，不是 endpoint proof
    tools.yaml                点击启动后由客户端生成
    control/studio-auth.json  后台保存的 Studio 登录态，仅当前 Windows 用户 DPAPI 加密
    control/studio-secrets.json  显式导入的 DPAPI secret 引用库（如需）
    kt-home/                  独立 KT 配置和 endpoint 状态
    runtime/                  独立进程记录、日志
  workspace/                  无正式注册表时的回退工作区
```

首次初始化会读取当前电脑可用的正式工作区注册表，并动态发现本机可用盘符根目录（例如 C:\、D:\、E:\）；这些根目录覆盖其下的全部子目录。没有可用注册表时仍保留包内 `workspace/` 作为 `localpc` 回退。目录只写入本机 profile，不在 GUI 中展示，也不会把其它电脑的目录写死。既有文件/命令、任务、工作区及会话/目标工具保留，并增加分组 Studio API、流式与委派工具；实际工具列表以当前 `tools/list` 为准。Studio 收据保存在本机独立 `data/control/receipts.sqlite3`，不会复用生产收据库。

因此，当前机的独立公网 URL 具备当前用户范围的文件权限，包括已注册的本地/网络工作区读写以及 bash/python；实际目录以 `workspaces` 和本机 profile 为准。不要把 URL 交给不受信任的客户端；独立端仍使用自己的 endpoint secret、SSH 私钥、8865/18766，生产 8765/18765 和生产 Bridge 不变。

默认本地端口 `8865`、预留远端端口 `18766`，不使用原生产的 `8765/18765`。远端端口尚未配置/授权时，不代表可以连接。

默认不再依赖 AppData 下的手工配置。需要自定义已有 profile 时，显式运行：

```powershell
.\runtime\python.exe -I -X utf8 .\launch.py --config "D:\MyIndependentConfig" --check
```

已有 profile 不自动覆盖。新增设备请分发干净 ZIP；不要复制使用后的 data。运行中的 KT 以及 data 内的绝对路径、进程身份和加密凭据不能通过移动目录安全迁移，程序会拒绝静默复用旧位置数据。

## 公网接入部署

本地环境打包完整不等于任意新设备都已授权；本项目当前设备的公网服务已部署并通过实际验收。GUI 点击按钮遵循 `setup → start → url → provisioning → SSH 隧道 → 公网验证` 流程。公开 URL 只能来自 KT 的实际返回，不能手工生成。

服务端使用 `server/` 中的 provisioning 服务、独立 Nginx route map 和独立 SSH 账号；当前设备分配远端 loopback 端口 `18766`。首次完成设备注册后，注册 token 会以 Windows DPAPI 保护形式写入本机 `data/profile.json`；不会进入源码、Git 或通用便携 ZIP，也不会从生产 Bridge 复制。环境变量 `KT_MCP_PROVISION_TOKEN` 仍可用于一次性脚本覆盖，`KT_MCP_PROVISION_URL` 可用于显式 HTTPS API 地址覆盖（默认 origin 使用 `/provision`）。不要把已注册设备的 `data/` 目录复制给其他设备。

GUI 要求输入本机获授权的 HTTPS origin 和对应验证 key；验证 key 仅以 DPAPI 保护形式保存。按钮会在注册后使用独立设备 SSH 反向隧道，并实际执行公网 MCP `initialize`、`tools/list` 和默认工作区无害 `tree` 只读调用；只有这些步骤全部成功才显示地址。没有服务器、origin、验证 key、隧道或公网路由时，界面会报告具体失败，不会显示虚假的成功地址。`--provision` 使用同一套门禁；`--status`/`--start`/`--stop` 仍可单独管理生命周期。

GUI 启动 SSH 后会等待公网就绪（最多 45 秒），针对暂时断连和 HTTP 408/502/503/504 有限重试，不重复注册；每次完整验证最多 15 秒且不超过剩余总预算，避免较慢的代理/TUN 路径因原先的 8 秒限制误报超时；每次都必须完整通过 MCP 握手、工具列表和只读调用。手动启动及开机静默恢复都会持续监测 SSH；`auto_reconnect=true` 时，隧道断开后自动重建，无需再次点按钮。认证/语义错误不会重试，退出会取消等待并停止监测。

勾选“开机自动启动（登录后后台运行）”后，当前 Windows 用户登录时会静默启动客户端，并在已有 origin 和独立设备配置时自动恢复本机 MCP；不会在每次登录时重复注册设备。窗口右上角 `X` 只会隐藏到任务栏通知区域；托盘右键“退出并停止本地 MCP”会停止独立 KT 和 SSH 隧道。开机自启只写入当前用户的 HKCU Run 项，不保存 token、私钥或 endpoint secret。

## 命令行

```powershell
.\runtime\python.exe -I -X utf8 .\launch.py --check
.\runtime\python.exe -I -X utf8 .\launch.py --status
.\runtime\python.exe -I -X utf8 .\launch.py --start
.\runtime\python.exe -I -X utf8 .\launch.py --stop
```

`--url` 和 `--provision` 可能输出包含访问凭据的完整 MCP URL，只在确有需要时使用，不要把输出贴到公开日志。

## 重新构建

在 Windows x64、完整 CPython 3.14.0（含 Tcl/Tk）的构建机器上，为项目建立专用 `.venv`，不使用生产 Bridge 的解释器。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-runtime.lock.txt
.\.venv\Scripts\python.exe scripts\build_portable.py
```

构建过程复制专用环境中的依赖和 CPython 基础运行文件；首次下载官方 OpenSSH ZIP 时校验锁定的 SHA256。不会复制全局 Python 的第三方包。`runtime` 已存在时不会覆盖可能正在使用的环境；仅重新打包代码可以执行：

```powershell
.\runtime\python.exe -I -X utf8 scripts\build_portable.py --zip-only
```

输出在 `dist/`，附 `.sha256` 校验文件。打包采用目录/文件允许列表，排除 `.venv`、data、workspace、真实 .env、服务端注册数据库、路由文件、备份、缓存和运行日志。源码里的依赖声明和构建脚本进入版本控制；较大的 runtime 和 ZIP 作为发布产物，不提交到 Git。

## 单文件 EXE（可选）

如果希望只拿一个文件启动，可在 Windows x64 构建机执行：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe scripts\build_single_exe.py --output "D:\Desktop\magpie-windows-amd64.exe"
```

生成的 EXE 是一个自解压启动器，沿用同一简洁界面，不增加授权窗口：它把已验证的便携包释放到稳定缓存后，继续调用原有 `runtime/pythonw.exe`，不会把 KT 或 SSH 逻辑重写一遍。若 EXE 放在本项目目录旁边，会优先复用现有 `data/`、DPAPI token、SSH 私钥和已验证地址；否则会在本机缓存中初始化一份新的 profile，不能自动继承另一台电脑的凭据。不要把 `data/` 打进 EXE 或分发包。

如果目标文件正在被旧版 tray 进程占用，请先退出旧进程，再执行覆盖；构建脚本不会强杀或覆盖正在使用的文件。

单文件启动器把大 ZIP 放在 Windows 数据资源中，不再每次先释放到 PyInstaller 临时目录。同版本缓存完整时只读小型版本元数据并启动缓存运行环境，不重复解包或计算大 ZIP 的哈希；首次安装、修复和升级仍完整校验 SHA256，再按允许列表解包，保留升级回滚与运行中拒绝覆盖机制，不改 `data/`、设备私钥或工作区。首次释放和 Windows 安全扫描仍可能较慢。任务管理器短暂出现同名两个 EXE 是启动器的父子进程，不代表两份 MCP。此优化只针对打开程序，不会省略公网验证。

升级时请先从托盘选择“退出并停止本地 MCP”，不能只点 `X`；用新版文件名启动后，如需自启，请取消再重新勾选自启以更新入口，避免旧 EXE 在下次登录时覆盖回旧程序。

此包针对 Windows x64；未宣称已在没有 Python 的全新 Windows 虚拟机上完成验收。干净 ZIP 的换目录运行测试与本机隔离验证，不替代跨机器、公网端到端或签名安装包验证。


## 启动耗时与“未配置”提示（2026-10-20 修订）

GUI 和 `--provision` 会先在本地检查服务器注册地址及 `KT_MCP_PROVISION_TOKEN`。
没有凭据时立即提示具体缺项，不启动新 KT 实例、不提交请求，也不把失败伪装成成功。
这不影响显式的 `--start`/`--status`/`--stop` 管理操作。

注册流程使用上游已有的 `mcp-serve start --wait 5`，随后仅在必要时通过上游 `status --json`
有界轮询本地就绪；不再先等待 30 秒尚未建立的公网路由。普通 `--start` 的公网等待语义不变。
GUI 显示检查配置、初始化、启动本地 KT、提交注册四个阶段，以及本次/本阶段耗时。
本地 KT 就绪、注册成功与公网连接成功是三个不同的状态。

错误已分别显示为缺少注册凭据、注册地址无效、HTTP 404、HTTP 401/403、连接失败或超时。
HTTP 404 表示当前注册路由不可用；仅重新打开软件或填写任意 token 都不能部署服务器。
需要由管理员完成独立 `server/` 服务部署、匹配的注册凭据和设备 SSH 授权。
本次设备已完成独立 provisioning、SSH 隧道和公网 MCP 验收；没有修改原生产 Bridge、原生产端口或生产密钥。
