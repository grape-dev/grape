# Spec: Issue #4342 — PUT /api/auth/profile 幂等保存返回 500，且未携带 avatar_url 时被默认置空

> 来源：Issue #4342 正文 + Issue Agent Spec 评论（2026-11-25，评级 ready）。

## Objective

修复 `PUT /api/auth/profile` 保存链路的两处缺陷：

- **A. 幂等保存必 500**：昵称/头像与库中一致时 `UPDATE` 影响 0 行（MySQL 同值 UPDATE），`update_profile()` 以 `rowcount > 0` 为成功判据返回 False，路由抛 500「更新失败」。
- **B. 只改昵称即清空头像**：`UpdateProfileBody.avatar_url` 缺省 `""` 且路由无条件下发，请求未携带 `avatar_url` 时把库中头像覆盖为空串（静默数据丢失）。

## Scope

### In Scope

- `src/domains/mgmt/auth/grape_account_db.py::update_profile()`：成功判据改为「SQL 无异常即成功」，`rowcount == 0` 视为幂等成功；真实异常仍 `log.warning` + 返回 False（与无变化可区分）。
- `src/domains/mgmt/routes/grape_auth.py`：`UpdateProfileBody.nickname/avatar_url` 缺省改 `None`（`str | None`）；路由用 `body.model_dump(exclude_unset=True)` 取请求体显式携带的字段，仅显式携带时进 SET。
- 回归单测：① 同值 PUT → 200；② 只传 nickname → `avatar_url` 不变；③ 显式 `avatar_url: ""` → 可清空。

### Out of Scope

- 不改前端 `app.js::saveProfile()`（旧客户端只发 `{nickname}`，后端须自洽兼容）。
- 不改头像上传链路、`grape_accounts` 表结构、`require_no_session_token`，不做历史数据回补。

## Acceptance Criteria

- [ ] `PUT /api/auth/profile {"nickname":"<现值>"}` 返回 200，不再 500。
- [ ] 只传 `nickname` 时库中 `avatar_url` 不变。
- [ ] 显式传 `avatar_url: ""` 时头像被清空且返回 200。
- [ ] `rowcount == 0` 返回成功；真实 SQL 异常仍返回 False 并保留 `Update profile failed:` 日志。
- [ ] 三例回归单测已补，现有相关测试全部通过。

## 关联仓库判定

`GRAPE_LINKED_REPOS` 配置了关联仓 `grape-admin`，但该仓（Java backend + Vite frontend）内不存在 `grape_auth.py` / `grape_account_db.py` / `app.js` 对应链路（`grep auth/profile` 无命中），本需求改动不涉及关联仓，无需在其上建分支/PR。
