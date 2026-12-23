"""Issue #2050 契约门禁：POST /api/a2a 的每条响应都必须回显 handoff_result / source_seq。

上一轮评审的复发形态是：契约把两个字段定为 required，实现却靠人工逐条 return 补——
补一处漏一处，QA 每轮都能再找到几条。这里用 AST 静态扫描端点内所有 return，
把覆盖面锁死：新增返回路径忘了带字段，本用例直接红，不必等下一轮评审。

间接返回（返回别处构造好的响应体）登记在 INDIRECT 中，并由第二个用例
核对该构造函数确实带了两个字段。
"""
from __future__ import annotations

import ast
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
SRC = os.path.join(ROOT, "src", "domains", "runtime", "routes", "webhook.py")
A2A_SRC = os.path.join(ROOT, "src", "domains", "runtime", "a2a_dispatch.py")

# 这些 helper 内部统一补字段，端点只要 return 它们的调用即可。
# （weekly 线合并后新增 _a2a_idempotent_hit_response / _queued_a2a_response 两个归一化出口）
NORMALIZED_HELPERS = ("_a2a_guard_skip_response(", "_augment_a2a_dispatch_response(",
                      "_a2a_idempotent_hit_response(", "_queued_a2a_response(",
                      "_duplicate_a2a_skip_response(", "_a2a_skip_response(",
                      # Issue #6820 错档拒绝经 _a2a_skip_response 归一化补字段。
                      "_a2a_skip_binding_mismatch(",
                      "_a2a_event_store_failed_response(",
                      # Issue #5034 新增的归一化出口：内部经 _a2a_skip_response 统一补
                      # handoff_result / source_seq（与上同型，登记后扫描覆盖它）。
                      "_a2a_qa_verdict_skip_response(",
                      # Issue #5132 新增的归一化出口（QA 原子回归 2026-12-01 指认）：
                      # 内部同样经 _a2a_skip_response 统一补两字段（webhook.py 末尾 return）。
                      "_a2a_qa_review_skip_response(",
                      # Issue #6101 / #6386 的目标仓能力与 closed→pending-review 出口，
                      # 同样在 _a2a_skip_response 统一补 handoff_result / source_seq。
                      "_a2a_target_repo_skip_response(",
                      "_a2a_closed_issue_pending_review(",
                      "_a2a_skip_binding_mismatch(")

# 端点里返回「别处构造好的响应体」的写法 → 保证字段的函数。
INDIRECT = {
    '_redirect["response"]': "_cross_pipeline_handoff",
    # Issue #3865 后 redirect 响应统一经 _a2a_stamp_degraded 包装回显降级标记，
    # 仍由 _cross_pipeline_handoff 保证 handoff_result / source_seq 字段。
    '_a2a_stamp_degraded(_redirect["response"], _a2a_degraded)': "_cross_pipeline_handoff",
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
    # 阈值只做「扫描是否还有效」的哨兵：本分支端点合并了 weekly 线的 A2A 结构
    # （返回点 25 个，原 arch 结构为 30+）。逐条字段校验仍是硬断言，未放宽。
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
    """Issue #2050 审查 R2：会话兜底必须早于跨流水线 redirect / 幂等 / 门禁等早返回。

    否则这些响应里的 source_seq 恒为 0，跨流水线交棒又会匹配不到证据（假阳性断链）。
    """
    src = _source(A2A_SRC)
    fn = _function(ast.parse(src), "a2a_endpoint")
    # 签名里的依赖注入参数不是执行顺序的一部分，从函数体首语句起算。
    body = "\n".join(src.splitlines()[fn.body[0].lineno - 1:fn.end_lineno])
    anchor = body.index("_a2a_ref_seq = _a2a_source_event_seq(")
    # 显式依赖容器把依赖绑定在函数头部；从会话兜底之后起算顺序，避免头部绑定
    # （`_cross_pipeline_handoff = deps._cross_pipeline_handoff`）干扰锚点定位。
    tail = body[anchor:]
    assert 0 < tail.index("_cross_pipeline_handoff"), \
        "跨流水线 redirect 早于会话兜底，source_seq 会落 0"
    assert tail.index("if _idem_key:") > 0, \
        "幂等命中查库早于会话兜底，命中响应拿不到 source_seq"
    assert tail.index("_a2a_guard_skip_response(") > 0, \
        "门禁跳过早于会话兜底，跳过响应拿不到 source_seq"
