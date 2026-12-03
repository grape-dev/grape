"""B2 回归：代码里出现的每个 `retry_after` 取值都必须能在登记表找到一行。

架构守护 3.0 复审 B2（Critical）：`routes.py` 里 `retry_after=5/60/3600/86400`
的注释指向 `docs/track-ingest-budget.md`，但该文档此前没有任何对应行，属
「数值无出处」。本用例把「代码取值 ⊆ 登记表」锁死，避免再出现注释指向空处。
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
ROUTES = ROOT / "src/domains/insight/track/routes.py"
DOC = ROOT / "docs/track-ingest-budget.md"


def test_every_retry_after_literal_is_registered():
    values = {int(m) for m in re.findall(r"retry_after=(\d+)", ROUTES.read_text(encoding="utf-8"))}
    assert values, "routes.py 里应存在 retry_after 取值"
    doc = DOC.read_text(encoding="utf-8")
    missing = [v for v in sorted(values) if f"| {v}s |" not in doc]
    assert not missing, f"登记表缺少这些 retry_after 取值: {missing}"


def test_pbkdf2_iterations_are_registered():
    from src.domains.insight.track import privacy

    doc = DOC.read_text(encoding="utf-8")
    assert f"| {privacy.PBKDF2_ITERATIONS} 次 |" in doc, "PBKDF2 迭代数必须在登记表里"