"""Issue #5409: PR 审查门禁命令的映射优先与统一记录口径。

背景：PR 审查任务模板/任务锚点 gate 段曾硬编码 ``scripts/run-checks.sh``，
但该脚本并非各接入仓通用；脚本缺失时整段门禁降级、QA 自行组合命令、记录
口径不可比。

职责收敛（Issue #5409 复审）：
- **探测单一原语**：仓库资产探测统一复用基线的
  ``repogit.probe_gate_entry``（按被审 head ref 探测 + 校验 Makefile
  ``lint``/``test`` 目标 + 组成脚本回退），本模块不再自带一套默认分支探测；
- **映射优先**：场景 ``REVIEW_GATE_COMMANDS`` > 模板层
  ``configs/review-gate-mapping.json``，映射非空时不探测；
- **统一记录格式**：把映射/探测/降级结果渲染为同一 ``gate_source`` /
  ``executed`` / ``not_observed`` 口径，一次 QA prompt 只呈现一套门禁段。

探测结果的归一化与降级装配由 :func:`plan_from_probe_entry` /
:func:`degraded_gate_plan` 完成；:func:`render_gate_section` 只负责渲染。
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


def mapped_gate_plan(raw) -> dict | None:
    """映射优先：归一后命令非空即用映射，否则返回 ``None`` 交调用方探测。"""
    commands = normalize_mapping_commands(raw)
    if not commands:
        return None
    return {"source": SOURCE_MAPPING, "commands": commands, "not_observed": []}


def plan_from_probe_entry(entry: dict | None) -> dict | None:
    """把 ``repogit.probe_gate_entry`` 的探测结果归一为统一 plan。

    命中 → ``{"source": "probe", "commands": [...]}``；未命中返回 ``None``，
    由调用方转 :func:`degraded_gate_plan`（保留 detail / PR 声明命令用于降级）。
    """
    if not isinstance(entry, dict) or not entry.get("found"):
        return None
    commands = entry.get("commands")
    if isinstance(commands, list):
        commands = [str(c).strip() for c in commands if str(c).strip()]
    else:
        commands = []
    if not commands:
        single = str(entry.get("command") or "").strip()
        commands = [single] if single else []
    if not commands:
        return None
    return {"source": SOURCE_PROBE, "commands": commands, "not_observed": []}


def plan_from_existing_scripts(existing) -> dict | None:
    """Issue #5276 接线：消费派发前预探测的现存门禁脚本清单。

    ``event_pipeline._inject_qa_gate_script_probe`` 写入
    ``evt["_qa_gate_scripts_existing"]``（候选脚本在目标 ref 上实际存在的路径），
    本函数把该清单归一为统一 plan：映射与被审 head 门禁探测均未命中时，
    以预探测确认存在的脚本（按 ``bash <script>`` 执行）作为门禁命令，
    避免该预探测结果落空、降级段反而下发不存在的脚本。空清单/非法输入
    返回 ``None``，由调用方走标准降级。
    """
    if not isinstance(existing, (list, tuple)):
        return None
    commands = [f"bash {str(p).strip()}" for p in existing if str(p).strip()]
    if not commands:
        return None
    return {"source": SOURCE_PROBE, "commands": commands, "not_observed": []}


def degraded_gate_plan(entry: dict | None = None) -> dict:
    """标准降级 plan：命令置空、显式列出未观察项，并保留探测 detail 与 PR 声明命令。"""
    entry = entry if isinstance(entry, dict) else {}
    pr_commands = entry.get("pr_commands")
    pr_commands = ([str(c).strip() for c in pr_commands if str(c).strip()]
                   if isinstance(pr_commands, list) else [])
    return {
        "source": SOURCE_DEGRADED,
        "commands": [],
        "not_observed": list(STANDARD_NOT_OBSERVED),
        "detail": str(entry.get("detail") or "not_found"),
        "pr_commands": pr_commands,
    }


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


_RECORD_FORMAT_LINES = (
    "统一记录格式（必须原样写入审查结论）：",
    "```",
    "gate_source: scene_mapping|probe|degraded",
    'executed: [{"cmd": "<实际执行命令>", "rc": <退出码>}, ...]',
    "not_observed: [<未观察项>]",
    "```",
)


def render_gate_section(plan: dict | None = None) -> str:
    """生成 QA prompt 的**唯一**门禁段（Issue #5409 单一入口）。

    ``plan`` 为 :func:`mapped_gate_plan` / :func:`plan_from_probe_entry` /
    :func:`degraded_gate_plan` 的结果：
    - ``scene_mapping``：列出场景/模板映射命令并声明优先；
    - ``probe``：列出被审 head 探测到的该仓可执行命令；
    - ``degraded``：明确标准降级与未观察项，保留 #5264 的降级措辞；
    - ``None``：探测不可用时输出通用回退链指引（不得声称已判定）。
    """
    lines = ["\n## PR 审查门禁（单一入口，Issue #5409）"]
    dict_plan = plan if isinstance(plan, dict) else None
    source = dict_plan.get("source") if dict_plan else None
    commands = list(dict_plan.get("commands") or []) if dict_plan else []
    not_observed = list(dict_plan.get("not_observed") or []) if dict_plan else []
    detail = str(dict_plan.get("detail") or "") if dict_plan else ""
    pr_commands = list(dict_plan.get("pr_commands") or []) if dict_plan else []

    if source == SOURCE_MAPPING and commands:
        lines.append("本仓库门禁命令来自场景/模板映射，**优先于自动探测**：")
        for cmd in commands:
            lines.append(f"- `{cmd}`")
        lines.append("按上述命令执行；映射未覆盖的检查项列入 `not_observed`。")
    elif source == SOURCE_PROBE and commands:
        lines.append("已按被审 head 预探测得到本仓库可执行门禁命令，在该 head 上执行：")
        for cmd in commands:
            lines.append(f"- 门禁 `{cmd}` 在该 head 上复跑；")
        lines.append("按上述命令执行并记录 rc；执行失败按失败上报，不得静默降级。")
        if not_observed:
            lines.append("未由上述命令覆盖、需列入 `not_observed` 的检查项：")
            for item in not_observed:
                lines.append(f"- {item}")
        lines.append("本段即本 prompt 的唯一门禁口径，不得再叠加其它静态门禁清单。")
    elif source == SOURCE_DEGRADED:
        detail = detail or "not_found"
        lines.append("- 门禁入口探测未命中（"
                     f"detail={detail}）：不得执行不存在的 "
                     "`scripts/run-checks.sh`；")
        if pr_commands:
            joined = " / ".join(f"`{c}`" for c in pr_commands[:3])
            lines.append(f"  - 优先复跑 PR 描述声明的测试命令：{joined}；")
        else:
            lines.append("  - PR 描述未声明测试命令：显式记录"
                         "「未发现门禁脚本，采用 <替代验证方式>」；")
        lines.append("  - 在 `tasks complete` 的 `conclusion` 标注降级原因"
                     "（如 `gate_probe_missing: scripts/run-checks.sh`，"
                     f"本次 detail={detail}）。")
        lines.append("本仓库未由探测确认到可执行门禁 → **标准降级**：不得声称门禁通过，"
                     "命令置空并显式列出未观察项。")
        for item in not_observed:
            lines.append(f"- {item}")
    else:
        lines.append("门禁命令不得硬编码单一脚本名，按以下顺序探测，命中即用：")
        lines.append(f"1. 存在 `{RUN_CHECKS}` → `bash {RUN_CHECKS}`；")
        lines.append(
            f"2. 否则存在 `{MAKEFILE}` 且含 `lint`/`test` 目标 → 执行对应 `make`；"
            "目标缺失则继续回退；")
        lines.append(
            f"3. 否则存在 `{CHECK_ALL}` / `{CHECK_ARCH}` → 逐个执行 "
            f"`bash {CHECK_ALL}`、`python3 {CHECK_ARCH}`（存在哪个跑哪个）；")
        lines.append(f"4. 否则存在 `{CHECK_FLYWAY}` → `bash {CHECK_FLYWAY}`；")
        lines.append("5. 均无 → **标准降级**：不得声称门禁通过，命令置空并显式列出未观察项。")
    lines.extend(_RECORD_FORMAT_LINES)
    return "\n".join(lines)