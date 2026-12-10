# Issue #5993 方案设计

## A 档能力位
- `capabilities.supports(provider, capability)` 通过 `create_provider` 解析适配器，
  读取适配器类上的 `supports_fetch_archive` / `supports_permission_probe`。
- 调用方只问能力：`can_fetch_archive()` / `can_probe_permission()` / `fetch_archive()`。
- 适配器 `fetch_archive` 复用来源校验已有的 GitCode 双读、GitHub head+zipball 逻辑，
  避免第二套网络实现；gitee/gitlab 返回 `{"ok": False, "unsupported": True}`。

## B 档基线收敛
- 守卫只扫调用方（排除 `*/vcs/` 与测试），识别 provider membership / equality /
  dialect equality 三类二元分支。
- 基线以「文件|规则|命中行文本」为键，行号漂移不误报；新增命中失败并报 `file:line`；
  已删除的命中留在基线也失败（强制删条目，计数只减不增）。
- 本次首批收敛 7 处：来源校验白名单、权限探针白名单、默认分支、token 登录状态。

## C 档机检
- 改动规模：新增文件 > 400 行或总改动 > 800 行失败。
- 指标可采集：diff 新增 `Counter("name")` 必须在 `collect*` 函数体内出现。
- 密钥：SQL `INSERT ... VALUES` / `UPDATE ... SET` 中 token/secret 列绑定非占位字面量，
  默认告警，`--enforce-sql-secrets` 后阻断。

## D 档场景
- 场景 416 = 「用户管理域专用开发流水线」，`work_branch=arch-weekly-11-yaw`。
- coding 节点 `implementation` → `coding-cli-1`；qa 节点 `qa` → `qa-cli`。
- 当前会话 token 无场景写权限，配置动作由场景管理员按文档执行。
