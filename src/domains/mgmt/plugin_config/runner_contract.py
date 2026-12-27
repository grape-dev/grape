from __future__ import annotations

from typing import Any

from src.domains.mgmt.auth.vault import is_credential_name, is_handle

CONTRACT_VERSION = "1.0"
MODE = "credential_proxy"
EXCHANGE = ("a2.runner_credential_proxy: 在插件子进程执行时刻凭 handle 调用"
            " plugin_config.vault.CredentialVault.get_secret 换取明文注入"
            "（env/query/header 三注入位与 Bearer 前缀语义见 A2 #1080），"
            "注入后明文即刻丢弃")


def build_runner_injection(view: dict) -> dict:
    refs: dict[str, str] = {}
    config_view = _collect(view, "", refs)
    return {
        "contract_version": CONTRACT_VERSION,
        "mode": MODE,
        "config_view": config_view,
        "credential_refs": refs,
        "exchange": EXCHANGE,
    }


def _join_path(prefix: str, key: str) -> str:
    return f"{prefix}.{key}" if prefix else str(key)


def _own_key(prefix: str) -> str:
    if not prefix:
        return ""
    return prefix.rsplit(".", 1)[-1].split("[", 1)[0]


def _collect(node: Any, prefix: str, refs: dict) -> Any:
    if isinstance(node, (dict, list)):
        if is_credential_name(_own_key(prefix)):
            return _DROP
        if isinstance(node, dict):
            out: dict = {}
            for key, value in node.items():
                collected = _collect(value, _join_path(prefix, key), refs)
                if collected is _DROP:
                    continue
                out[key] = collected
            return out
        out_list = []
        for idx, item in enumerate(node):
            collected = _collect(item, f"{prefix}[{idx}]" if prefix else f"[{idx}]", refs)
            if collected is _DROP:
                continue
            out_list.append(collected)
        return out_list
    if isinstance(node, str):
        if is_handle(node):
            refs[prefix] = node
            return _DROP
        if is_credential_name(_own_key(prefix)):
            return _DROP
    return node


class _DropType:
    pass


_DROP = _DropType()
