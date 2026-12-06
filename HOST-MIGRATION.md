# 自动适配服务器地址迁移

## 客户如何更新

1. 在旧客户端托盘菜单中选择“退出并停止本地 MCP”。仅关窗口不会退出。
2. 用新版 `KohakuTerrarium-MCP-Client.exe` 替换原来的程序并打开。
3. 点击“启动并获取地址”；使用开机自启时也会在建立隧道前刷新服务器接入信息。

不需要寻找隐藏目录、编辑 `known_hosts` 或 `profile.json`，也不需要换验证 Key。
程序更新保留这台电脑自己的设备密钥、安装 ID 和用户数据；不要把别的电脑的 `data` 目录复制过来。
同一路径替换 EXE 可沿用原来的自启入口；若移动或改名，需要重新设置自启。

## 修复行为

- 对已自动接入的设备，从受约束的 HTTPS 注册接口重新获取服务器地址和端口。
- 本机 runtime 先产生有效 endpoint 来源证明，再提交登记。登记保留相同设备公钥和安装 ID。
- 比较已保存的 Ed25519 公钥，而非把整行 `地址 + 公钥` 当成身份。只有公钥相同时才自动更新地址、端口和格式。
- 兼容旧文件的换行、UTF-8 BOM、空行和公钥后的注释。
- 公钥变化、无效记录、多个记录、通配符、`@revoked` 或 `@cert-authority` 等情况仍拒绝自动替换。
- 先保护并写入临时文件，再发布新的信任记录；保存配置失败时恢复原信任记录。
- 同一设备配置的登记过程使用操作系统文件锁，避免同时从窗口和命令行启动时互相覆盖信任记录；进程退出后自动释放锁。
- 自动接入设备的静默启动复用正常登记流程，登记或公钥校验失败时不尝试连接缓存的旧 SSH 地址。
- 手工配置 SSH 的用户继续沿用原有启动方式，不自动接管自定义 SSH 配置。

没有关闭 `StrictHostKeyChecking`，没有改为无条件信任新公钥。若运营方确实更换了服务器公钥，仍需管理员核验；本修复只自动处理**同一可信公钥下的地址迁移**。

## 测试与打包

新增 `tests/test_host_pin_migration.py`，覆盖真实公钥生成、地址及端口变化、格式兼容、错误设备、公钥变化、文件写入失败、配置保存回滚，以及静默启动先登记后 SSH 的顺序。测试使用临时目录和模拟注册响应，不接触线上设备、Key 或服务器。

发布时必须先重新生成便携 ZIP，再构建 EXE；单 EXE 构建器会复用已存在的 ZIP：

```text
runtime\python.exe -I -X utf8 -c "import sys,runpy; sys.path.insert(0,'scripts'); sys.argv=['scripts/build_portable.py','--zip-only']; runpy.run_path(sys.argv[0],run_name='__main__')"
<build-python> scripts\build_single_exe.py
runtime\python.exe -I -X utf8 scripts\verify_single_exe.py dist\KohakuTerrarium-MCP-Client.exe --report dist\exe-verification.json
```

便携 runtime 使用隔离的 `._pth`，上述 ZIP 命令显式添加项目 `scripts` 路径，以允许构建脚本导入同目录的辅助模块。

构建环境需安装 `requirements-build.txt` 指定版本的 PyInstaller。便携运行环境和打包环境可以分开，避免向交付包中加入构建工具。
