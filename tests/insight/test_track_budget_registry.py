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
