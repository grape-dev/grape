# Windows Worker 无人值守开机自启（Issue #7690）

适用于需要通过「开机启动、无人登录」保持心跳在线的 Windows Worker 节点（Windows 10/11、
Windows Server；默认脚本执行器为系统自带 Windows PowerShell 5.1）。

## 1. 行为与任务

- 安装/升级末尾默认幂等注册或更新开机触发器计划任务；失败只告警并打印手工修复命令，
  不把已安装成功的 Worker 判为失败。
- 计划任务：
  - 触发器 `AtStartup`，无交互登录也启动；
  - 运行身份为当前安装账户 `S4U`（不保存密码），`RunLevel Limited`；
  - `WorkingDirectory` 为安装目录，动作显式执行 `<安装目录>\start-worker.ps1`；
  - `MultipleInstances IgnoreNew`、`StartWhenAvailable`、无执行时长上限、
    电池供电时允许启动且不因切换电池停止。
- 任务名：默认安装目录（`%USERPROFILE%\grape`）为 `GrapeWorker`；自定义 `-Dir`
  为 `GrapeWorker-<安装目录哈希前 8 字节>`，不同安装目录互不覆盖。
- 启动脚本按安装目录做运行时单实例守卫：在 `<安装目录>\data\logs\worker-instance.lock`
  上持有独占句柄，跨 Windows 会话也能拦住自启与人工登录/手工启动并存的第二个实例；
  重复启动直接退出，并把原因追加到 `<安装目录>\data\logs\worker-boot-events.log`。
- 旧仅登录触发器 `GrapeWorker` 任务按动作脚本路径识别：同一 `start-worker.ps1` 的任务
  会被原位更新（默认目录）或在新任务注册后清理（自定义目录），不遗留双任务。

## 2. 权限要求

- 注册/更新计划任务需要**管理员权限**的 PowerShell，并以**将运行 Worker 的安装账户**
  执行（S4U 身份取当前登录账户，不是 LocalSystem）。
- 安装目录必须是本机受信任、其他标准用户不可写的路径；优先本地磁盘目录
  （如 `C:\grape`、`%USERPROFILE%\grape`），不要放在共享目录或允许其他用户写入的位置。
- 普通用户安装时注册会失败并输出告警与手工修复命令；按第 5 节以管理员 PowerShell 补做即可。

## 3. 无交互桌面限制（S4U）

S4U 任务没有交互式桌面会话，也没有保存的账户密码，因此：

- 依赖桌面/GUI 的能力（界面自动化、截图/屏幕操作、需要弹出交互窗口或人工确认的流程）
  在自启 Worker 中**不可用**；这类能力仍需人工登录会话。
- 不会加载用户网络凭据、映射盘与用户级共享凭据；不要依赖 UNC 共享路径或映射盘上的
  安装目录、运行时文件。
- 不能访问当前账户凭据保护的 EFS 加密文件；需要访问的数据请使用本地未启用 EFS 的路径。
- 不会自动配置 Windows 自动登录或 RDP 会话。

## 4. 日志与退出码排查

| 位置 | 内容 |
|------|------|
| `<安装目录>\data\logs\devops-bot.log` | Worker 运行日志（注册成功显示 `RuntimeAgent registered`） |
| `<安装目录>\data\logs\worker-boot.log` | 启动器日志、崩溃重启记录、停滞看门狗 |
| `<安装目录>\data\logs\worker-boot-events.log` | 重复实例退出原因（单实例守卫事件；daemon 存活期间不撞 boot log 独占句柄） |
| 计划任务上次结果 | `Get-ScheduledTaskInfo -TaskName <任务名> -TaskPath "\"` |

启动器退出码/行为：

- `0`：正常退出（含重复实例被单实例守卫拒绝启动）；重复启动原因写入 `worker-boot-events.log`。
- `1`：Worker 在重启窗口内连续崩溃达到上限（默认 10 次/3600 秒），daemon 停止。
- `42`：凭据被服务端吊销，重启无意义，需要用新凭据重新安装。

常见排查：

- 计划任务注册失败：看安装输出 `Cannot register ...` 原因（多为非管理员），按第 5 节补注册。
- 重启后仍离线：`Get-ScheduledTaskInfo` 看上次结果；查 `worker-boot.log` 是否有
  路径/权限错误或启动器退出码，查 `worker-boot-events.log` 是否有 `Duplicate start ignored`；
  确认任务动作脚本指向当前安装目录。
- 登录后出现两个 Worker：确认入口都使用同一安装目录；`worker-boot-events.log` 应记录重复启动被拒绝；
  同时停用其他登录启动项/旧任务，只保留一个自启来源。

## 5. 已安装节点修复步骤（默认/自定义目录）

在**管理员 PowerShell** 中执行（将 `<安装目录>` 换成实际路径，默认 `%USERPROFILE%\grape`）：

```powershell
# 1) 重新幂等注册/迁移自启任务（会在同一脚本路径上原位更新或清理旧 Logon 任务）
powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create((irm https://<grape主控>/api/runtime/install.ps1))) -RegisterAtStartup -Dir '<安装目录>'"
```

若本机已有下载好的 `install-worker.ps1`，也可直接：

```powershell
.\install-worker.ps1 -RegisterAtStartup -Dir '<安装目录>'
```

```powershell
# 2) 校验任务（默认目录任务名为 GrapeWorker；自定义目录为 GrapeWorker-<哈希>）
Get-ScheduledTask -TaskPath "\" | Where-Object TaskName -like 'GrapeWorker*' |
  Select-Object TaskName, State, @{n='Action';e={$_.Actions[0].Arguments}}
Get-ScheduledTaskInfo -TaskName '<任务名>' -TaskPath "\"

# 3) 重启机器且不登录，在主控 Workers 页确认节点恢复在线；
#    登录后再触发/观察一次启动，确认 worker-boot-events.log 记录重复实例被拒绝且只有一个 Worker 进程。
```

卸载：

```powershell
Unregister-ScheduledTask -TaskName '<任务名>' -TaskPath "\" -Confirm:$false
# 停止本安装目录的 start-worker.ps1 daemon / Worker 进程后再删除安装目录。
```

## 6. 验证与回归

- Windows 用例：`tests/runtime/test_windows_worker_startup.py`（`windows-smoke` CI 执行），
  覆盖真实计划任务注册/S4U 启动/清理、旧任务迁移与单实例守卫。
- 相关回归：`tests/runtime/test_issue_3892_install_worker_register_window.py`。