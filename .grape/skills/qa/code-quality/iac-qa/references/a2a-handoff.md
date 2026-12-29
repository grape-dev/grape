# A2A 交办 SRE Agent（QA Agent 用）

## 触发时机

QA 审查通过后，**自动合并 PR**，合并成功后 **必须** A2A 交办 SRE Agent 执行部署。

### 触发步骤（按顺序执行）

1. QA 审查结论为 ✅ LGTM（无 P0/P1 阻塞项）
2. QA 通过 grape CLI 自动合并 PR：`grape git-repo pulls merge --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out`（命令见 iac-qa-runbook Step 5）
3. **交办前置守卫**（缺一不派发）：`grape scenes detail --scene_id "$GRAPE_SCENE_ID" --repo "$REPO_FULL_NAME" --issue_number "$ISSUE_NUMBER" --json-out` 断言 sre 节点存在且 `resolvable≠false` + `scope_check.ok≠false`（404 先补 `--repo` 重试一次；无法判定则不发起 A2A）——完整命令见 iac-qa-runbook Step 5
4. PR 合并确认后，通过 A2A 交办 SRE Agent

### 不触发的情况

- 审查结论为 Request Changes（有 P0/P1 未修复）→ A2A 回 Coding Agent 修复
- PR 合并失败（如冲突、权限不足）→ 在 PR 评论告知「PR 合并失败：<原因>，请人工处理」，不提前交办 SRE

⚠️ **不可只在报告中「建议」维护者交办 SRE**——必须自己发起 A2A 调用。

## A2A 示例

```bash
# 一律用 grape a2a handoff（禁 curl 直连——命令见 iac-qa-runbook Step 5）：
grape a2a handoff --json '{"agent":"sre","payload":{"repository":"'"$ACCOUNT/$REPO_NAME"'","account":"'"$ACCOUNT"'","issue_number":"'"$ISSUE_NUMBER"'","pr_number":0,"context":"PR #'"$PR_NUMBER"' 已合并，审查通过，执行部署"}}'
# pr_number 固定 0，PR 编号只写进 context——非空 pr_number 实测触发平台 KeyError('payload')（DispatchError），SRE 无法接单
```

## 成功判定

⚠️ **回执 `ok` 仅为受理，不等同派发成功**（平台存在「假成功回执」：`a2a handoff` 返回 `"status":"ok"`，派发事件实为 failed）。真实态一律以 `a2a status` + `events detail --seq` 为准：

- 回执 `"status":"ok"`（`"seq"` 非零同样只记**受理**）→ 仍须复核真实态：`grape a2a status --repository "$REPO_FULL_NAME" --issue_number "$ISSUE_NUMBER" --json-out` 取对应 SRE 事件的 `seq`，再 `grape events detail --seq {seq} --json-out`；事件 `status ∈ {running, queued, completed}` 且已有产出 → 交办成功，SRE 任务已入队
- 事件 `failed` 且 `failure_info.error_type=DispatchError`（文案含 `prompt 构建异常 'payload'`）→ 先查 payload `pr_number` 是否非空，改 `0` 后重投；同幂等键重投复用失败记录，须带 `force=true` 或换新 `idempotency_key`，**不重复盲派发**
- 回执 `"seq":0` 或 `"skipped":"sre_subscribed"` → SRE 配置了 subscribe_events 去重——**平台侧清空订阅后重发**（QA 不处理配置，评论告知平台侧即可）
- 回执 `"status":"error"` 或无响应 → 参考失败降级

## 失败降级

A2A 调用失败时（网络错误/超时/取不到事件 `seq`/复核真实态 `failed`）：

1. 重试 3 次，间隔 5 秒
2. 仍失败则在 Issue 评论告知「A2A 交办 SRE Agent 失败，请手动触发部署」
3. 最终输出 `next_step` 填合法枚举值 **`reply_comment`**（人工待决不占 A2A 信号），并在 `conclusion` / 评论正文写明「需人工介入：SRE Agent 未自动接手，部署未执行」——`next_step` 只放枚举值，不放说明文字

## 注意事项

- `repository` 字段传 `owner/repo` 全称（如 `gcw_3FZApeLT/tf-infra`），不能传裸仓库名；`account` 字段传**属主**（owner，如 `gcw_3FZApeLT`，**不带 `/repo`**）——二者必填，严禁把 account 填成 owner/repo
- `context` 应包含 QA 审查结论摘要 + 部署所需的注意事项（凭证、state 桶等）
- A2A 成功后 issue_state 会从 qa 推进到 sre，SRE Agent 接管部署流程
