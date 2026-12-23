# Issue #7785 方案设计

1. 以 `tokenize.COMMENT` 识别行注释，保留 docstring、功能性标记（noqa/pragma/type/shebang/编码）与少量单行契约说明，清理其余过程叙述、Issue 引用、`<undecided>` 与长块。
2. `<undecided>` 归口 `docs/issue-7785/pending-values.md`。
3. 关键路径 `except: pass` 改为 `log.warning` + `grape_runtime_swallowed_exception_total{site}`（kernel 收集器 + insight registry 注册）；其余 best-effort 保留 `pass` 并写豁免理由，全量处置表见 `docs/issue-7785/except-pass-disposition.md`。
4. 新增 `scripts/check_comment_hygiene.py`（变更文件棘轮 + 7 受治理文件零基线）及测试，接入 `make lint`。
