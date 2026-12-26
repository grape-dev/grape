import json
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_ARTIFACTS = (
    "help/api/openapi-baseline.json",
    "src/api/frontend/shell/openapi.json",
)


def _ops(rel: str) -> dict:
    data = json.loads((_REPO / rel).read_text(encoding="utf-8"))
    out = {}
    for path, item in (data.get("paths") or {}).items():
        for method, op in item.items():
            if isinstance(op, dict) and "operationId" in op:
                _params = tuple(
                    (p.get("name"), p.get("in"), p.get("summary", ""),
                     p.get("description", ""))
                    for p in (op.get("parameters") or [])
                    if isinstance(p, dict)
                )
                out[(path, method)] = (
                    op["operationId"], tuple(op.get("tags") or ()),
                    op.get("summary", ""), op.get("description", ""),
                    _params,
                )
    return out


def test_shared_artifacts_carry_aligned_source_commit():
    stamps = []
    for rel in _ARTIFACTS:
        data = json.loads((_REPO / rel).read_text(encoding="utf-8"))
        stamps.append(str(data.get("x-source-commit") or "unknown"))
    assert len(set(stamps)) == 1, (
        f"两份制品 x-source-commit 代际不齐: {stamps}（同批渲染应同戳；"
        f"unknown 哨兵也必须成对出现）")


def test_shared_operations_carry_same_operation_id_and_tags():
    baseline, shell = (_ops(rel) for rel in _ARTIFACTS)
    shared = set(baseline) & set(shell)
    assert shared, "基线与壳副本应共有大量操作（两份制品同源）"
    drifted = [
        (path, method, baseline[(path, method)], shell[(path, method)])
        for path, method in sorted(shared)
        if baseline[(path, method)] != shell[(path, method)]
    ]
    assert not drifted, (
        f"基线与壳副本共有操作的 operationId/tags/summary/description/"
        f"params 漂移（基线冻结了错误挂载或手工改写）: {drifted[:5]}"
    )

def test_help_api_scope_lines_match_contract():
    import re as _re
    _HEAD_RE = _re.compile(
        r"^#{2,4}\s+(GET|POST|PUT|PATCH|DELETE)(?:/\w+)?\s+(/api/[^\s`（(,，—-]+)", _re.M)
    _SCOPE_RE = _re.compile(
        r"scope[（(]?[^：:]*[）)]?[：:]\s*\*{0,2}([^\s*。；,，)（(]+)")
    data = json.loads((_REPO / "src/api/frontend/shell/openapi.json").read_text(encoding="utf-8"))
    contract = {}
    for path, item in (data.get("paths") or {}).items():
        for method, op in item.items():
            if isinstance(op, dict) and "operationId" in op:
                contract[(path, method)] = str(op.get("x-token-scope") or "?")
    drift = []
    for rel in ("08-events.md", "10-git-repos.md", "12-a2a.md",
                "16-auth-and-misc.md", "19-plugins.md"):
        text = (_REPO / "help/api" / rel).read_text(encoding="utf-8")
        for m in _HEAD_RE.finditer(text):
            method, path = m.group(1).lower(), m.group(2).rstrip("—-")
            scope_m = _SCOPE_RE.search(text[m.end():m.end() + 300])
            if not scope_m:
                continue
            doc_scope = scope_m.group(1).strip()
            want = contract.get((path, method))
            if want and want not in ("?",) and doc_scope not in (want, "dual", "session"):
                if not _scope_alias_ok(doc_scope, want):
                    drift.append((rel, method.upper(), path, doc_scope, want))
    assert not drift, f"help/api scope 声明与契约相反: {drift[:6]}"


def _scope_alias_ok(doc_scope: str, want: str) -> bool:
    d = doc_scope.lower()
    if want == "dual":
        return "dual" in d or "用户级 api key" in d
    if want == "session_only":
        return "session" in d
    if want == "user_only":
        return "user" in d or "grape_` api key" in d or "api key / jwt" in d
    return True
