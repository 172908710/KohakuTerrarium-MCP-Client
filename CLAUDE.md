# CLAUDE.md

面向 Windows x64 的独立 KohakuTerrarium MCP 客户端与便携运行环境（默认本地端口 `8865` / 远端 `18766`，与生产 MCP Bridge 的 `8765` / `18765` 隔离），集成 OpenSSH 反向隧道、VPS 端设备注册与路由分配服务（`server/`）及本机桌面 Studio（`127.0.0.1:8001`）控制面扩展（`control/`），让受信任的远端 AI 客户端通过 MCP 连到本机 KohakuTerrarium。

## 目录地图

- `src/kt_mcp_client/`：客户端主包（Tkinter 界面 `gui.py`、托盘 `tray.py`、配置与 DPAPI 凭据隔离 `config.py`、设备注册与公网只读四步验证 `provisioning.py` / `enrollment.py`、OpenSSH 反向隧道 `ssh_tunnel.py`、受管进程与生命周期编排 `process.py` / `supervisor.py` / `kt_runtime.py`、CLI 入口 `__main__.py` 与便携引导 `portable.py`）。
- `control/`：注入独立 KT 子进程的本机 Studio 控制面扩展（`sitecustomize.py`、`studio_control.py`、`studio_full.py`、`studio_streams.py`、`studio_io.py`、`studio_delegation.py`、`studio_secret_vault.py` 及静态契约 `studio_api_contract.json`）。
- `server/`：独立部署于 Linux VPS 的设备注册（`POST /provision`）、端口分配、Nginx 路由表与 v2 SSH 授权配套服务。
- `scripts/`：便携包与单文件 EXE 构建、WebView2 授权编译、Studio 契约生成及冒烟/验收脚本。
- `tests/`：客户端、服务端及 Studio 扩展测试套件。
- `runtime/`：随包内置的 Windows CPython 运行时（锁定的 Python 与 `kohakuterrarium` 版本见 `requirements-runtime.txt` 与 `scripts/build_portable.py`），**不要修改**。
- `tools/`：随包携带的辅助工具（`openssh/`、`studio-webview/`），被 `.gitignore` 忽略但会进入分发包，**不要修改**。
- `dist/`：构建产物目录（便携 ZIP、单文件 EXE、`.sha256` 及验收报告），被忽略。
- `data/`：首次从仓库运行便携客户端时创建的本机设备档案与运行数据，被忽略。
- `workspace/`：无正式工作区时的回退空目录，被忽略；`.venv/` 为构建用虚拟环境，被忽略。

## 常用命令

> 本节所有命令在本文件编写时均未重新运行。

### 测试与语法检查

- 普通（非 `runtime/`）Python 环境（`README_中文.md` 文档写法）：
  ```bash
  PYTHONPATH=src python -m pytest -q
  python -m compileall -q src server tests
  ```
- 使用仓库内置 `runtime/python.exe`（来自 2026-12-10 的一次实际运行记录，当时用的是已安装客户端自带的同款 Python；用仓库里的 `runtime/python.exe` 没人实际跑过，本文件编写时也未运行）：
  ```bash
  ./runtime/python.exe -X utf8 -m pytest -q -p no:cacheprovider -o pythonpath=.
  ```
  - 原因：`runtime/python314._pth` 将搜索路径固定为 `runtime/` 自身与 `../src` 并屏蔽 `PYTHONPATH` 与当前目录，而部分测试需要 `import server.*` 或 `from tests.helpers import ...`，故需 `-o pythonpath=.`；中文 Windows 默认 GBK 编码会导致个别测试失败，故需 `-X utf8`。

### 构建与启动

- 构建便携包（依赖清单见 `requirements-runtime.txt` 与 `requirements-runtime.lock.txt`）：
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\python.exe -m pip install -r requirements-runtime.lock.txt
  .\.venv\Scripts\python.exe scripts\build_portable.py
  ```
  - 仅重打便携 ZIP（绕过 `._pth` 不含 `scripts/`）：
    ```powershell
    runtime\python.exe -I -X utf8 -c "import sys,runpy; sys.path.insert(0,'scripts'); sys.argv=['scripts/build_portable.py','--zip-only']; runpy.run_path(sys.argv[0],run_name='__main__')"
    ```
- 构建单文件 EXE（依赖见 `requirements-build.txt`，省略 `--output` 默认输出 `dist\KohakuTerrarium-MCP-Client.exe`；若旧便携 ZIP 存在会直接复用，改代码发版前须先重打便携 ZIP）：
  ```powershell
  .\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
  .\.venv\Scripts\python.exe scripts\build_single_exe.py
  ```
- 启动与自检：
  - 图形界面启动：双击 `Start-KT-MCP-Client.vbs`（VBS 受限时用 `Start-KT-MCP-Client.cmd`）。
  - 自检：`Check-KT-MCP-Client.cmd` 或 `./runtime/python.exe -I -X utf8 ./launch.py --check`（会先做本地初始化，缺少配置时会创建 `data/profile.json`、`data/portable-location.json` 和 `workspace/`；不联网、不启动 endpoint，但会写文件）。
  - CLI（每次选一条；正常结果可能包含本机信息，公开前须检查并脱敏）：
    - `./runtime/python.exe -I -X utf8 ./launch.py --status`
    - `./runtime/python.exe -I -X utf8 ./launch.py --start`
    - `./runtime/python.exe -I -X utf8 ./launch.py --stop`
  - 旧入口 `python -m kt_mcp_client` 不负责便携版首次初始化。

## 安全红线

- **MCP 地址即高权限凭据**：完整 MCP URL 永远不要打印、写入文件或提交；`--url` 和 `--provision` 会主动打印完整 MCP URL，禁止随手运行或传播其输出；`--check`、`--status`、`--start`、`--stop` 的正常结果不打印完整 MCP URL/密钥，但可能包含真实路径、域名、SSH 用户名和设备信息，公开前必须逐项检查并脱敏。GUI 和 `--provision` 的成功流程在公网只读验证通过后才显示地址；`--url` 直接读取并打印本机独立 KT 返回的完整 URL，此分支不做公网验证，不能据此判断公网就绪。严禁伪造或从缓存判定就绪。
- **严禁读取或提交设备与服务端敏感数据**：包括 `data/` 下的 `profile.json`、`last-successful-connection.json`、`device-ssh/id_ed25519`、`known_hosts`、`control/studio-auth.json`、`control/studio-secrets.json`，以及 `server/.env`、`server/registry.sqlite3`、`server/routes.map`、`server/backups/`。
- **不要随手从仓库启动客户端**：从仓库默认运行启动入口，包括 `launch.py --check` 和 `Check-KT-MCP-Client.cmd`，都会先做本地初始化；缺少配置时会创建 `data/profile.json`、`data/portable-location.json` 和 `workspace/`。自检不联网、不启动 endpoint，但会写文件，不要随手运行。严禁将用过的 `data/` 复制给其他设备或打入分发包。
- **不要误杀本机已安装客户端**：本机可能正在运行单文件版客户端（数据位于 `%LOCALAPPDATA%\KohakuTerrarium\MCPClientSingle\`），不要停止它；不要按进程名结束 `python`、`pythonw` 或 `ssh`，只停止自己启动的 PID。升级前从旧客户端托盘选择“退出并停止本地 MCP”，等停止成功并退出后再更换文件；点窗口右上角关闭只是隐藏到托盘，`--stop` 也不会关闭已有的 GUI/托盘。
- **公开仓库脱敏规范**：严禁将真实域名、MCP 地址、用户名、本机绝对路径（用户目录一律写 `%LOCALAPPDATA%` 等环境变量）、密钥、设备标识或 git 作者姓名/邮箱写入任何已跟踪文件。
- **文档放置边界**：文档只放仓库根目录，不要放进会被打包进分发包的 7 个目录（`runtime/`、`tools/`、`src/`、`control/`、`server/`、`scripts/`、`tests/`）。

## 协作与 Git 约定

- **语言**：对用户回复使用简体中文；代码、注释及提交信息使用英文。
- **提交信息**：采用英文 Conventional Commits（`<type>: <summary>` 或 `<type>(<scope>): <summary>`，如 `feat`、`fix`、`docs`，小写开头、无句号）。
- **Git 身份与换行**：本机未配置全局 git 身份，提交时须在命令中传入 `git -c user.name=... -c user.email=... commit ...`（不要用 `git config` 修改配置）；仓库 `core.autocrlf` 为 `true`。
- **操作授权**：`git commit` 与 `git push` 均须等用户明确指示后再执行。

## Studio API 工具规矩（修改 `control/` 必读）

- **静态契约锁定**：`control/studio_api_contract.json` 锁定原生 Studio（`127.0.0.1:8001`）的特定版本，不自动适配；更新须显式运行 `scripts/generate_studio_contract.py` 并审阅变更。
- **先 dry-run 再执行**：非 GET 变更必须先调用 `studio_action`，保留默认的 `dry_run: true` 并提供稳定的 `request_id`（8–128 位字母/数字/`.`/`_`/`-`，首字符为字母或数字，禁止包含 secret）；经用户授权后再用同一 `request_id`、相同内容和 `dry_run: false` 执行。
- **幂等与查回执**：超时、断线或丢失回复后，使用 `studio_action_receipt` 按 `request_id` 查询持久变更收据，严禁仅因未收到回复就更换 `request_id` 重发，也不要自动重放终端输入、索引启动或其他变更（同 ID 不同内容会冲突）。
- **连接即触发与凭据引用**：`studio_io` 的 `channel: app_update` 在实际打开连接（`dry_run: false`）时启动原生更新；`studio_memory_build` 在实际执行（`dry_run: false`）时启动索引构建；两者默认预演。敏感参数须使用本地 DPAPI `{"$secret_ref":"..."}`。
