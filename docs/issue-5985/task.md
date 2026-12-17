# Task — Issue #5985

- [ ] 写红：`tests/scripts/test_check_doc_redaction_diff.py`（缺参 rc=2、空参 rc=2、命中回显、零扫回显）
- [ ] 改 `scripts/check-doc-redaction.py`：`--diff` 缺参 fail-closed；`scan_diff` 返回扫描统计；结果前回显扫描范围
- [ ] 跑 `python3 -m unittest discover -s tests -p "test_*.py"` 与 `pytest tests/scripts/test_check_doc_redaction_diff.py`
- [ ] 自审查（5 轴 + 开源前置增量检查）→ 建 PR → Issue 评论 → A2A QA