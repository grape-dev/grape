from collections.abc import Iterable
from typing import Any, TypedDict


class HandoffInstruction(TypedDict):

    skill: str
    kind: str
    instruction: str
    mentions_spec: bool


_SKILL_INSTRUCTION_MAP: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("issue", "issue-cli", "issue-advance", "org-intake-cli"), "dev", "确认 Spec"),
    (("flywheel-review", "flywheel", "review", "retro", "postmortem"),
     "review", "复核确认既有产出/结论"),
)

_DEV_SKILL_SUFFIXES: tuple[str, ...] = ("-issue", "_issue")

INSTRUCTION_PREFIX = "请快速复核后流转至 issue"
FALLBACK_PHRASE = "并按目标场景节点语义执行"

DEFAULT_TEMPLATE = "default"
CASE_EVAL_TEMPLATE = "case_eval"
CASE_EVAL_INSTRUCTION = "请完成三查门控并下发执行动作单 / A2A coding"

HANDOFF_TEMPLATE_VALUES: frozenset[str] = frozenset({DEFAULT_TEMPLATE, CASE_EVAL_TEMPLATE})
HANDOFF_EVALUATION_TYPES: frozenset[str] = frozenset({CASE_EVAL_TEMPLATE})

SPEC_REFERENCE_MARKER = "Spec 参考: "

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
    if not isinstance(source, dict):
        return None
    explicit = _norm_template(source.get(_TEMPLATE_KEY))
    if explicit:
        return explicit
    if _norm_template(source.get(_EVAL_TYPE_KEY)) == CASE_EVAL_TEMPLATE:
        return CASE_EVAL_TEMPLATE
    return None


def _issue_node_declaration(nodes: Iterable[Any]) -> str | None:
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
    declared = _declared_template(advanced_options)
    if declared is not None:
        return declared == CASE_EVAL_TEMPLATE
    return _issue_node_declaration(nodes) == CASE_EVAL_TEMPLATE


def resolve_issue_handoff_instruction(
        nodes: Iterable[Any],
        advanced_options: Any = None) -> HandoffInstruction:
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
    return f"{SPEC_REFERENCE_MARKER}{spec_ref}。"


def instruction_templates() -> tuple[str, ...]:
    phrases = {phrase for _, _, phrase in _SKILL_INSTRUCTION_MAP}
    return tuple(
        [_phrased_instruction(phrase) for phrase in sorted(phrases)]
        + [_fallback_instruction(), CASE_EVAL_INSTRUCTION]
    )


def _strip_spec_reference(body: str) -> str:
    marker = body.rfind(SPEC_REFERENCE_MARKER)
    if marker < 0 or not body.endswith("。"):
        return body
    if "。" in body[marker + len(SPEC_REFERENCE_MARKER):-1]:
        return body
    return body[:marker]


def strip_instruction_tail(context: str) -> str:
    text = str(context or "")
    for template in instruction_templates():
        if text.endswith(template):
            return _strip_spec_reference(text[:-len(template)])
    return text
