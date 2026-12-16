# Spec — Issue #6660：chat_conversations 索引形态健康检查 + general 撞键可观测与幂等恢复

## 目标

生产 `POST /api/chat/conversations` 连续 500 的根因是：生产库 `chat_conversations` 上仍是
旧的四列全列唯一索引（`scripts/migrations/010_chat_conv_partial_unique_mysql.py` 未执行），
同一 `(user_id, repo_key)` 只能存在一条 general 会话，第二条即撞 1062，`create_conversation`
把它抛成 `ConversationDuplicateUnresolved`，接口裸 500。

本 Issue 的代码侧范围是 B/C 两项（A「生产执行迁移 010」是独立运维变更窗口，不改码）：

- **B** 让「库上索引形态与代码预期不一致」在启动/巡检时被主动发现并显式告警，
  而不是等业务 500 才暴露；
- **C** 让 general 会话撞唯一键时可观测（结构化事件 + 指标），并提供有界幂等恢复路径
  （重试 1 次生成新 cid；仍撞键返回结构化可恢复错误而非裸 500）。

## 验收口径

1. 人为构造旧四列全列唯一索引形态时，健康检查判定不健康并输出显式告警事件
   （日志 ERROR + `/metrics` 计数），不抛异常、不阻断启动；
2. 索引为生成列 `conv_dedupe_key` 唯一索引时判定健康；
3. SQLite 后端跳过检查（部分索引本就正确），判定为 `skipped`；
4. general 会话撞 1062：输出一次结构化事件 + 指标，重试 1 次（新 cid），仍失败返回
   结构化可恢复错误（`code`/`retryable`），路由不再裸 500；
5. 现有 `tests/runtime/test_issue_5444_general_conversation_new_id.py` 语义不回退：
   general 撞键绝不静默复用旧 id，task 会话仍 get-or-create。