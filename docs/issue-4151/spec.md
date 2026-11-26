# Issue #4151 Spec：usage_collect._cleanup 不重置 _tmpdir

> 需求权威来源：Issue #4151 正文 + issue agent 已发布的 Spec 评论。
> 目标合入分支：`arch-weekly-11-ljt`；开发分支：`feat/issue-4151`。

## 目标

修复 `UsageCollector` 临时目录生命周期缺陷：`finish()` 的 `finally` 调用 `_cleanup()`
删除临时目录却不复位 `self._tmpdir`，同一实例第二次 `finish()` 复用已删除路径，
`shutil.copy2` 抛 ENOENT，用量采集必败。使 `finish()` 可重入，重试采集不再恒空。

## 现场事实

- 生产 24h 38 次 `usage_collect: copy/open sqlite failed .../tmp/grape-usage-<rand>/state.db`，
  同期 `direct readonly open failed` 为 0 → 命中「小库拷贝的目标目录已删除」分支；
- `src/domains/runtime/engine/agent.py::_report_llm_usage`（L4141-4143）专为 hermes 账本
  异步落盘竞态设计了 1.5s 后二次 `finish()` 的兜底；基线 `_cleanup()` 只 `rmtree`、
  `_workdir()` 只在指针为空时 `mkdtemp` → 第二次拿到已删除路径，兜底路径 100% 失效；
- 失败被 `_open_sqlite_readonly` 的 `except` 吞成 `return None` → 采集恒空，
  `obs_llm_usage` 少计，只留下一条 WARNING 掩盖真实缺口。

## 范围

### In

1. `src/domains/runtime/engine/usage_collect.py::_cleanup()`：`rmtree` 之后复位
   `self._tmpdir = None`（主修复，销毁点与复位点合一）；
2. `src/domains/runtime/engine/usage_collect.py::_workdir()`：取路径前增加
   `os.path.isdir` 校验，目录不存在（外部清理 / 旧实例残留指针）则重建；
3. 回归用例：同一 `UsageCollector` 连续两次 `finish()`，第二次仍返回非空用量；
   另加 `_workdir()` 在目录被外部删除时重建的用例。

### Out

- #727 的账本 schema / ACI 口径问题（根因不同，不合并处理）；
- 各引擎账本写入逻辑与 `_report_llm_usage` 的 1.5s 重试时序本身；
- codex 事件流、aishell 解析轨等其它采集分支的行为变更；
- 并发 `finish()` 语义（当前调用点串行，不引入锁）。

## Acceptance Criteria

- [x] 同一 `UsageCollector` 连续两次 `finish()`，第二次仍返回非空用量；
- [x] `_cleanup()` 执行后 `self._tmpdir is None`；`_workdir()` 在目录被删除时能重建；
- [x] 相关测试集失败集合与基线完全一致（新增用例通过）；
- [ ] 修复后 `{service_name="grape-worker"} |= "usage_collect: copy/open sqlite failed"`
      计数为 0，重试任务可见 `llm usage collected ... records>0`（运行验证由 sre 环节确认）。

## Risks

| Risk | Impact | Mitigation |
|------|--------|------------|
| 二次采集读到与首次相同记录导致用量翻倍 | Med | 调用方仅在首次结果为空时采用第二次结果，不累加；回归用例断言两次口径一致 |
| 临时目录重建增加一次 `mkdtemp` | Low | 只在重试路径发生（≤1 次/任务），成本可忽略 |