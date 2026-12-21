# Plan: Issue #6841 — opencode V1/V2 配置读取自适应

> 基线 `dev-zj`，开发分支 `feat/issue-6841`。改动集中在 `src/domains/runtime/engine/engine_model.py` 的读取层，`provider_check` 及以上调用方契约不变。

## 1. provider 块选择（`read_opencode_model_config`）

```python
providers_cfg = cfg.get("providers")          # V2
if not isinstance(providers_cfg, dict) or not providers_cfg:
    providers_cfg = cfg.get("provider")       # V1 回退
```

后续 `provider_ids` / `declared_provider` / models 归一 / `targets[0]` 排序全部沿用现有逻辑——它们只依赖 `providers` 这个 dict，与版本无关。

`targets[0]` 排序不变：default 模型所在网关排首位，探活最小调用固定打 `targets[0]`。

## 2. 网关字段读取（per provider）

| 字段 | V2 | V1 |
|------|----|----|
| baseURL | `providers.<id>.settings.baseURL` | `providers.<id>.options.baseURL` |
| apiKey | `providers.<id>.settings.apiKey` | `providers.<id>.options.apiKey` |

读法：`settings` 优先，`options` 回退；`baseURL`/`base_url`、`apiKey`/`api_key` 两种写法都认（沿用现有别名口径）。

## 3. `{file:path}` 解析（`_resolve_opencode_key`）

- 新增 `_OPENCODE_FILE_REF = ^\{file:([^}]+)\}$`。
- 路径：`~` 展开；相对路径按**配置文件所在目录**解析（opencode 自身规则）。
- 内容：整文件读取后 `strip()` 作密钥。
- 失败（不存在/无权限/解码失败）：`warnings` 追加一条含路径与原因的诊断，返回空串——预检继续，不抛错。与 opencode 把缺失文件替换为空串的语义一致，差异只在留一条可诊断告警。

参数新增 `config_dir` / `warnings`（可选，保持既有两参调用可用）。

## 4. 测试

`tests/runtime/test_issue_6841_engine_model_opencode_v2.py`
- V2 `providers` + `settings` → default 模型裸 id、`targets[0]` 网关与 key；`provider_check ok=True`。
- V2 `{file:...}` 绝对路径与相对路径解析、内容去空白；文件缺失 → warning 且不抛错。
- V2 多 provider 时 default 所在网关排 `targets[0]`。
- V1 回退：只有 `provider` 时读取行为不变；`providers` 与 `provider` 并存时 V2 优先。