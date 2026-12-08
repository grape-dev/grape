"""跨流水线移交默认指令尾句（Issue #5443）。

跨流水线移交生成给接收节点的默认指令尾句，应随目标场景 issue 节点所绑技能
自适应。历史实现固定断言「请快速复核后流转至 issue 确认 Spec」，在无 Spec
概念的复盘/评审流水线（issue 节点绑 flywheel-review 等）下会误导接收节点。

本模块集中维护「节点技能 -> 尾句语义」映射，供两条移交路径共用：
- 需求中心 ``issues/{id}/handoff``（src/domains/runtime/routes/issues.py）
- webhook ``_cross_pipeline_handoff`` 的空 context 兜底（src/domains/runtime/routes/webhook.py）

新增技能只需在 ``_SKILL_INSTRUCTION_MAP`` 追加一条，不在调用方分散硬编码。
续跑/重入（redispatch、resume）每次都会重新走这两条路径生成 context，
因此天然继承本模块的最新尾句，无需额外持久化尾句文案。
"""
from typing import Any, Iterable, Optional, TypedDict


class HandoffInstruction(TypedDict):
    """``resolve_issue_handoff_instruction`` 的返回结构。"""

    skill: str
    kind: str
    instruction: str
    mentions_spec: bool


# 映射集中维护（单一来源）。
# 每项: (技能前缀元组, 类别, 动作短语)。
# 匹配规则：技能名等于前缀，或以「前缀-」「前缀_」开头（兼容 issue-cli / issue-cli-1）。
# 类别：dev=开发类保留「确认 Spec」；review=复盘/评审类复核既有产出。
_SKILL_INSTRUCTION_MAP: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("issue", "issue-cli", "issue-advance", "org-intake-cli"), "dev", "确认 Spec"),
    (("flywheel-review", "flywheel", "review", "retro", "postmortem"),
     "review", "复核确认既有产出/结论"),
)

# 开发类技能后缀：覆盖既有场景「前缀-issue」命名（iac-issue / skill-issue / blog-issue 等）。
_DEV_SKILL_SUFFIXES: tuple[str, ...] = ("-issue", "_issue")

INSTRUCTION_PREFIX = "请快速复核后流转至 issue"
FALLBACK_PHRASE = "并按目标场景节点语义执行"


def _norm_skill(value: Any) -> str:
    return str(value or "").strip().lower()


def classify_skill(skill: Any) -> Optional[tuple[str, str]]:
    """把节点技能归一为 (类别, 动作短语)；无法判定返回 None。"""
    s = _norm_skill(skill)
    if not s:
        return None
    for prefixes, kind, phrase in _SKILL_INSTRUCTION_MAP:
        for p in prefixes:
            if s == p or s.startswith(p + "-") or s.startswith(p + "_"):
                return kind, phrase
    for suffix in _DEV_SKILL_SUFFIXES:
        if s.endswith(suffix):
            return "dev", "确认 Spec"
    return None


def issue_node_skill(nodes: Iterable[Any]) -> str:
    """从场景节点列表中取 ``tag|id == "issue"`` 节点所绑技能（id 优先）。

    id 节点存在但 skill 为空时，回退取 tag 节点的 skill（而非直接判空走兜底）。
    """
    _nodes = list(nodes or [])
    for node in _nodes:
        if isinstance(node, dict) and str(node.get("id") or "").strip().lower() == "issue":
            skill = str(node.get("skill") or "").strip()
            if skill:
                return skill
    for node in _nodes:
        if isinstance(node, dict) and str(node.get("tag") or "").strip().lower() == "issue":
            skill = str(node.get("skill") or "").strip()
            if skill:
                return skill
    return ""


def resolve_issue_handoff_instruction(nodes: Iterable[Any]) -> HandoffInstruction:
    """按目标场景节点生成移交尾句。

    返回 ``{"skill", "kind", "instruction", "mentions_spec"}``：
    - 开发类 -> ``请快速复核后流转至 issue 确认 Spec。``（原行为不回退）
    - 复盘/评审类 -> ``请快速复核后流转至 issue 复核确认既有产出/结论。``
    - 无法判定 -> ``请快速复核后流转至 issue，并按目标场景节点语义执行。``
    """
    skill = issue_node_skill(nodes)
    classified = classify_skill(skill)
    if classified is None:
        return {
            "skill": skill,
            "kind": "fallback",
            "instruction": f"{INSTRUCTION_PREFIX}，{FALLBACK_PHRASE}。",
            "mentions_spec": False,
        }
    kind, phrase = classified
    return {
        "skill": skill,
        "kind": kind,
        "instruction": f"{INSTRUCTION_PREFIX} {phrase}。",
        "mentions_spec": kind == "dev",
    }
