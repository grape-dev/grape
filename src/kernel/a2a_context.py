import hashlib
import json
from typing import Any

from src.kernel.handoff_instruction import strip_instruction_tail



def _ctx_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:
            return str(value).strip()
    return str(value).strip()


def a2a_context_key(idempotency_key: str = "", context: Any = "") -> str:
    """A2A 去重上下文键（幂等键优先，其次 context 摘要）。

    - 显式 idempotency_key：`idem:<key>`（跨请求稳定，由调用方派生）；
    - 无幂等键但携带 context：`ctx:<sha256(context)[:16]>`，区分不同任务的
      交办上下文（如 T3 补测 vs PR 交付），避免被同 issue+agent 去重吞掉；
    - 两者皆空：返回 ""（保持 #587 的 issue+agent 旧去重语义）。

    context 允许对象/数组（见 `_ctx_text`）；字符串 context 先剥离已知交办尾句
    模板再摘要（Issue #7085），其余字符串键值不变。
    """
    _k = _ctx_text(idempotency_key)
    if _k:
        return f"idem:{_k}"
    _c = _ctx_text(context)
    if isinstance(context, str):
        _c = strip_instruction_tail(_c)
    _c = _c[:500]
    if _c:
        return "ctx:" + hashlib.sha256(_c.encode("utf-8")).hexdigest()[:16]
    return ""


def a2a_event_context_key(idempotency_key: str = "", payload_raw: str = "") -> str:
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
