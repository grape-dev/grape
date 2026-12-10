# Issue #6523 — Soul 节点自动物化职责 CLI 命令卡

## 目标

soul-only 场景节点没有技能包 `references/`，agent 缺少 `grape` CLI 工具链知识，查任务、回贴评论、`grape tasks complete` 收尾只能靠 prompt 里一两句输出契约，实操容易翻车。本需求让 soul-only 节点按需读取本职责 CLI 命令全集，同时不无端扩大 prompt 上下文。

## 范围

### In
- 六个职责（vod/issue/coding/qa/sre/chat）各一份 `assets/cli-reference/cli-reference-{agent_type}.md`：从该域官方技能的 `references/grape-cli-reference.md` 合并去重命令面 + 认证/安装头部 + 通用平台闭环命令。
- 生成脚本 `scripts/build-cli-reference-cards.py`：从同步后的技能树重建六份资产，输出确定、可 `--check` 校验。
- 仅 soul-only 任务（skill 空 + `GRAPE_SOUL_NODE=1` / `evt._soul` 非空）物化到 `DEVOPS_SKILLS_DIR/_cli-reference/`，并在 prompt 追加一行指针。
- worker 物化链 `agent._materialize_worker_skill` 与 direct 物化链 `event_pipeline._materialize_direct_workdir` 均覆盖。
- 缺资产降级不阻断，日志留痕 `cli_reference_card_missing`。

### Out
- 不在 prompt 内联命令卡。
- 不改各技能自带 `grape-cli-reference.md`，不做技能卡收敛。
- 不动 Soul 校验、20000 字符上限、Soul 段格式与老场景行为。
- 不新增第三方依赖、不做 DB 迁移。

## 关键约束

- 资产由 `scripts/sync_skills.sh` 同步后的 `.grape/skills/<role>/**/references/grape-cli-reference.md` 生成；缺某域命令卡时生成脚本给出告警，不改写已有资产内容以外的东西。
- 物化 helper 只接受六个合法职责名，防路径穿越；原子写（tmp + `os.replace`），重复内容不重写（幂等）。
- 指针内容 = 一行绝对路径 + 一行「按需 read / 认证见文件头」，不复制命令正文。

## 验收

- AC1：soul-only 后沙箱存在 `_cli-reference/cli-reference-{agent_type}.md`，prompt 恰一行指针且指向可读路径。
- AC2：skill 节点零卡零指针。
- AC3：老场景（无 Soul）prompt 与沙箱行为不变。
- AC4：缺资产时不物化、无指针、日志含 `cli_reference_card_missing`。
- AC5：实跑 soul-only 依赖 #5999 Soul 派发链（见 plan 的依赖说明）。
- AC6：生成脚本幂等，`--check` 与入库资产一致。