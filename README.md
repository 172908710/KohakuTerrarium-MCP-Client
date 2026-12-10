# KohakuTerrarium MCP Client

Independent Windows MCP client, portable runtime, provisioning service, and
SSH reverse-tunnel tooling. The project keeps the production MCP Bridge and
its `18765` route separate from the independent device route (`18766`).

## Current Status

The independent provisioning service is deployed on the configured VPS and
the registered device has passed public MCP `initialize`, `tools/list`, and a
read-only `tree` call. The production endpoint passed the same checks. The
deployed server sources match `server/app.py`, `server/registry.py`,
`server/service.py`, and `server/requirements.txt` in this repository.

Deployment details and rollback boundaries are documented in
[`server/README.md`](server/README.md) and [`server/DEPLOYED.md`](server/DEPLOYED.md).

## Windows Client

Use the complete portable ZIP and double-click `Start-KT-MCP-Client.vbs`, or
build the single-file launcher with `scripts/build_single_exe.py`. The GUI
keeps the endpoint flow compact: local KT setup, provisioning, SSH tunnel, and
actual public MCP verification before showing an address. Each device must
enter its authorized HTTPS origin and matching verification key; the key is
stored only in the local DPAPI-protected profile.
The origin and masked verification-key fields restore this device's last fully
verified connection; the key is encrypted with Windows DPAPI. Failed attempts
do not overwrite that success record. Older installs fall back to their saved
profile. Cached input never grants endpoint readiness: a fresh full MCP check
is still required before an address is shown. GUI startup allows up to 45 seconds
for tunnel readiness, retrying only transient transport/gateway failures without
re-registering. Each complete four-request MCP verification attempt has up to 15
seconds (within the same 45-second window), so a working but slower proxy/TUN
route is not rejected merely for exceeding eight seconds. Both manual and logon
startup continuously monitor and reconnect SSH when `auto_reconnect` is enabled;
exit cancels waiting and monitoring.
Use the origin's paste button and the verified MCP address's copy button for
clipboard access. Tray exit stops services in a background worker, keeps the
interface responsive, and closes only after shutdown is confirmed.
The startup checkbox, status, and elapsed time are aligned in the upper-right
of the compact window. One GUI instance is allowed per configuration directory;
launching it again brings the existing window forward instead of starting a
second local MCP. Separate configuration directories remain independent.

On a clean computer, first-run initialization discovers that computer's
available drive roots and stores them in its own profile. Existing profiles
are not overwritten. The GUI does not display the local directory list.

Enable `开机自动启动（登录后后台运行）` in the GUI when this device should
resume silently after Windows logon. Closing the window moves the client to the
notification area; choose `退出并停止本地 MCP` from the tray menu to stop the
independent KT process and SSH tunnel. This setting is per Windows user and
does not put credentials in the registry.

See [`README_中文.md`](README_中文.md) for the Chinese guide and
[`README_便携版.md`](README_便携版.md) for the portable distribution guide.

## Local Studio connection

The original compact three-row GUI is unchanged: there is no extra authorization
button or automatic consent window, and no Cookie/token copying is required.
Keep desktop Studio open. The client silently connects to that same Windows
user's existing Studio session through Microsoft's official WebView2 API.

The invisible helper shares only the fixed Studio app-data location, matches
the running browser process and exact Default profile, and requests only the
loopback site's `kt_launch` value. It never navigates, runs JavaScript, enables
debugging, decrypts/copies browser databases, reads Chrome/Edge profiles, or
turns off Studio authentication. WebView2 may maintain its own profile/cache
metadata normally; this is not a raw database workaround.

Credentials are verified with read-only `GET /api/sessions/open` before saving
in `data/control/studio-auth.json` with current-user Windows DPAPI (no plaintext
fallback). While the GUI/tray runs, the client checks every 30 seconds and
refreshes after an authentication rejection. Studio controls include mutations,
so share the MCP URL only with trusted clients. Failed
mutations are never automatically replayed. An explicit opt-out can be retained
in `data/control/studio-auto-auth.json` with `enabled: false`.

The extension reloads the saved credential at each call and shares a single
HTTP/WS snapshot. Requests stay on `127.0.0.1:8001` without redirects or explicit
HTTP/WS proxies. Studio startup/shutdown and authentication policies are not
modified. Missing/unsupported Studio sessions do not affect native file tools;
public MCP readiness alone does not establish Studio access.

## Full Studio API tools and trust boundary

The existing file/command, task, workspace, session and goal tools remain; the
Studio extension adds a catalog-driven API instead of one MCP tool per route.
The packaged registry is pinned to native Studio `2.2.1.dev20261102` (API metadata
version `1.5.0`): **379 business HTTP operations on 326 paths in 16 categories**,
including 199 GET and 180 non-GET operations. The full OpenAPI has 382 operations;
health, readiness and the frontend catch-all are not business API tools. Raw
frontend/UI assets are not included, and newer native versions are not imported
automatically.

The six REST/meta tools are `studio_operations`, `studio_operation_schema`,
`studio_read`, `studio_action`, `studio_action_receipt`, and `studio_secret`.
Discover an exact stable operation ID and inspect its schema before use. Actions
default to dry run; execution needs a stable request ID and creates a durable
receipt. An uncertain outcome must be inspected, not automatically replayed.
Secrets use local current-user DPAPI references, never plaintext chat arguments.
Bounded WebSocket watch, bidirectional chat/UI replies, terminal and memory-build
tools complement REST; local
delegation requires an explicitly registered local configuration and separately
supplied model credentials, never credentials copied from native Studio.
See [STUDIO_API.md](STUDIO_API.md) for tool workflow and limits.

**Treat the full MCP URL as a powerful credential.** A trusted client can use
current-user file/shell access and Studio control, including account and package
management when native permissions allow. This is not OS-administrator elevation
or an authentication bypass. Credential rotation can break other clients;
forgetting local secrets or disabling synchronization does not revoke a native
server session. Schema coverage and mocked mutation tests do not mean every
mutation has been exercised against the live Studio.

## Single-file launch performance

The offline portable ZIP is stored as a Windows data resource, not in
PyInstaller's per-launch extraction archive. On a matching complete cache,
the launcher reads only small version metadata and starts the cached runtime;
it does not extract, copy, or hash the large ZIP again. First install, repair,
and upgrades still verify the full payload SHA-256 before safe extraction,
retain the program-only rollback journal, and never replace `data/` or workspaces.
This optimizes opening the client, not network/MCP readiness. The bootstrap
still briefly uses two EXE processes; that is not two MCP instances. Initial
installation and Windows security scanning can still take longer.

## Source Safety

Runtime binaries, `data/`, credentials, SSH keys, registry databases, route
maps, and rollback backups are intentionally excluded from Git. The live VPS
environment file and provisioning admin token are never stored here.
