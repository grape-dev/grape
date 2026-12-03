# Issue #5011 修复方案：/api/settings/sandbox-provider-configs 恒 500

## 1. 需求

`GET /api/settings/sandbox-provider-configs`（`grape settings provider configs`）在库中
存在 Provider 配置时 100% 返回 500（3/3 复现，request_id 每次不同 = 确定性崩溃）。
空表时返回 200 `{"configs": []}`，故线上表现为「有配置即不可用」。

## 2. 根因

`src/domains/mgmt/routes/settings.py::list_provider_configs()`

- `SELECT` 输出 9 列：`id, platform, endpoint, api_key_enc, extra_config, enabled,
  updated_at, runtime_credential_id, provider_uid` → 下标 0..8；
- 响应组装读 `r[9]`（`provider_uid`），越界 → `IndexError: tuple index out of range` → 500。

后加 `provider_uid` 列时 SELECT 补了列，读取处漏改下标（同文件
`list_sandbox_providers()` 取列正确，未受影响）。另：旧库（迁移前启动）物理缺列时，
SELECT 直接引用 `p.provider_uid` 会变成 `no such column`（MySQL 1146），与注释声明的
「迁移前启动的响应不塌」口径不符。

## 3. 方案

| 点 | 改法 | 理由 |
|----|------|------|
| 下标漂移 | 用 `cursor.description` 列名 → `dict(zip(cols, row))` 映射取值 | 后续再加列不再漂移（spec 优先项） |
| 旧库缺列 | `src.kernel.ddl_safety.table_columns()` 探列；缺 `provider_uid` 时 SELECT 用 `'' AS provider_uid` | 降级空串而非 1146，输出列名恒定 |
| 对外语义 | `provider` 仍取 `platform` 列 | 已删 `provider` 列，`provider == platform` 契约不变 |

`table_columns` 是仓库探列单一入口（SQLite PRAGMA / mysql_compat 翻译 / 裸 MySQL 回退
information_schema），mgmt 域经 kernel 引用，无新增跨域依赖。

## 4. 影响面

- `src/domains/mgmt/routes/settings.py::list_provider_configs()`（唯一改动点）；
- 新增 `tests/mgmt/test_issue_5011_provider_configs.py`（3 例：9 列正常、缺列降级、
  端点级 HTTP 200）；
- `.github/workflows/lint.yml` 注册该套件，避免「只跑本地」；
- 响应字段集合与顺序不变（`id/provider/name/endpoint/api_key/extra_config/enabled/
  updated_at/runtime_credential_id/provider_uid`），前端与 CLI 消费方零改动。

## 5. 验证

```bash
python3 -m pytest -q tests/mgmt/test_issue_5011_provider_configs.py \
                    tests/api/test_provider_uid_column.py \
                    tests/api/test_openapi.py \
                    tests/runtime/test_provider_cross_domain_reads.py
make lint
python3 scripts/check-arch.py
```

差分验证：把 `settings.py` 回退到修复前，新增 3 例全红（含缺列用例因 `no such column`
失败）；恢复修复后 3 例全绿。
