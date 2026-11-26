# Plan: Issue #4342

## 技术方案

1. **DB 层**（`src/domains/mgmt/auth/grape_account_db.py::update_profile`）：
   - 保留「非 None 才进 SET」的拼装逻辑。
   - `try` 内 `execute + commit` 后直接 `return True`（同值 UPDATE 0 行仍成功 = 幂等）。
   - `except` 分支保持 `log.warning("Update profile failed: ...") + return False`（异常与无变化可区分）。
2. **路由层**（`src/domains/mgmt/routes/grape_auth.py`）：
   - `UpdateProfileBody.nickname: str | None = None`、`avatar_url: str | None = None`。
   - 路由以 `body.model_dump(exclude_unset=True)` 取显式携带字段，`fields.get(...)` 下发；缺省字段不下发、不覆盖。
   - 语义：`None` = 未提供不更新；显式 `""` = 写入空串（允许清空）。
3. **测试**（`tests/mgmt/test_issue_4342_profile_idempotent_save.py`）：
   - DB 层：0 行更新返回 True（非存在 id 幂等成功）；SQL 异常返回 False。
   - 路由层（真实 TestClient + JWT，不 monkeypatch 鉴权）：同值昵称 PUT → 200；只传 nickname → avatar_url 不变；显式 `avatar_url: ""` → 清空成功；空 body → 200 no-op。

## 任务拆解（task.md 展开）

| # | 任务 | 验证 |
|---|------|------|
| T1 | 编写回归单测（RED：现状 500 / 头像被清空） | pytest 先失败 |
| T2 | 修复 `update_profile()` 成功判据 | DB 层用例转绿 |
| T3 | 修复 `UpdateProfileBody` 缺省语义 + 路由按显式字段下发 | 路由三例转绿 |
| T4 | 全量相关测试回归 + lint | pytest/make lint 通过 |
| T5 | 自审查（5 轴 + 开源前置增量检查）→ push → PR（base=`arch-weekly-11-ljt`）→ 评论 → A2A QA | PR 创建成功 |

## 风险

- pydantic `exclude_unset` 行为：pydantic v2（2.14.1）稳定支持，单测直接构造两种请求体验证。
- 误吞真实异常：仅 try 成功路径返回 True，except 保留 log + False，单测覆盖异常分支。
- 关联仓 grape-admin 无涉及链路代码，不需要改动。
