# Issue #6125 待定数值登记（架构守卫 B2 口径）

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成"最终值"。

| 常量 | 位置 | 当前值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `_ATTRIBUTION_CACHE_MAX` | `src/domains/runtime/issues_center.py` | 4096（env `GRAPE_ATTRIBUTION_CACHE_MAX` 可覆盖） | `<undecided>` | 进程常驻内存增量 vs 登录名基数峰值的实测；未测前仅作防御性默认值 |
