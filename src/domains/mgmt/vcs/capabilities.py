"""VCS 适配器能力位（Issue #5993）。

平台差异的判定口**只有一个**：调用方问能力，不写 provider / dialect 白名单。
能力位落在适配器类上（实现是否真实存在即声明），``create_provider`` 工厂负责
把 provider 解析成对应适配器；未知平台 fail-closed 返回不支持。

新增平台时：在适配器覆写 ``fetch_archive`` 并把 ``supports_fetch_archive`` 置
True，或在平台卡能力位扩展；调用方无需改一行。
"""
from __future__ import annotations

from typing import Any

#: 适配器类能力位（False = 平台暂不支持；调用方按 unsupported 显式降级）。
FETCH_ARCHIVE = "fetch_archive"
PERMISSION_PROBE = "permission_probe"
ASSIGNEE_MEMBER_CHECK = "assignee_member_check"

#: 适配器属性名 → 能力标识（新增能力位只在此登记一次）。
_ADAPTER_ATTRS = {
    FETCH_ARCHIVE: "supports_fetch_archive",
    PERMISSION_PROBE: "supports_permission_probe",
    ASSIGNEE_MEMBER_CHECK: "supports_assignee_member_check",
}


def _adapter(provider: str) -> Any:
    """已知平台适配器；未知平台/卡损坏一律 None（fail-closed，不落 GitCode 兜底）。"""
    try:
        from .factory import resolve_provider

        return resolve_provider(str(provider or "").strip().lower())
    except Exception:
        return None


def supports(provider: str, capability: str) -> bool:
    """provider 是否具备 capability（未知能力/未知平台一律 False）。"""
    attr = _ADAPTER_ATTRS.get(capability)
    if not attr:
        return False
    adapter = _adapter(provider)
    if adapter is None:
        return False
    return bool(getattr(adapter, attr, False))


def can_fetch_archive(provider: str) -> bool:
    """是否具备来源仓归档读取能力（source_consistency 门控用）。"""
    return supports(provider, FETCH_ARCHIVE)


def can_probe_permission(provider: str) -> bool:
    """是否具备仓库成员权限探针（权限三态 unknown 的保守边界用）。"""
    return supports(provider, PERMISSION_PROBE)


def can_check_assignee_member(provider: str) -> bool:
    """是否具备指派人成员预检能力（issue 外部同步指派前校验用）。"""
    return supports(provider, ASSIGNEE_MEMBER_CHECK)


def fetch_archive(provider: str, owner: str, repo: str, branch: str = "",
                  token: str = "") -> dict:
    """调用适配器读取归档。不支持时返回显式 ``unsupported``，绝不静默成功。"""
    adapter = _adapter(provider)
    fn = getattr(adapter, FETCH_ARCHIVE, None)
    if not callable(fn):
        return {"ok": False, "unsupported": True,
                "error": f"该平台暂不支持来源归档读取: {provider}"}
    return fn(owner, repo, branch, token)


def unsupported_message(provider: str, capability: str = FETCH_ARCHIVE) -> str:
    """调用方展示给用户的中文降级文案（Issue #5993 AC4）。"""
    if capability == FETCH_ARCHIVE:
        return f"该平台暂不支持来源校验（{provider}）"
    return f"该平台暂不支持该能力（{provider} / {capability}）"
