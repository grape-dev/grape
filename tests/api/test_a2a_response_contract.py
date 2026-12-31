from __future__ import annotations

import ast
import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
SRC = os.path.join(ROOT, "src", "domains", "runtime", "routes", "webhook.py")
CONTRACT = os.path.join(ROOT, "contracts", "a2a_handoff_response.schema.json")
A2A_SRC = os.path.join(ROOT, "src", "domains", "runtime", "a2a_dispatch.py")

NORMALIZED_HELPERS = ("_a2a_guard_skip_response(", "_augment_a2a_dispatch_response(",
                      "_a2a_idempotent_hit_response(", "_queued_a2a_response(",
                      "_duplicate_a2a_skip_response(", "_a2a_skip_response(",
                      "_a2a_skip_binding_mismatch(",
                      "_a2a_event_store_failed_response(",
                      "_a2a_qa_verdict_skip_response(",
                      "_a2a_qa_review_skip_response(",
                      "_a2a_target_repo_skip_response(",
                      "_a2a_closed_issue_pending_review(",
                      "_a2a_skip_binding_mismatch(")

INDIRECT = {
    '_redirect["response"]': "_handoff_dispatch_and_respond",
    '_a2a_stamp_degraded(_redirect["response"], _a2a_degraded)': "_handoff_dispatch_and_respond",
}

REQUIRED_FIELDS = ("handoff_result", "source_seq")


def _source(path: str = SRC) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def _function(tree: ast.Module, name: str):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in {SRC}")


def _returns(fn_name: str, path: str = SRC):
    src = _source(path)
    fn = _function(ast.parse(src), fn_name)
    out = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Return):
            seg = ast.get_source_segment(src, node.value if node.value is not None else node) or ""
            out.append((node.lineno, seg))
    return out


def _missing(fn_name: str, allow_indirect: bool):
    missing = []
    for lineno, seg in _returns(fn_name, A2A_SRC):
        if all(f in seg for f in REQUIRED_FIELDS):
            continue
        if any(h in seg for h in NORMALIZED_HELPERS):
            continue
        if allow_indirect and seg.strip() in INDIRECT:
            continue
        missing.append((lineno, seg.strip().splitlines()[0][:100]))
    return missing


def test_every_a2a_return_carries_contract_fields():
    segs = _returns("a2a_endpoint", A2A_SRC)
    assert len(segs) >= 20, f"a2a_endpoint 返回点数量异常（{len(segs)}），扫描可能失效"
    missing = _missing("a2a_endpoint", allow_indirect=True)
    assert not missing, (
        "以下 return 未回显 handoff_result / source_seq（契约 required）：\n"
        + "\n".join(f"  webhook.py:{ln} {code}" for ln, code in missing)
    )


def test_indirect_return_targets_are_contract_complete():
    for seg_text, fn_name in INDIRECT.items():
        targets = [(ln, s) for ln, s in _returns(fn_name) if '"response"' in s]
        assert targets, f"{fn_name} 未找到构造 response 的 return"
        for ln, seg in targets:
            for field in REQUIRED_FIELDS:
                assert field in seg, f"{fn_name}:{ln} 的 response 缺 {field}（{seg_text} 依赖它）"

def test_session_source_seq_derivation_precedes_early_returns():
    src = _source(A2A_SRC)
    fn = _function(ast.parse(src), "a2a_endpoint")
    body = "\n".join(src.splitlines()[fn.body[0].lineno - 1:fn.end_lineno])
    anchor = body.index("_a2a_ref_seq = _a2a_source_event_seq(")
    tail = body[anchor:]
    assert 0 < tail.index("_cross_pipeline_handoff"), \
        "跨流水线 redirect 早于会话兜底，source_seq 会落 0"
    assert tail.index("if _idem_key:") > 0, \
        "幂等命中查库早于会话兜底，命中响应拿不到 source_seq"
    assert tail.index("_a2a_guard_skip_response(") > 0, \
        "门禁跳过早于会话兜底，跳过响应拿不到 source_seq"


def test_acceptance_semantics_fields_in_schema():
    with open(CONTRACT, encoding="utf-8") as f:
        schema = json.load(f)
    props = schema["properties"]
    assert props["accepted"]["type"] == "boolean"
    assert props["acceptance_status"]["type"] == "string"
    assert set(props["acceptance_status"]["enum"]) >= {
        "accepted", "accepted_unconfirmed", "rejected", "failed"
    }
    assert props["event_seq"]["type"] == "integer"
    assert props["idempotency_key"]["type"] == "string"
