# Issue #8037 待决策数值（pending-values）

登记来源：PR #4745 复审——`src/kernel/archive_limits.py` 中模板归档与插件包共用的
条目数上限、重定向跳数上限及模板源压缩包体积上限缺少可举证来源，已登记为
`<undecided>`；定案后回填本表与代码注释，并移除 `<undecided>` 占位。

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成最终值；改值前先补测量。

## 待决策数值

| 环境变量 / 常量 | 位置 | 当前默认值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `TARBALL_MAX_MEMBERS` / `PLUGIN_MAX_PACKAGE_ENTRIES`（常量 `DEFAULT_MAX_ARCHIVE_ENTRIES`） | `src/kernel/archive_limits.py` | `10000` | `<undecided>` | 模板归档与插件包正常解压条目数分布（p95/p99）实测；既有代码无条目数上限常量可沿用 |
| `TARBALL_MAX_REDIRECTS`（常量 `DEFAULT_MAX_REDIRECTS`） | `src/kernel/archive_limits.py` | `5` | `<undecided>` | 模板源下载重定向链长度分布实测；既有代码无重定向上限常量可沿用 |
| `TARBALL_MAX_DOWNLOAD_BYTES` | `src/kernel/archive_limits.py` | `100 × 1024 × 1024`（与解压上限同值） | `<undecided>` | 模板源归档压缩包体积分布（p95/p99）实测；当前沿用既有插件包解压 100MB 口径，压缩包体积未单独测量 |