# 场景 416 换绑清单（平台配置）

- 场景：`2055a66f-63d4-4ef6-b1ce-ab63f7078745` / 「用户管理域专用开发流水线」
- 基线分支：`arch-weekly-11-yaw`（保持不变）
- 变更：
  - coding 节点：`implementation` → `coding-cli-1`
  - qa 节点：`qa` → `qa-cli`
- 执行方式：场景管理员在「场景 → 用户管理域专用开发流水线 → 节点」中修改并保存；
  Issue #5993 的会话 token 为任务级凭据，无权写场景配置。
- 验收：新触发单 Step 0.5/4.5 出现 `coding-cli-1`，QA Step A0c 出现 `qa-cli`。
