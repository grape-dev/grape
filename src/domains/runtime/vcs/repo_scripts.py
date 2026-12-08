"""仓库真实门禁脚本探测（Issue #5276）。

QA 任务 prompt 的门禁命令曾写死为 ``scripts/run-checks.sh``，而本仓真实脚本为
``scripts/check-all.sh``，导致 QA 按 prompt 执行必然 ``No such file``。派发前按
repo_key 探测候选脚本在目标 ref 上是否存在，供 prompt 下发侧解析真实命令。
"""

from __future__ import annotations

from src.kernel.config import log

# 候选清单（Issue #5409 复审后自 prompt_builder 迁入本模块，优先 check-all.sh）：
# prompt_builder 门禁段已收敛为 _resolve_review_gate_plan 单一入口（复用
# repogit.probe_gate_entry），不再持有候选常量；本探测路径的候选在此单一来源。
QA_GATE_SCRIPT_CANDIDATES = ("scripts/check-all.sh", "scripts/run-checks.sh")


def probe_qa_gate_scripts(repo_key: str, ref: str = "", token: str = "") -> list[str]:
    """返回候选门禁脚本中在目标 ref 上实际存在的路径（保持候选顺序）。

    探测失败（无 repo_key / 建客户端异常 / 单文件读取异常）按「不存在」处理，
    由下发侧回退到已知真实脚本并附可探测说明，绝不阻断派发。
    """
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
