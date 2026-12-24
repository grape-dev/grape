# Plan: Issue #6815 — patrol 相位级短路 + 窗口快照复用

## 根因

`detect_no_handoff_tasks`（src/api/patrol.py:1526）逐任务做行级反查，但批量证据缓存
`_ScanEvidence` 的全局挂载点 `_EVIDENCE` 只在 `detect_broken_chains` 轮内生效（finally
即清空）——同一轮、同一批候选，断链检测走批量预取，交接缺失检测回到逐行 N+1。空候选
（findings=0）轮次里幸存候选仍数千次单行查询，对应 240–263s。两检测又各自
`_iter_completed_tasks` 分页一遍，构成 broken 相位的重复分页固定成本。

## 改动设计

1. `_prefilter_completed_tasks(cutoff, known, known_episodes, timings, timing_key)`：
   从两检测内联的纯谓词（known episode / PR 订阅 / 缺键 / 未超窗，顺序不变）抽取为
   共享函数，产出 6 元组幸存候选（含 age_min）。谓词与原实现逐字等价——两检测的
   纯谓词本来就相同，只是各自写了一遍。
2. `detect_broken_chains(..., prefiltered=None, evidence=None)`：None=自行预过滤/预取
   （独立调用/旧签名兼容）；prefiltered 为空 → 提前退出（写 timings["broken.candidates"]=0）。
   判定循环、产出顺序、fail-open 全不动。
3. `detect_no_handoff_tasks(..., prefiltered=None, evidence=None)`：纯谓词零候选 →
   相位级短路（无行级查询）；有候选 → 挂共享 evidence 判定，issue_terminal /
   structured_handoff_exists / has_newer_issue_event 走缓存（未命中自动回退单行，
   fail-open 语义不变），issue 状态读取按 evidence.terminal 缓存优先、回退单行。
   result_text 仅对最终幸存者逐条回捞（维持原懒回捞语义）。
4. `_run_patrol_once_inner`：预过滤与证据各构建一次（计时键沿用 broken.prefilter /
   broken.prefetch），注入两检测——窗口快照复用、分页只走一遍。

## 测试 seam

公开 seam = 两检测函数签名与 `run_patrol_once` 回执/timings；FakeDb 脚本（沿用
test_issue_3813/4355 口径）断言零候选轮 no_handoff 相位零行级查询；真实 SQLite 库
（conftest init_database）断言共享快照前后 findings 逐字段等价（N 候选回归）。

## 风险

- 短路过强 → 漏检：谓词逐字等价 + 零候选/N 候选双回归钉住。
- evidence 注入改变 fail-open：回退路径保留（缓存 _MISS → 单行查询），已有
  a2a 段回退用例继续覆盖。
