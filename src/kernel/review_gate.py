"""Issue #5409: PR 审查门禁命令的探测式解析。

背景：PR 审查任务模板/任务锚点 gate 段曾硬编码 ``scripts/run-checks.sh``，
但该脚本并非各接入仓通用；脚本缺失时整段门禁降级、QA 自行组合命令、记录
口径不可比。

本模块把「仓库 → 门禁命令」的判定收敛为单一可测入口：

1. **映射优先**：场景/模板层显式配置的命令优先于自动探测；
2. **探测回退链**：``scripts/run-checks.sh`` → ``Makefile`` →
   ``scripts/check-all.sh`` / ``scripts/check-arch.py`` → ``scripts/check-flyway.sh``；
3. **标准降级**：仓库没有任何约定门禁时，不声称门禁通过，命令置空并显式
   列出未观察项，统一记录格式。

Kernel 层不 import domains；真正的仓库资产探测发生在 agent 工位或 prompt
生成侧的 VCS 读路径。调用方把已存在的仓库相对路径集合传给
:func:`probe_gate_plan`，或把探测结果作为 plan 传给 :func:`render_gate_section`。
"""

from __future__ import annotations

import json
import os

from src.kernel.config import CONFIG_DIR

RUN_CHECKS = "scripts/run-checks.sh"
MAKEFILE = "Makefile"
CHECK_ALL = "scripts/check-all.sh"
CHECK_ARCH = "scripts/check-arch.py"
CHECK_FLYWAY = "scripts/check-flyway.sh"

SOURCE_MAPPING = "scene_mapping"
SOURCE_PROBE = "probe"
SOURCE_DEGRADED = "degraded"

# prompt 生成侧预探测的仓库门禁候选资产（顺序即回退优先级）。
PROBE_CANDIDATES = (RUN_CHECKS, MAKEFILE, CHECK_ALL, CHECK_ARCH, CHECK_FLYWAY)

# 标准降级时无法从仓库资产判定覆盖面的检查项。
STANDARD_NOT_OBSERVED = ("unit/integration test suite", "static analysis / architecture guard")

MAPPING_CONFIG_PATH = os.path.join(CONFIG_DIR, "review-gate-mapping.json")


def _command_text(item) -> str:
    """把单个映射项归一为命令文本；非字符串/无命令键的项返回空串。

    Issue #5409 复审：旧实现直接 ``str(dict)`` 会产出 ``{'cmd': ...}`` 这类
    伪命令。这里只接受字符串，或含 ``cmd``/``command`` 键的字典。
    """
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        for key in ("cmd", "command"):
            value = item.get(key)
            if isinstance(value, str):
                return value.strip()
    return ""


def normalize_mapping_commands(raw) -> list[str]:
    """把场景/模板映射值归一为去重后的命令列表。

    兼容三种历史写法：``str``、``list[str]``、``{"commands": [...]}``。空值或
    非法输入返回空列表，由调用方回退到自动探测。
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        candidates = [raw]
    elif isinstance(raw, dict):
        candidates = raw.get("commands") or raw.get("review_gate_commands") or []
        if isinstance(candidates, str):
            candidates = [candidates]
    elif isinstance(raw, (list, tuple)):
        candidates = list(raw)
    else:
        return []
    out: list[str] = []
    for item in candidates:
        cmd = _command_text(item)
        if cmd and cmd not in out:
            out.append(cmd)
    return out


def probe_gate_plan(present_paths) -> dict:
    """按探测回退链从仓库已有资产解析门禁命令。

    ``present_paths`` 为仓库相对路径集合；返回::

        {"source": source, "commands": [...], "not_observed": [...]}

    - 命中 ``scripts/run-checks.sh``：只跑它（有脚本仓库行为不变）；
    - 否则命中 ``Makefile``：``make lint`` + ``make test``；
    - 否则命中 ``scripts/check-all.sh`` / ``scripts/check-arch.py``：逐个执行；
    - 否则命中 ``scripts/check-flyway.sh``：``bash scripts/check-flyway.sh``
      （VodTeam/VOD-Project 等只有数据库迁移门禁的仓库）；
    - 均无：``degraded``，命令为空并列出标准未观察项。
    """
    present = {
        str(p or "").strip().lstrip("./")
        for p in (present_paths or ())
        if str(p or "").strip()
    }
    if RUN_CHECKS in present:
        return {"source": SOURCE_PROBE, "commands": [f"bash {RUN_CHECKS}"], "not_observed": []}
    if MAKEFILE in present:
        return {"source": SOURCE_PROBE, "commands": ["make lint", "make test"], "not_observed": []}
    commands: list[str] = []
    if CHECK_ALL in present:
        commands.append(f"bash {CHECK_ALL}")
    if CHECK_ARCH in present:
        commands.append(f"python3 {CHECK_ARCH}")
    if commands:
        return {"source": SOURCE_PROBE, "commands": commands, "not_observed": []}
    if CHECK_FLYWAY in present:
        return {"source": SOURCE_PROBE, "commands": [f"bash {CHECK_FLYWAY}"], "not_observed": []}
    return {"source": SOURCE_DEGRADED, "commands": [], "not_observed": list(STANDARD_NOT_OBSERVED)}


def mapped_gate_plan(raw) -> dict | None:
    """映射优先：归一后命令非空即用映射，否则返回 ``None`` 交调用方探测。"""
    commands = normalize_mapping_commands(raw)
    if not commands:
        return None
    return {"source": SOURCE_MAPPING, "commands": commands, "not_observed": []}


def load_repo_gate_mapping(repo_key: str, config_path: str = "") -> list[str]:
    """读取模板层「仓库 → 门禁命令」映射（缺文件/格式错误/无匹配返回空列表）。

    映射文件默认 ``configs/review-gate-mapping.json``，形态::

        {"gitcode:owner/repo": ["make lint", "make test"], "default": [...]}

    仓库键精确优先，``default`` 兜底；读取失败一律降级为空（不影响自动探测）。
    """
    if not repo_key:
        return []
    path = config_path or MAPPING_CONFIG_PATH
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    raw = data.get(repo_key)
    if raw is None:
        raw = data.get("default")
    return normalize_mapping_commands(raw)


def render_gate_section(plan: dict | None = None) -> str:
    """生成 QA prompt 的门禁段。

    ``plan`` 为 :func:`probe_gate_plan` / :func:`mapped_gate_plan` 的结果：
    - ``scene_mapping``：列出场景/模板映射命令并声明优先；
    - ``probe``：列出生成时预探测到的该仓可执行命令；
    - ``degraded``：明确标准降级与未观察项；
    - ``None``：探测不可用时输出通用回退链指引（不得声称已判定）。
    """
    lines = ["\n## PR 审查门禁（探测式门禁链，Issue #5409）"]
    source = plan.get("source") if isinstance(plan, dict) else None
    commands = list(plan.get("commands") or []) if isinstance(plan, dict) else []
    not_observed = list(plan.get("not_observed") or []) if isinstance(plan, dict) else []

    if source == SOURCE_MAPPING and commands:
        lines.append("本仓库门禁命令来自场景/模板映射，**优先于自动探测**：")
        for cmd in commands:
            lines.append(f"- `{cmd}`")
        lines.append("按上述命令执行；映射未覆盖的检查项列入 `not_observed`。")
    elif source == SOURCE_PROBE and commands:
        lines.append("已按仓库资产预探测得到本仓库可执行门禁命令，在该 head 上执行：")
        for cmd in commands:
            lines.append(f"- `{cmd}`")
        lines.append("按上述命令执行并记录 rc；执行失败按失败上报，不得静默降级。")
        if not_observed:
            lines.append("未由上述命令覆盖、需列入 `not_observed` 的检查项：")
            for item in not_observed:
                lines.append(f"- {item}")
    elif source == SOURCE_DEGRADED:
        lines.append("本仓库未探测到约定门禁资产 → **标准降级**：不得声称门禁通过，"
                     "命令置空并显式列出未观察项。")
        for item in not_observed:
            lines.append(f"- {item}")
    else:
        lines.append("门禁命令不得硬编码单一脚本名，按以下顺序探测，命中即用：")
        lines.append(f"1. 存在 `{RUN_CHECKS}` → `bash {RUN_CHECKS}`；")
        lines.append(
            f"2. 否则存在 `{MAKEFILE}` → 依次 `make lint`、`make test`（目标缺失则继续回退）；")
        lines.append(
            f"3. 否则存在 `{CHECK_ALL}` / `{CHECK_ARCH}` → 逐个执行 "
            f"`bash {CHECK_ALL}`、`python3 {CHECK_ARCH}`（存在哪个跑哪个）；")
        lines.append(f"4. 否则存在 `{CHECK_FLYWAY}` → `bash {CHECK_FLYWAY}`；")
        lines.append("5. 均无 → **标准降级**：不得声称门禁通过，命令置空并显式列出未观察项。")
    lines.append("统一记录格式（必须原样写入审查结论）：")
    lines.append("```")
    lines.append("gate_source: scene_mapping|probe|degraded")
    lines.append('executed: [{"cmd": "<实际执行命令>", "rc": <退出码>}, ...]')
    lines.append("not_observed: [<未观察项>]")
    lines.append("```")
    return "\n".join(lines)
