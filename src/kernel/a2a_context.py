"""A2A 去重上下文键（Issue #1667）。

抽出 webhook / event_store 共用，避免 webhook ↔ event_store 反向依赖
（排队幂等的原子写入需要在 event_store 内复用同一套键推导）。
"""
import hashlib
import json
from typing import Any


def _ctx_text(value: Any) -> str:
    """把调用方给的 context / 幂等键归一成可哈希的文本。

    为什么需要：agent 端（PowerShell 拼 ``--json`` / 直连 curl）可能把 ``context``
    传成 JSON 对象或数组，旧实现直接 ``.strip()`` → ``AttributeError: 'dict' object
    has no attribute 'strip'`` → ``POST /api/a2a`` 500，交接请求整条丢失、下一节点
    永不派发。字典/列表按 JSON 序列化（``sort_keys`` 保证键序无关的稳定性），
    与落库 payload 里的形态一致——「创建时算键」和「从行内 payload 复算键」
    因此得到同一个值。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:  # noqa: BLE001 - 不可序列化对象退化为 repr，别再抛
            return str(value).strip()
    return str(value).strip()


def a2a_context_key(idempotency_key: str = "", context: Any = "") -> str:
    """A2A 去重上下文键（幂等键优先，其次 context 摘要）。

    - 显式 idempotency_key：`idem:<key>`（跨请求稳定，由调用方派生）；
    - 无幂等键但携带 context：`ctx:<sha256(context)[:16]>`，区分不同任务的
      交办上下文（如 T3 补测 vs PR 交付），避免被同 issue+agent 去重吞掉；
    - 两者皆空：返回 ""（保持 #587 的 issue+agent 旧去重语义）。

    context 允许对象/数组（见 `_ctx_text`）；纯字符串走原路径，键值不变。
    """
    _k = _ctx_text(idempotency_key)
    if _k:
        return f"idem:{_k}"
    _c = _ctx_text(context)[:500]
    if _c:
        return "ctx:" + hashlib.sha256(_c.encode("utf-8")).hexdigest()[:16]
    return ""


# Issue #4913：稳定 fingerprint 的非语义字段集合。这些字段随每次请求抖动
# （时间戳 / 请求 id / 追踪 id / 事件 seq），若参与摘要会让「同一派发」在
# 120s 窗口后变成新指纹，从而绕过幂等去重。
_NON_SEMANTIC_FINGERPRINT_KEYS = frozenset({
    "timestamp", "ts", "time", "created_at", "updated_at", "started_at",
    "completed_at", "request_id", "req_id", "trace_id", "span_id", "nonce",
    "event_seq", "source_event_seq", "source_seq", "ref_seq", "seq",
    "run_id", "generation", "delivery_id", "attempt", "retry_count",
})


def _normalize_fingerprint_value(value: Any, depth: int = 0) -> Any:
    """规范化 fingerprint 输入：递归剔除非语义字段、键排序、稳定序列化。

    空字符串/None 归一为 None 并在父级剔除，避免 ``{"x": ""}`` 与 ``{}``
    产生不同指纹；列表保持顺序（顺序通常语义有效），仅对字典排序键。
    """
    if depth > 12:
        return "<depth-limit>"
    if isinstance(value, dict):
        out = {}
        for key in sorted(value.keys(), key=lambda k: str(k)):
            key_s = str(key)
            if key_s in _NON_SEMANTIC_FINGERPRINT_KEYS:
                continue
            # Issue #4913：附件清单先走 canonical_attachments（排序+去重+统一键），
            # 同一组附件因来源顺序不同不应产生不同指纹。
            if key_s == "attachments" and isinstance(value[key], (list, tuple)):
                from src.kernel.time_utils import canonical_attachments
                norm = canonical_attachments(value[key])
            else:
                norm = _normalize_fingerprint_value(value[key], depth + 1)
            if norm is None or norm == "" or norm == [] or norm == {}:
                continue
            out[key_s] = norm
        return out
    if isinstance(value, (list, tuple)):
        return [_normalize_fingerprint_value(v, depth + 1) for v in value]
    if isinstance(value, str):
        return value.strip()
    return value


def a2a_fingerprint(repository: str = "", issue_number: Any = "",
                    agent: str = "", event_type: str = "a2a_event",
                    payload: Any = None) -> str:
    """稳定派发指纹（Issue #4913）：repo + issue + agent + event_type + payload 语义摘要。

    与 ``a2a_context_key`` 的区别：context 是调用方自由文本，非语义字段（时间戳、
    request_id、事件 seq 等）一抖动就换键；本指纹只对 payload 的语义字段做
    规范化摘要，跨 120s 时间窗保持稳定，用于「同一 Issue 相同派发只执行一次」。
    显式 idempotency_key 由 ``a2a_context_key`` 单独消费，不并入本指纹。
    """
    _issue = str(issue_number or "").lstrip("#").strip()
    _payload = _normalize_fingerprint_value(payload if payload is not None else {})
    raw = json.dumps(
        {
            "repository": str(repository or "").strip().lower(),
            "issue_number": _issue,
            "agent": str(agent or "").strip().lower(),
            "event_type": str(event_type or "a2a_event").strip(),
            "payload": _payload,
        },
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return "fp:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def a2a_event_context_key(idempotency_key: str = "", payload_raw: str = "") -> str:
    """从已落库事件的行内 payload 还原上下文键（历史行兼容）。"""
    _ctx: Any = ""
    try:
        _p = json.loads(payload_raw or "{}")
        if isinstance(_p, dict):
            _ctx = _p.get("context")
            if not idempotency_key:
                idempotency_key = _ctx_text(_p.get("idempotency_key"))
    except Exception:
        pass
    return a2a_context_key(idempotency_key, _ctx)
