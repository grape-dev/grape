"""多平台通用写法门禁（Issue #5993 B 档）。

调用方（``src/`` 下除 VCS 适配层外的所有 Python）不得再写 provider / dialect
二元分支。存量收敛采用**单调递减基线**：命中必须与 ``provider_neutral_baseline.json``
精确对应；新增命中 = 失败并报 ``file:line``；已修掉但未删基线条目 = 失败（防止
基线只增不减）。基线维护：修一处 → 删一条，禁止为了绿灯补基线。

VCS 适配层（``*/vcs/``）是平台差异唯一允许存在的地方，不参与扫描。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SRC = ROOT / "src"
BASELINE = Path(__file__).resolve().parent / "provider_neutral_baseline.json"

RULES = {
    # 能力/成员白名单：provider in ("gitcode", "github") / not in (...)
    "membership": re.compile(
        r"(?:not\s+in|\bin)\s*\(\s*[\"'](?:github|gitcode|gitee|gitlab)[\"']"),
    # provider 字面量二元分派：== / !=
    "equality": re.compile(
        r"(?:==|!=)\s*[\"'](?:github|gitcode|gitee|gitlab)[\"']"
        r"|[\"'](?:github|gitcode|gitee|gitlab)[\"']\s*(?:==|!=)"),
    # dialect 字面量二元分派：== / !=（webhook/API 形态应由平台卡数据驱动）
    "dialect": re.compile(
        r"(?:==|!=)\s*[\"'](?:github_web|gitee_v5|gitlab_v4)[\"']"
        r"|[\"'](?:github_web|gitee_v5|gitlab_v4)[\"']\s*(?:==|!=)"),
}


def _skip(rel: str) -> bool:
    parts = rel.split("/")
    return ("vcs" in parts) or ("tests" in parts) or rel.endswith(".pyc")


def scan_text(rel: str, text: str) -> list[dict]:
    hits = []
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith("//"):
            continue
        for rule, rx in RULES.items():
            if rx.search(line):
                hits.append({"rel": rel, "line": lineno, "rule": rule,
                             "text": stripped})
                break
    return hits


def scan_paths(root: Path = SRC) -> list[dict]:
    hits = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if _skip(rel):
            continue
        hits.extend(scan_text(rel, path.read_text(encoding="utf-8", errors="ignore")))
    return hits


def signature(hit: dict) -> str:
    return f"{hit['rel']}|{hit['rule']}|{hit['text']}"


def load_baseline(path: Path = BASELINE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def diff_hits(hits: list[dict], baseline: dict) -> tuple[list[dict], list[str]]:
    actual = Counter(signature(h) for h in hits)
    expected = Counter(baseline.get("items") or [])
    new = actual - expected
    stale = expected - actual
    new_hits = []
    remaining = Counter(new)
    for h in hits:
        sig = signature(h)
        if remaining.get(sig):
            new_hits.append(h)
            remaining[sig] -= 1
    return new_hits, sorted(stale.elements())


def _render(hit: dict) -> str:
    return f"{hit['rel']}:{hit['line']} [{hit['rule']}] {hit['text'][:120]}"


def test_provider_neutral_callsites_match_baseline():
    baseline = load_baseline()
    hits = scan_paths()
    new_hits, stale = diff_hits(hits, baseline)
    assert not new_hits, (
        "调用方新增了平台二元分支（改为能力位/平台卡能力）：\n"
        + "\n".join(_render(h) for h in new_hits))
    assert not stale, (
        "以下基线条目已不存在（已收敛成功），请从 provider_neutral_baseline.json 删除：\n"
        + "\n".join(stale))
    assert len(hits) == int(baseline.get("total", -1)), (
        f"基线计数漂移：实际 {len(hits)}，基线 total {baseline.get('total')}")
    assert len(hits) < int(baseline.get("initial_total", len(hits))), (
        "基线条目数必须单调下降（initial_total > total）")


def test_new_dialect_branch_is_rejected(tmp_path: Path):
    """AC3：调用方新写 `dialect == "github_web"` 必须红并报 file:line。"""
    source = 'def route(dialect):\n    if dialect == "github_web":\n        return 1\n'
    hits = scan_text("src/domains/mgmt/example.py", source)
    assert hits and hits[0]["line"] == 2 and hits[0]["rule"] == "dialect"
    sample = {"items": [], "total": 0, "initial_total": 1}
    new_hits, stale = diff_hits(hits, sample)
    assert new_hits and not stale
    assert "src/domains/mgmt/example.py:2" in _render(new_hits[0])
