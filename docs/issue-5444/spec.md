# Issue #5444 需求规格（Chat 新建对话未新开独立会话）

## 背景与现状
Chat 页面点击「新建对话」只清空当前窗口，侧栏始终只有一个会话项，新旧历史混在一起。

根因链（生产 MySQL 成立，SQLite 不复现）：
1. `src/api/db_setup.py` 的 `idx_chat_conv_repo_issue` 是带 `WHERE issue_number > 0 AND repo_key != '' AND conv_type = 'task'` 的部分唯一索引。
2. `src/kernel/mysql_compat.py` 在 MySQL 端丢弃 WHERE，降级成全列唯一索引，general 会话被一并约束。
3. 同 user+repo 建第二条 general 会话撞 1062；`create_conversation` 把 1062 当 get-or-create 兜底，复用旧 conversation_id。
4. `POST /chat/conversations` 返回旧 id，前端 `newConversation()` 仅清空消息展示。

## 目标
同一 user+repo 连续新建对话返回不同 conversation_id；侧栏多会话可切换且历史隔离；刷新后映射不串档；任务会话防重不退化。

## 范围
- MySQL 端部分唯一索引语义修正（生成列等价实现）。
- 存量库迁移与回滚脚本。
- `create_conversation` general 恒新建、1062 兜底限任务会话。
- 前端新建/切换/刷新回归（源码级测试锁定现有正确行为）。

Out of scope：会话删除/重命名、IM 渠道会话幂等逻辑、通用索引框架重构。

## 验收标准
- [ ] MySQL 实测：同 user+repo 连续两次新建得到两个不同 conversation_id。
- [ ] 侧栏出现两个独立会话项，可切换，切换只显示本会话历史。
- [ ] 刷新后各会话与历史独立映射。
- [ ] `conv_type='task'` 且 `issue_number>0` 的同 key 二次创建仍复用同一会话。
- [ ] 迁移幂等；回滚可用且文档写明「先清理重复 general 行」前置条件。
- [ ] 新增测试覆盖 DDL 翻译与 create_conversation 语义，现有测试全绿。

## 风险
| 风险 | 缓解 |
|------|------|
| MySQL < 5.7 不支持生成列 | 发布前确认版本；必要时退回哨兵常量列方案 |
| 生成列长度/字符集 | VARCHAR(768)，utf8mb4 下唯一键 3072 字节上限内 |
| 存量重复 general 行导致回滚失败 | 回滚前检测并拒绝，文档给出清理 SQL |
| SQLite 不复现 | DDL 翻译单测 + MySQL 门禁用例双保险 |