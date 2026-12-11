
from __future__ import annotations

from src.kernel.config import log

# 候选清单（Issue #5409 复审后自 prompt_builder 迁入本模块，优先 check-all.sh）：
# prompt_builder 门禁段已收敛为 _resolve_review_gate_plan 单一入口（复用
# repogit.probe_gate_entry），不再持有候选常量；本探测路径的候选在此单一来源。
QA_GATE_SCRIPT_CANDIDATES = ("scripts/check-all.sh", "scripts/run-checks.sh")


def probe_qa_gate_scripts(repo_key: str, ref: str = "", token: str = "") -> list[str]:
    existing: list[str] = []
    if not repo_key:
        return existing
    try:
        from src.domains.runtime.vcs.api_client import create_client

        client = create_client(repo_key, token)
    except Exception as e:  # noqa: BLE001 - 探测失败降级，不阻断派发
        log.warning(f"QA gate script probe client failed {repo_key}: {e}")
        return existing
    for path in QA_GATE_SCRIPT_CANDIDATES:
        try:
            data = client.get_file(path, ref=ref)
        except Exception as e:  # noqa: BLE001 - 单文件探测失败按不存在
            log.debug("QA gate script probe %s %s failed: %s", repo_key, path, e)
            continue
        if (
            isinstance(data, dict)
            and not data.get("error")
            and (data.get("endpoint") or data.get("content"))
        ):
            existing.append(path)
    return existing
