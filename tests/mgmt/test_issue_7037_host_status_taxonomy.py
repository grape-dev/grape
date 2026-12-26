
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

from src.domains.mgmt.user import host_status as hs

SRC = ROOT / "src"

WRITERS = {"set_host_status", "upsert_host_status"}


def _module_constants(tree: ast.Module) -> dict[str, str]:
    consts: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    consts[tgt.id] = node.value.value
    return consts


def _resolve(node, consts: dict[str, str]):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    return None


def _written_status_values() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}

    def record(value: str, where: str) -> None:
        found.setdefault(value, []).append(where)

    for path in sorted(SRC.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        consts = _module_constants(tree)
        rel = str(path.relative_to(ROOT))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else (
                    fn.attr if isinstance(fn, ast.Attribute) else "")
                if name in WRITERS or name.startswith("set_host_status"):
                    arg = node.args[1] if len(node.args) > 1 else None
                    for kw in node.keywords:
                        if kw.arg == "status":
                            arg = kw.value
                    val = _resolve(arg, consts) if arg is not None else None
                    if val is not None:
                        record(val, f"{rel}:{node.lineno}")
            elif isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values):
                    if isinstance(k, ast.Constant) and k.value == "host_status":
                        val = _resolve(v, consts)
                        if val is not None:
                            record(val, f"{rel}:{node.lineno}")
            elif isinstance(node, ast.Assign):
                tgts = [t.id for t in node.targets if isinstance(t, ast.Name)]
                if any("host_status" in _n.lower() for _n in tgts) \
                        and isinstance(node.value, ast.Dict):
                    for v in node.value.values:
                        val = _resolve(v, consts)
                        if val is not None:
                            record(val, f"{rel}:{node.lineno}")
    return found


def test_every_written_host_status_value_is_registered():
    written = _written_status_values()
    assert written, "没扫到任何写入点——抽取规则失效，等于没检查"
    unknown = {v: locs for v, locs in written.items() if v not in hs.KNOWN}
    assert not unknown, (
        "host_status 出现未登记的取值（先登记到 mgmt/user/host_status.py 的分类表）: "
        + "; ".join(f"{v} @ {locs[0]}" for v, locs in sorted(unknown.items())))


def test_terminal_list_matches_every_consumer():
    from src.domains.mgmt.user import upstream_error, webhook_alignment
    from src.kernel import webhook_metrics

    assert set(upstream_error.RESULT_HOST_STATUS.values()) == set(hs.TERMINAL)
    _align_src = Path(webhook_alignment.__file__).read_text(encoding="utf-8")
    assert webhook_alignment.ADMIN_REQUIRED_STATUS in hs.TERMINAL
    _align_tree = ast.parse(_align_src)
    _redeclared = []
    for _node in ast.walk(_align_tree):
        if isinstance(_node, (ast.Tuple, ast.List, ast.Set)):
            _vals = [e.value for e in _node.elts
                     if isinstance(e, ast.Constant) and isinstance(e.value, str)]
            _hit = [v for v in _vals if v in hs.TERMINAL]
            if len(_hit) >= 2:
                _redeclared.append(f"{_node.lineno}: {_hit}")
    assert not _redeclared, (
        "webhook_alignment 里手抄了第二份终态表（应引用 host_status.TERMINAL）: "
        + "; ".join(_redeclared))
    assert set(hs.TERMINAL) <= set(webhook_metrics.ALIGNMENT_OUTCOMES)


@pytest.mark.parametrize("raw,complete,expected", [
    ("", True, ""),
    ("", False, hs.CREDENTIAL_MISSING),
    ("webhook_pending", True, ""),
    ("partial", True, ""),
    ("credential_missing", True, ""),
    ("webhook_pending", False, hs.CREDENTIAL_MISSING),
    ("partial", False, hs.CREDENTIAL_MISSING),
    ("webhook_missing", False, "webhook_missing"),
    ("bot_missing", False, "bot_missing"),
    ("webhook_stale", True, "webhook_stale"),
    ("webhook_stale", False, "webhook_stale"),
    ("webhook_mismatch", True, "webhook_mismatch"),
    ("webhook_mismatch", False, "webhook_mismatch"),
    ("admin_required", False, "admin_required"),
    ("admin_required", True, "admin_required"),
    ("repo_moved", False, "repo_moved"),
    ("credential_denied", True, "credential_denied"),
    ("webhook_pending", None, "webhook_pending"),
])
def test_compose_precedence(raw, complete, expected):
    assert hs.compose(complete, raw) == expected


def test_known_set_covers_every_category():
    assert "" in hs.KNOWN
    assert set(hs.TERMINAL) <= hs.KNOWN
    assert set(hs.SPECIFIC_MISSING) <= hs.KNOWN
    assert set(hs.FLOW_MARKERS) <= hs.KNOWN
    assert set(hs.REBUILD_HINTS) <= hs.KNOWN
    assert hs.CREDENTIAL_MISSING in hs.KNOWN
    categories = [set(hs.TERMINAL), set(hs.SPECIFIC_MISSING),
                  set(hs.FLOW_MARKERS), set(hs.REBUILD_HINTS)]
    for i in range(len(categories)):
        for j in range(i + 1, len(categories)):
            assert not (categories[i] & categories[j]), f"分类重叠: {categories[i]} & {categories[j]}"


