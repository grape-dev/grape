# A14: runtime 单源取代 Issue #3527 读桥/写跟随语义

## 裁决

> Owner 裁定：确认修法 (a)。历史 mgmt 落点本身是 bug 产物
> （当时误在 mgmt 建表），非合法数据落点，随修法 (a) 一并退役，不保留读桥。

PR !2367 QA 架构守护 3.0 复审（A14，BLOCKED）指出：A11 整改把 kill 写路径收敛为
runtime 单源后，route 层 #3527 读桥（runtime 表 1146 回退历史 mgmt）产生
「读 mgmt、写 runtime」的不一致窗口，且 `tests/runtime/test_3527_sandbox_table_ownership.py`
3 条用例（写跟随读命中域）在 head 确定性失败。本 PR 选择 QA 给出的修法 (a)：
**正式取代 #3527 语义**，读桥一并收敛为 runtime 单源。

## 取代理由（#3527 迁移期已结束）

1. **runtime 域建表完成**：多库拓扑（runtime/mgmt/insight 独立库）下
   `grape_t_cloud_sandboxes` 由 runtime 域建表，`configs/table_ownership.json`
   已登记 owner=runtime；`src/api/db_setup.py::_SANDBOX_CONTROL_TABLES` 摘除
   第三份建表定义（#3527 防线 1）。
2. **E2E 实证**（PR !2367 某环境 live MySQL 验证，近期窗口）：多库拓扑
   真实游标链路下，台账读/写全部命中 runtime 域；`reconcile_stale_cloud_sandboxes`
   真实 UPDATE 只落 runtime；吊销门禁活性计数（`cloud_sandboxes_active_count`）
   在 runtime 域正确计数（=1 实测）。历史 mgmt 落点未再出现新写入。
3. **一致性**：保留读桥必然保留「读命中 mgmt、写只认 runtime」的契约漂移
   （kill 在读桥命中时 500）；判据层（吊销门禁/流控/清扫）已经 runtime 单源
   （A11），route 读桥是最后一处双域读，收敛后口径全仓统一。

## 变更面

- `src/domains/runtime/routes/runtime.py`：`_fetch_across_domains` /
  `_fetch_across_domains_with_hit` 默认域及全部调用点（列表分页/富化、event_seq
  反查、kill 读侧）收敛为 `("runtime",)`；1146 时原样抛出（缺表=配置错误，
  不得静默降级）。
- kill 写路径维持 A11 runtime 单源：0 行更新 → 显式 500（正确失败），不跨域补写。
- `tests/runtime/test_3527_sandbox_table_ownership.py`：文档头第 3/5 条与写侧
  3 条用例更新到新语义（写 runtime 单源、0 行显式失败、禁止跨域补写）。

## #3527 仍然成立的部分

防线 1（单一建表定义）/ 2（非 owner 域跳过建表）/ 4（迁移 owner 空告警）
不受影响，维持原语义。被取代的仅是「迁移期读桥 + kill 写跟随读命中域」。
