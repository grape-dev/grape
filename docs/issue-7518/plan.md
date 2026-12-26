# Issue #7518 方案：反馈 → Issue 中文 title/body 落库为 `?`

## 取证结论（先取证后改代码）

逐字节核对三段边界：

1. **user_feedback 落库**：`submit_feedback` / `add_user_feedback` 均以参数化 INSERT，无编码转换；
2. **发往 VCS 的请求体**：`_create_provider_issue` → `translate_inbound`（只换字段名）→
   `repo_manager._req` → `requests.post(json=...)`。实测中文标题/正文在请求对象里逐字符不变
   （JSON 以 `\uXXXX` 转义或原始 UTF-8 传输，两端解码均无损）；
3. **回读**：`grape git-repo issues get` 直接读上游字段。

Python 链路不产生 `0x3F`。能把 CJK **逐字符**换成 `?` 且不影响非文本列的是 MySQL 服端转码：
连接 `utf8mb4` + 表/列为 `latin1` 时，服务端把不可表示字符替换为 `0x3F`。本仓建表
（`src/kernel/mysql_compat.py` 的 SQLite→MySQL 翻译）不显式声明字符集，表字符集继承**建库默认值**；
历史库若非 `utf8mb4`，`user_feedback` 会一直停在 latin1。这解释「title/body 坏、结构字段正常」。

## 根因

表字符集依赖运维建库参数，代码未自证 UTF-8；`user_feedback` 在非 utf8mb4 库上把反馈原文
以 `?` 落库，随后转换器把损坏内容发往 VCS，回读即 `?`，且无任何失败信号。

## 改动

1. `src/kernel/mysql_compat.py`：SQLite DDL 翻译为 MySQL 建表时显式追加
   `ENGINE=InnoDB CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci`（DDL 自带字符集时不覆盖）。
2. `src/domains/mgmt/migrations/feedback_utf8mb4.py`（迁移 202612180001）：
   MySQL 上 `ALTER TABLE user_feedback CONVERT TO CHARACTER SET utf8mb4`，SQLite 空操作，
   `post_check` 断言字符列全为 utf8mb4 才盖章。
3. `src/api/feedback_issue_converter.py`：
   - 出网前校验翻译层未改变 title/body（有损即失败，不发损坏内容）；
   - 建单后回读 title/body 逐字符比对；不一致抛 `FeedbackIssueContentCorrupted`，调用方回写单号
     并把该行标 `conversion_state='integrity_failed'` + ERROR 日志（可见失败、不重复建单、原文留库）。

## 不在范围

历史已写成 `?` 的 Issue 原文恢复（反馈台账侧人工处理）。