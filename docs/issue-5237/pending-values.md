# Issue #5237 待决策数值（pending-values）

落地来源：平台架构报告 B2-1（迁移回填批大小无源默认值）。
登记规则：每条记录取值位置（文件:行）、当前状态、定案所需证据、影响面；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_BACKFILL_BATCH_SIZE`（`src/domains/runtime/migrations/credential_multi_repo_bindings.py`，
  定义处，env `GRAPE_CREDENTIAL_REPO_BACKFILL_BATCH` 可覆盖）：
  <undecided: 需要存量 `scope='repo'` 凭据候选行数、单批回填的内存占用与
  runtime owner 锁持有/提交时长实测>。
  当前状态：未配置 env 时为 `None`——一次性处理全部候选，不预设固定行数；显式设置
  env 才分批（每批一次加锁 + 一次提交）。
  影响面：迁移 `202612100001` 的启动期回填——批越大会拉长 runtime owner 锁内单次
  写入与提交，批越小则提交次数与锁切换更多；不设固定默认值避免把未测量数字当作
  运行时默认。定案后本条改为定案记录，代码注释同步移除 `<undecided: …>` 占位。