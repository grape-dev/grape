# Issue #5211 方案设计

> 需求文档复用 Issue #5211 已发布的 Spec（评论 id 205710258），本文件只记录实现方案与验证口径。

## 1. 问题定位

`src/domains/runtime/issue_cancel.py::cancel_issue_core` 把归属校验并入了存在性 SQL：

```python
_sql = "SELECT status, repo_key, issue_number FROM issue WHERE id=?"
if user_id is not None:
    _sql += " AND (user_id=? OR user_id=0)"
```

非本人取消时查得 0 行 → 直接抛 404「需求不存在」，把「无权限」表达成「记录不存在」。
同一 Issue 走 `PUT /api/issues/{issue_id}/status`（`routes/issues.py::change_issue_status`）
则是先 `WHERE id=?` 判存（0 行 → 404），再独立判归属（→ 403「无权操作该需求」），两条链路口径分叉。

## 2. 改法

`cancel_issue_core` 内拆成两段，单次查询把 `user_id` 一并取回：

1. `SELECT user_id, status, repo_key, issue_number FROM issue WHERE id=?` —— 全局主键判存；
2. 判存失败 → 404「需求不存在」（语义不变）；
3. 判存成功且 `user_id` 非空 → 归属校验（`str(row.user_id) in (str(user_id), "0")`，
   `"0"` 保留系统卡「任何用户可取消」的原语义）；非本人 → 403
   `{"code": 403, "message": "无权操作该需求：仅需求本人可取消"}`；
4. `user_id=None`（组织下派取消，调用方已完成鉴权）→ 跳过第 3 步，只做判存。

错误体结构与 `status` 一致（`{"code", "message"}`），文案前缀同为「无权操作该需求」，
并补上缺失权限说明「仅需求本人可取消」。

`str()` 归一化沿用 `change_issue_status` 的 D105 口径：JWT 的 `user["id"]` 是 str，
MySQL 行返回 int，直接 `==` 会误判本人为他人。

## 3. 影响面

| 调用方 | 传参 | 行为变化 |
|--------|------|---------|
| `POST /api/issues/{issue_id}/cancel`（`routes/issues.py`） | `user_id=user["id"]` | 他人 Issue：404 → 403（本次修复）；不存在：仍 404；本人：不变 |
| `mgmt/org_dispatch.py`（三处下派取消） | `user_id=None` | 不变（判存仍走全局主键，本来就无 user 过滤） |
| `runtime/public.cancel_issue_core` 包装 | 透传 | 不变 |

未纳入本次范围：`POST /api/issues/{issue_id}/resume` 仍是「归属并入存在性 SQL」的写法，
同类口径问题待单独 Issue 处理（避免本次扩大改动面）。

## 4. 测试口径（契约测试）

新增 `tests/contracts/test_issue_5211_cancel_authz_contract.py`：

| 用例 | 断言 |
|------|------|
| 他人 Issue 取消 | 403（非 404），`detail.code == 403`，message 含「无权操作该需求」「仅需求本人可取消」 |
| 不存在 issue_id 取消 | 404，message「需求不存在」 |
| 本人取消 | 200 + `status == "cancelled"`，DB 行落 `cancelled`/`user_cancelled` |
| 重复取消 | 200 + `already_cancelled is True`（幂等不变） |
| 系统卡（user_id=0） | 非 0 号用户仍可取消（原语义不回退） |
| 下派路径 `user_id=None` | 他人 Issue 也放行（调用方已鉴权，不新增归属校验） |
| 两接口口径一致 | 同一他人 Issue：cancel 与 `PUT status` 均 403；同一不存在 id：均 404 |
| 静态契约 | `src/api/frontend/shell/openapi.json` 的 `issues_cancel` 描述声明 403/404 语义；`help/api/11-issues.md` cancel 端点块写明 403 = 无权限、404 = 不存在 |

## 5. 风险

| 风险 | 缓解 |
|------|------|
| 判存改走全局主键后，他人可探知 Issue 是否存在 | 接口本就 user_only（JWT/`grape_`），且 id 为自增主键；403 文案不泄露 owner 身份，仅说明「仅需求本人可取消」 |
| 拆分后正常取消路径行为漂移 | 归属与判存同在一次查询/同一把 `db_lock` 内完成，本人路径 SQL 写回逻辑零改动 |
| 组织下派路径被误加归属校验 | 用例 6 直接以 `user_id=None` 断言跨用户放行 |