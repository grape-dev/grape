# Task: Issue #7635

- [x] 1. 定位归档内核承载位置：不在 grape-dev/grape；在 grape-dev/grape-skills 四包
      `grape/scripts/_handoff_kernel/git_archive.py`（vod/sre/coding/issue）。
- [x] 2. 核验本任务授权：`grape repos git credential --repo grape-skills` 403，无法推送
      真实承载仓。
- [x] 3. 在 grape-skills main 本地克隆实现 push 凭据回落（白名单 GIT_ASKPASS → 平台一次性凭据）
      并生成统一补丁。
- [x] 4. 验证：sre pytest 83 passed（含新增回落用例）、vod selftest 18/18、四包 py_compile 通过。
- [x] 5. 本仓沉淀 spec/plan/补丁/证据（本 PR）。
- [ ] 6. 由声明 grape-dev/grape-skills 为实现仓库的 coding 任务套用补丁并建 PR。
- [ ] 7. grape-skills PR 建立后在 Issue #7635 回帖并 A2A QA。