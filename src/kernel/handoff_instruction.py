"""跨流水线移交默认指令尾句。

跨流水线移交生成给接收节点的默认指令尾句，随目标场景自适应：
- 场景显式声明交办模板（默认 / 案例测评类）时按声明选择；
- 未声明时按目标场景 issue 节点所绑技能分类回退。

本模块集中维护尾句模板，供两条移交路径共用：
- 需求中心 ``issues/{id}/handoff``（src/domains/runtime/routes/issues.py）
- webhook ``_cross_pipeline_handoff`` 的空 context 兜底（src/domains/runtime/routes/webhook.py）

续跑/重入（redispatch、resume）每次都会重新走这两条路径生成 context，
因此天然继承本模块的最新尾句。场景显式模板来自 ``advanced_options``：
``a2a_tail_template``（default / case_eval）优先，其次 ``evaluation_type``；
场景未声明时读取其 issue 节点的 ``evaluation_type``。模板变化只影响尾句，
不改变业务正文（见 ``strip_instruction_tail``，``a2a_context_key`` 计算去重键前
先剥离尾段，避免模板调整改变同源去重判定）。
"""
from collections.abc import Iterable
from typing import Any, TypedDict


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

# 案例测评类模板（Issue #7085）：场景显式声明时替换默认尾句。
DEFAULT_TEMPLATE = "default"
CASE_EVAL_TEMPLATE = "case_eval"
CASE_EVAL_INSTRUCTION = "请完成三查门控并下发执行动作单 / A2A coding"

# 场景可声明的模板取值（写入校验与解析共用同一来源）。
HANDOFF_TEMPLATE_VALUES: frozenset[str] = frozenset({DEFAULT_TEMPLATE, CASE_EVAL_TEMPLATE})
HANDOFF_EVALUATION_TYPES: frozenset[str] = frozenset({CASE_EVAL_TEMPLATE})

# 开发类尾句前随之下发的 Spec 参考片段前缀（见 webhook 空 context 兜底）。
SPEC_REFERENCE_MARKER = "Spec 参考: "

# 场景显式声明模板的键（advanced_options 与 issue 节点均可）。
# 同一项上 a2a_tail_template 优先于 evaluation_type；两者取值只有 default / case_eval。
_TEMPLATE_KEY = "a2a_tail_template"
_EVAL_TYPE_KEY = "evaluation_type"


def _phrased_instruction(phrase: str) -> str:
    return f"{INSTRUCTION_PREFIX} {phrase}。"


def _fallback_instruction() -> str:
    return f"{INSTRUCTION_PREFIX}，{FALLBACK_PHRASE}。"


def _norm_skill(value: Any) -> str:
    return str(value or "").strip().lower()


def _norm_template(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_")


def classify_skill(skill: Any) -> tuple[str, str] | None:
    """把节点技能归一为 (类别, 动作短语)；无法判定返回 None。"""
    s = _norm_skill(skill)
    if not s:
        return None
    for prefixes, kind, phrase in _SKILL_INSTRUCTION_MAP:
        for p in prefixes:
            if s == p or s.startswith((p + "-", p + "_")):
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


def _declared_template(source: Any) -> str | None:
    """``source`` 显式声明的模板字符串；未声明返回 None。

    显式 ``a2a_tail_template`` 优先于 ``evaluation_type``：声明 default 后，
    同一项上的评测类型不再改写结果。
    """
    if not isinstance(source, dict):
        return None
    explicit = _norm_template(source.get(_TEMPLATE_KEY))
    if explicit:
        return explicit
    if _norm_template(source.get(_EVAL_TYPE_KEY)) == CASE_EVAL_TEMPLATE:
        return CASE_EVAL_TEMPLATE
    return None


def _issue_node_declaration(nodes: Iterable[Any]) -> str | None:
    """issue 节点的模板声明（id 优先，其次 tag；无声明继续找下一个）。"""
    _nodes = list(nodes or [])
    for key in ("id", "tag"):
        for node in _nodes:
            if not isinstance(node, dict):
                continue
            if str(node.get(key) or "").strip().lower() != "issue":
                continue
            declared = _declared_template(node)
            if declared is not None:
                return declared
    return None


def _scene_declares_case_eval(advanced_options: Any, nodes: Iterable[Any]) -> bool:
    """场景是否显式声明案例测评类（高级选项声明优先于 issue 节点声明）。"""
    declared = _declared_template(advanced_options)
    if declared is not None:
        return declared == CASE_EVAL_TEMPLATE
    return _issue_node_declaration(nodes) == CASE_EVAL_TEMPLATE


def resolve_issue_handoff_instruction(
        nodes: Iterable[Any],
        advanced_options: Any = None) -> HandoffInstruction:
    """按目标场景生成移交尾句。

    返回 ``{"skill", "kind", "instruction", "mentions_spec"}``：
    - 场景显式案例测评类 -> ``请完成三查门控并下发执行动作单 / A2A coding``；
    - 开发类 -> ``请快速复核后流转至 issue 确认 Spec。``
    - 复盘/评审类 -> ``请快速复核后流转至 issue 复核确认既有产出/结论。``
    - 无法判定 -> ``请快速复核后流转至 issue，并按目标场景节点语义执行。``
    """
    skill = issue_node_skill(nodes)
    if _scene_declares_case_eval(advanced_options, nodes):
        return {
            "skill": skill,
            "kind": CASE_EVAL_TEMPLATE,
            "instruction": CASE_EVAL_INSTRUCTION,
            "mentions_spec": False,
        }
    classified = classify_skill(skill)
    if classified is None:
        return {
            "skill": skill,
            "kind": "fallback",
            "instruction": _fallback_instruction(),
            "mentions_spec": False,
        }
    kind, phrase = classified
    return {
        "skill": skill,
        "kind": kind,
        "instruction": _phrased_instruction(phrase),
        "mentions_spec": kind == "dev",
    }


def spec_reference(spec_ref: Any) -> str:
    """webhook 兜底正文里随开发类尾句下发的 Spec 参考片段。"""
    return f"{SPEC_REFERENCE_MARKER}{spec_ref}。"


def instruction_templates() -> tuple[str, ...]:
    """模块已知的全部尾句模板（供去重键剥离，集中维护不漂移）。"""
    phrases = {phrase for _, _, phrase in _SKILL_INSTRUCTION_MAP}
    return tuple(
        [_phrased_instruction(phrase) for phrase in sorted(phrases)]
        + [_fallback_instruction(), CASE_EVAL_INSTRUCTION]
    )


def _strip_spec_reference(body: str) -> str:
    """剥离紧跟尾句前的 ``Spec 参考: <ref>。`` 片段。

    该片段只随开发类模板下发；换模板后不再出现，若留在业务正文里会让同源交办
    得到不同的去重键。仅当它自成最后一段（段内无句末标点）时剥离，避免误删正文
    中段引用。
    """
    marker = body.rfind(SPEC_REFERENCE_MARKER)
    if marker < 0 or not body.endswith("。"):
        return body
    if "。" in body[marker + len(SPEC_REFERENCE_MARKER):-1]:
        return body
    return body[:marker]


def strip_instruction_tail(context: str) -> str:
    """剥离 context 末尾已知模板尾句，返回业务正文。

    去重键以业务正文为准：同一业务上下文换模板后仍应命中原交办（Issue #7085）。
    开发类模板会在尾句前插入 Spec 参考片段，一并剥离。
    """
    text = str(context or "")
    for template in instruction_templates():
        if text.endswith(template):
            return _strip_spec_reference(text[:-len(template)])
    return text
