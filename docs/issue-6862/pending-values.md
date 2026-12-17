# Issue #6862 待决策数值（pending-values）

登记来源：Issue #7246 架构守护 B2（`skill_materialize.py` 的等待预算上界未命中数值五源）。
定案后保留本节记录，并同步更新代码注释、移除 `<undecided: …>` 占位。

## 待决策数值

- `_VERIFY_WAIT_MAX = 30.0`（`src/domains/runtime/engine/skill_materialize.py` 定义处）：
  `GRAPE_SKILL_VERIFY_WAIT_SEC` 的误配保护上界，约束执行前校验的等待预算。默认真实
  预算 `_VERIFY_WAIT_DEFAULT = 3.0` 有 #6862 实测支撑；上界 30s 本身未经实测。
  <undecided: 需要最长物化耗时（OBS 拉取 / copytree / 原子改名）的 p99 分布，才能判断
  30s 是否覆盖长尾并收敛为实测值；在拿到分布前保留该误配上界，不作为默认可达预算>。

## 已定案数值（登记备查）

- `_VERIFY_WAIT_DEFAULT = 3.0`：取自 #6862 同日三节点复发单实测，窗口内 copytree/OBS
  拉取均在 3s 内收敛（见 `runbook-skill-materialize-timing.md` 判定时机一节）。
- `_VERIFY_BACKOFF_DEFAULT = 0.2` / `_VERIFY_BACKOFF_CAP = 0.5`：来自 #6862 runbook
  的判定时机要求（0.2s 起、逐轮倍增到 0.5s）；本机 aarch64/ext4 双线程实测 rename
  可见性 p50=0.031ms / p95=0.048ms / max=0.135ms，百毫秒级退避为保守值。