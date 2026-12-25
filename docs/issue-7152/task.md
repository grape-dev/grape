# Task: Issue #7152

- [x] 1. 定位归档内核承载位置：不在 grape-dev/grape；在 grape-dev/grape-skills 四包
      `grape/scripts/_handoff_kernel/git_archive.py`（vod/sre/coding/issue）。
- [x] 2. 核验本任务授权：`grape repos git credential --repo grape-skills` 403，无法推送
      真实承载仓。
- [x] 3. 在 grape-skills main 本地克隆实现三项改造并生成统一补丁。
- [x] 4. 验证：vod 自检 24/24、sre pytest 83 passed、全部改动 py_compile 通过。
- [x] 5. 本仓沉淀 spec/plan/补丁/证据（本 PR）。
- [ ] 6. 由声明 grape-dev/grape-skills 为实现仓库的 coding 任务套用补丁并建 PR。
- [ ] 7. grape-skills PR 建立后在 Issue #7152 回帖并 A2A QA。