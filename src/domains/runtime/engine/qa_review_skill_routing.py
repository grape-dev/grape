"""Issue #6104：QA 复审技能按被审对象类型分流。

背景：qa 事件沿用场景默认技能绑定，非技能产物（纯文档 / 普通代码 PR）仍被
绑定到 ``grape-skill-validator``（skill 合规检查器）。该技能的检查清单 A–S 与
``scripts/run-checks.sh`` 门禁假设被审对象是 skill 文件或带门禁脚本的仓库，
纯文档仓既无脚本也无门禁体系，QA 只能临时偏离走查表，审查权威性下降。

本模块是纯函数层（不读写数据库、不发网络请求），供派发侧
``_enqueue_pipeline_task`` 唯一入队口调用：

- ``classify_review_target``：按显式信号 ``platform_skill`` 优先、产物类型
  （changed files 是否 skill 产物）兜底，判定目标类型 skill / generic / unknown；
- ``route_qa_review_skill``：只在目标非 skill 且当前绑定确为 skill 检查器时，
  改绑通用 PR-review 技能；技能类目标与其它通用检查技能保持原绑定不变；
- ``extract_review_signals``：从事件对象提取上述信号（事件 payload / 预取 diff）。

设计口径（Spec v1.1）：
1. ``platform_skill=false`` 显式声明优先于产物探测；
2. 缺少显式声明时以产物类型探测兜底；探测不到信号 → ``unknown``，保持原绑定
   （不因信息缺失误把技能类 PR 路由到通用流程）；
3. 仅替换检查器类技能（``SKILL_VALIDATOR_SKILLS``），不覆盖场景显式选择的其它
   专用检查技能（如架构守卫），避免分流引入场景语义回归。
"""
from __future__ import annotations

import re

#: 需要按产物类型分流的 skill 合规检查器技能名（官方 / 历史别名）。
SKILL_VALIDATOR_SKILLS = frozenset({
    "grape-skill-validator",
    "skill-validator",
    "skill-batch-validator",
})

#: 非技能产物的通用 PR-review 技能（官方 qa 技能 = PR 全生命周期审查）。
GENERIC_PR_REVIEW_SKILL = "qa"

TARGET_SKILL = "skill"
TARGET_GENERIC = "generic"
TARGET_UNKNOWN = "unknown"

REASON_PLATFORM_SKILL_FALSE = "platform_skill_false"
REASON_PLATFORM_SKILL_TRUE = "platform_skill_true"
REASON_PRODUCT_NON_SKILL = "product_non_skill"
REASON_PRODUCT_SKILL = "product_skill"
REASON_SIGNAL_MISSING = "signal_missing"
REASON_ALREADY_GENERIC = "configured_skill_already_generic"
REASON_NOT_VALIDATOR = "configured_skill_not_validator"
REASON_KEEP_SKILL_ROUTE = "target_is_skill"
REASON_ROUTED = "routed_to_generic"

_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})

#: A2A ``context`` 文本里的 ``platform_skill=true/false`` 声明（Issue #6104 复审）：
#: A2A 落库 payload 只透传白名单键，显式声明常只出现在自然语言 context，
#: 故在纯函数信号提取层兜底解析，避免 A2A 触发路径恒判 unknown。
_CONTEXT_PLATFORM_SKILL_RE = re.compile(
    r"platform_skill\s*[=:]\s*[\"']?(true|false|1|0|yes|no|on|off)\b",
    re.IGNORECASE)

_SKILL_FILE_BASENAME = "skill.md"
#: skill 目录只认仓库根 ``skills/`` 或 ``.grape/skills/``，避免 ``docs/skills/x``
#: 之类被误当 skill 产物（Issue #6104 复审：子串探测偏宽）。
_SKILL_ROOT_PREFIX = "/skills/"
_SKILL_GLOBAL_MARKER = "/.grape/skills/"
_SKILL_SUBDIR_MARKERS = ("/references/", "/scripts/", "/templates/", "/agents/")


def parse_platform_skill(value) -> bool | None:
    """解析 ``platform_skill`` 声明：True / False / None（未声明或不可解析）。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    return None


def _normalize_path(path) -> str:
    text = str(path or "").strip().replace("\\", "/")
    if text.startswith("./"):
        text = text[2:]
    return "/" + text.lstrip("/")


def is_skill_artifact_path(path) -> bool:
    """判断单个变更文件是否属于 skill 产物。

    覆盖 ``SKILL.md`` 本体、``skills|.grape/skills`` 目录下的 references /
    scripts / templates / agents 配套文件；普通业务代码与文档不计入。
    """
    normalized = _normalize_path(path)
    basename = normalized.rsplit("/", 1)[-1].lower()
    if basename == _SKILL_FILE_BASENAME:
        return True
    lowered = normalized.lower()
    # 仅仓库根 skills/ 或任意位置的 .grape/skills/ 认作 skill 目录；
    # docs/skills/... 等嵌套同名目录不算（避免误判为 skill 产物）。
    if not (lowered.startswith(_SKILL_ROOT_PREFIX)
            or _SKILL_GLOBAL_MARKER in lowered):
        return False
    return any(marker in lowered for marker in _SKILL_SUBDIR_MARKERS)


def classify_review_target(*, platform_skill=None, changed_files=None) -> tuple[str, str]:
    """判定被审对象类型。

    返回 ``(target, reason)``，target ∈ skill / generic / unknown。
    - ``platform_skill`` 显式声明优先；
    - 无声明时按 ``changed_files`` 探测：存在 skill 产物 → skill，否则 generic；
    - ``changed_files`` 为空（未取到清单）→ unknown（不误判）。
    """
    declared = parse_platform_skill(platform_skill)
    if declared is False:
        return TARGET_GENERIC, REASON_PLATFORM_SKILL_FALSE
    if declared is True:
        return TARGET_SKILL, REASON_PLATFORM_SKILL_TRUE
    if changed_files:
        files = list(changed_files)
        if any(is_skill_artifact_path(p) for p in files):
            return TARGET_SKILL, REASON_PRODUCT_SKILL
        return TARGET_GENERIC, REASON_PRODUCT_NON_SKILL
    return TARGET_UNKNOWN, REASON_SIGNAL_MISSING


def _is_validator_skill(skill_name: str) -> bool:
    return (skill_name or "").strip().lower() in SKILL_VALIDATOR_SKILLS


def route_qa_review_skill(configured_skill, *, platform_skill=None,
                          changed_files=None, generic_skill=GENERIC_PR_REVIEW_SKILL) -> dict:
    """按被审对象类型决定 QA 复审绑定技能。

    返回 ``{target, reason, configured_skill, skill_name, routed, generic_skill}``：
    - 非技能目标且当前绑定为检查器 → ``skill_name=generic_skill``、``routed=True``；
    - 非技能目标但当前绑定已是通用/专用检查技能 → 保持原绑定（``routed=False``）；
    - 技能类目标或信号缺失 → 保持原绑定（技能校验语义不变）。
    """
    configured = (configured_skill or "").strip()
    target, reason = classify_review_target(
        platform_skill=platform_skill, changed_files=changed_files)
    out = {
        "target": target,
        "reason": reason,
        "configured_skill": configured,
        "skill_name": configured,
        "routed": False,
        "generic_skill": generic_skill,
    }
    if target != TARGET_GENERIC:
        out["reason"] = REASON_KEEP_SKILL_ROUTE if target == TARGET_SKILL else reason
        return out
    if not _is_validator_skill(configured):
        if configured:
            out["reason"] = REASON_ALREADY_GENERIC
        else:
            out["reason"] = REASON_NOT_VALIDATOR
        return out
    target_skill = (generic_skill or "").strip()
    if not target_skill or target_skill == configured:
        return out
    out["skill_name"] = target_skill
    out["routed"] = True
    out["reason"] = REASON_ROUTED
    return out


def _collect_path(value, paths: list) -> None:
    if isinstance(value, dict):
        path = value.get("path") or value.get("new_path") or value.get("old_path")
        if path:
            _append_path(path, paths)
    elif isinstance(value, str):
        _append_path(value, paths)


def _append_path(path, paths: list) -> None:
    text = str(path or "").strip()
    if text and text not in paths:
        paths.append(text)


def _platform_skill_from_context(context) -> bool | None:
    """从 A2A ``context`` 文本提取 ``platform_skill=true|false`` 显式声明。

    只认显式键值写法（``platform_skill=false`` / ``platform_skill: true``），
    不做语义猜测；未命中返回 ``None``。
    """
    if not context:
        return None
    match = _CONTEXT_PLATFORM_SKILL_RE.search(str(context))
    if not match:
        return None
    text = match.group(1).lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    return None


def extract_review_signals(evt) -> dict:
    """从事件对象提取 ``platform_skill`` 与变更文件清单。

    信号来源（按优先级，均为可选）：
    - ``platform_skill``：evt 顶层 / payload 顶层 / payload.spec|requirement|spec_info；
      最后兜底解析 payload.context 文本里的 ``platform_skill=true|false`` 声明
      （A2A 落库 payload 不透传任意键，显式声明常只存在于 context）；
    - changed files：``evt["_pr_diff_files"]`` / ``payload._pr_diff_files`` /
      ``payload.files``（normalize_files 结构或字符串列表）/ ``payload.changed_files``
      （含元素为 dict 的兼容形态）。

    返回 ``{platform_skill, changed_files}``；无文件信号时 ``changed_files=None``。
    """
    evt = evt if isinstance(evt, dict) else {}
    payload = evt.get("payload")
    if not isinstance(payload, dict):
        payload = {}

    platform = evt.get("platform_skill")
    if platform is None:
        platform = payload.get("platform_skill")
    if platform is None:
        for key in ("spec", "requirement", "spec_info"):
            block = payload.get(key)
            if isinstance(block, dict) and block.get("platform_skill") is not None:
                platform = block.get("platform_skill")
                break
    if platform is None:
        platform = _platform_skill_from_context(payload.get("context"))

    paths: list = []
    for item in evt.get("_pr_diff_files") or []:
        _append_path(item, paths)
    _payload_diff = payload.get("_pr_diff_files")
    if isinstance(_payload_diff, list):
        for item in _payload_diff:
            _append_path(item, paths)

    payload_files = payload.get("files")
    if isinstance(payload_files, dict):
        for bucket in ("added", "modified", "deleted"):
            for item in payload_files.get(bucket) or []:
                _collect_path(item, paths)
    elif isinstance(payload_files, list):
        for item in payload_files:
            _collect_path(item, paths)

    for key in ("changed_files", "modified_files", "files_changed"):
        value = payload.get(key)
        if isinstance(value, list):
            for item in value:
                _collect_path(item, paths)

    return {
        "platform_skill": platform,
        "changed_files": paths or None,
    }