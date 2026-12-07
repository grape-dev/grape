# Plan: Issue #6078 — Markdown 文档基线

## 方案

在 `src/domains/runtime/project_info/builder.py` 的基线生成流程中新增 Markdown 解析分支（不依赖外部 codegraph 改造）：

1. `_scan_markdown(work)`：os.walk 工作区，跳过 `.git`/`.codegraph`/`node_modules` 等，
   命中任意代码文件即早退；仅解析 `.md`/`.markdown`/`.mdx`。
2. `_md_parse`：跳过围栏代码块，抽取 heading（层级 + GitHub 风格 anchor）与文件间 `.md` 链接。
3. `_is_docs_only`：有文档且无代码文件 → 文档型仓库。
4. `_docs_graph_sections` / `_docs_capability_sections`：映射到 graph/capabilities 各段
   （Architecture/Modules/Chains/Key Files/Tech/Features/Skills）。
5. meta：文档仓 `baseline_kind=docs` + `degraded=false` + 文档 note；代码仓 `baseline_kind=code`，
   产物结构不变；codegraph 不可用且仅文档时 degraded note 明确文档结构 + 替代命令。
6. `_ensure_analysis_worktree`：codegraph init 失败时，若为文档型仓库保留检出工作区以生成文档基线；
   代码仓库保持原失败语义。

## 兼容性

- 代码仓：代码索引路径与模板不变，仅新增 `baseline_kind=code`。
- 混合仓（有代码）：走原代码路径，不强制文档基线。
- 上限：文件数/单文件字节/标题数 env 可调，默认 200 / 256KB / 80。

## 测试

`tests/runtime/test_issue_6078_docs_baseline.py`：文档型基线、混合/纯代码不回归、
Markdown 解析单元、init 失败文档工作区保留、degraded note。