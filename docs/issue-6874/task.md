# Tasks: Issue #6874

- [x] 新增 open PR base 解析器与默认分支候选解析器（`repogit.py`）
- [x] 新增 `SOURCE_OPEN_PR` 常量（`sha_snapshot.py`）
- [x] 解析链加入 open PR 优先级与失败态候选 `target_base_ref`
- [x] 派发装配传入 Issue 锚点 / open PR 解析器；修正 PR base.sha 缺失回退
- [x] 既有快照参与解析链，PR base.sha 缺失时不残留 unresolved
- [x] base-sha 只读入口使用同一解析优先级
- [x] worker 进程挂载 base-sha 只读路由
- [x] 契约失败态字段约束
- [x] 回归测试（三态 + worker 路由 + 契约）
- [ ] 自审查 + 敏感信息增量扫描 + 建 PR + 通知 QA