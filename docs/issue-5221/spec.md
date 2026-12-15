# Issue #5221：场景自定义环境变量仓库绑定使用说明

> 本文是 Issue #5221 的 Scope 3 交付物：场景高级选项 `custom_fields` 的 `bind_repo`
> 使用口径，以及「判据仓不可定位时」的 report-only 降级语义。

## 1. 变量绑定所属仓库（bind_repo）

场景高级选项 `custom_fields` 的每一项支持可选字段 `bind_repo`，声明该变量所属仓库：

```json
{
  "custom_fields": [
    {"name": "BLOG_HOST", "value": "http://blog", "bind_repo": "org/fork"},
    {"name": "BLOG_TOKEN", "value": "***", "is_secret": true, "bind_repo": "org/fork"}
  ]
}
```

- 取值格式：`owner/repo`（大小写不敏感、容忍首尾斜杠与空白）。非法值在校验阶段
  返回 400（`bind_repo_error`），`normalize_bind_repo` 归一化后存库。
- 省略 `bind_repo` = 不绑定，保持既有「name/value 直接注入」行为（向后兼容）。

## 2. 注入产出

绑定字段在任务 env 注入阶段（`_inject_scene_env`）产生：

| 环境变量 | 语义 |
|---|---|
| `<NAME>` | 原变量值（既有行为） |
| `<NAME>_REPO` | 伴生变量，值为绑定仓库 `owner/repo`（仅当未与平台保留键冲突） |
| `GRAPE_SCENE_REPO_BINDINGS` | 全部绑定项 JSON：`{name: {repo, branch}}` |
| `GRAPE_LINKED_REPO_TOKENS` | 绑定仓 bot token 合并进既有 token map（`{repo_key: token}`） |

token 解析失败或无 token 的仓不入 map，且不会阻断注入。

## 3. 一致性信号与 report-only 降级

- **一致性校验**：注入侧与工位准备侧都校验「`bind_repo` vs 任务仓 origin」
  （大小写不敏感）。不一致时：
  - 注入侧置 `GRAPE_SCENE_REPO_BINDING_MISMATCH=1`；
  - 工位准备侧 `scene_repo_binding_status` 返回结构化
    `{ok, origin, bound, mismatches}`，调用方输出 WARNING（detail 为完整 JSON）。
- **空 origin 守卫**：若 origin 无法取证（工作区 origin 不可定位、返回空串），
  **不制造假 mismatch**：交互语义为 `ok=True`、`mismatches=[]`，不置任何
  mismatch 标志。避免「所有绑定仓都被误判 mismatch」的假信号。
- **report-only（不阻断）**：一致性不一致或 origin 不可定位时，仅输出显式信号，
  **不阻断任务、不 fail-closed**；降级处理交由技能消费侧（本 Issue Out of Scope）
  决定（如按信号切换判据仓或提示人工确认）。

## 4. 全链路透传

保存（`save_advanced_options`）/读取（`get_advanced_options`）/按需取回
（reveal）/preset 声明（`preset_custom_fields`）均透传 `bind_repo`：
preset 字段在更新请求省略 `bind_repo` 时，从库内声明回填，不静默丢绑定。