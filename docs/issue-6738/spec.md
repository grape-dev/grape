# Spec: Issue #6738 — 云沙箱 opencode wrapper 的 prompt 改走 stdin

> 来源：Issue 评论中的 Issue Agent Spec v2（评级 ready）；本文件为开发侧存档，验收以 Issue 评论 Spec 为准。

## 目标
云沙箱 opencode wrapper 不再把 prompt 作为 `opencode run` 的位置参数，避免 prompt 以 `-` 开头（如 Markdown 列表）时被 CLI 当作选项解析、打印 usage 后 exit=1。主路径与 session-not-found retry 路径同一策略。

## 现状（根因）
`opencode_wrapper.py` 把 prompt 追加到 `opencode run --format json --dangerously-skip-permissions` argv 尾部。以 `-` 开头的 prompt 被 opencode 当作未知选项，任务在 1.7s 内以 exit=1 结束（seq=233991 / t_3bbcae487b65）。

## 成功标准
- 同复现路径（cubesandbox / 88-sandbox）下以 `-` 开头的 prompt 正常进入执行，不再出现 usage error / exit=1。
- retry 分支同样不把 prompt 裸拼 argv。
- 普通 prompt 与带 session 的两条路径行为不变，现有测试通过。

## 范围
- In：`src/domains/runtime/agents/sandbox/wrappers/opencode_wrapper.py` 主路径与 retry 路径；`_ndjson_common.run_once` 的 stdin 投递能力；回归测试。
- Out：沙箱建箱/物化链路、其他 provider、其他引擎；`src/domains/runtime/engine/opencode.py`（已 `prompt_via_stdin=True`）仅作对齐参考。