"""Issue #2792（#2747 子单4）A2A 前向跳步披露：skipped_nodes 计算与用户提醒文案。

背景：A2A 层按平台显式设计「不做跳步修正——agent 有权 A2A 到任意目标 agent
（含回滚）」（见 `routes/webhook.py::_advance_a2a_issue_stage`）。结果是一个
前向越站交办（如 vod 自行完成后直交 qa，跳过 issue/coding）在事件链上看不出
中间节点「被跳过」——Issue 页面只显示已执行的那一段，像是节点凭空消失。

Spec（Issue 评论 id 201190348）案 2：**零语义变更**——A2A 层维持不干预，只把
被越过的节点集合标注到事件 payload（`skipped_nodes`）并向用户提醒。案 1
（前向越站 422 拒绝）需平台决策，本模块不实现。

本模块是纯函数层（无 DB / 无网络 / 无日志），让「哪些节点算被跳过」这条唯一
有分支的规则可以被单独测试，端点只做连线：

    skipped = compute_skipped_nodes(nodes, current_stage, target_agent)
    payload = attach_skipped_nodes(payload, skipped)      # 空集合不落键
    notice  = build_skipped_nodes_notice(...)             # 空集合返回空串

判定口径（每条都是 Spec 的护栏）：
- 只有「目标位于当前节点之后且不相邻」才算跳步；
- 目标在前（qa→coding 打回、qa→vod 重派）属合法回滚，恒返回空；
- 当前阶段无法解析（空 / pending_review / done / 不在场景内）→ 降级为空
  （Spec 风险缓解：无法解析时按「不标注」降级，不影响交办）；
- 场景节点显式 `skip` 声明（configs/pipelines.json 中 blog-publish 的
  coding→sre 跳过 qa）是场景设计内跳步，不算异常，不标注。

Issue #5183 增补（合法跳步白名单）：部署/发布类前向跳步（`issue→sre` 且
Issue 命中 deploy 标签/标题，或场景已声明该 next/skip 路径）仍照常标注
`skipped_nodes` 落事件链，但**不再发用户提醒评论**；非部署类 `issue→sre`
（无 deploy 证据）与其它非法前向跳步（如 vod→qa）提醒行为不变。
"""
from __future__ import annotations

import re

__all__ = [
    "REJECT_FORWARD_SKIP",
    "compute_skipped_nodes",
    "is_deploy_class",
    "is_legal_forward_skip",
    "attach_skipped_nodes",
    "build_skipped_nodes_notice",
]

SKIPPED_NODES_FIELD = "skipped_nodes"

#: Issue #5183：部署/发布类合法前向跳步的标签/标题线索（大小写不敏感）。
#: 按词边界匹配，避免 `undeploy`/`no-deploy`/`release notes` 这类非部署
#: 语义被过宽子串误命中；CJK 关键词同样排除「发布说明」等文档语义。
_DEPLOY_CLASS_PATTERNS = (
    re.compile(r"(?<![a-z0-9_-])deploy(?:ment)?(?![a-z0-9_])"),
    re.compile(
        r"(?<![a-z0-9_-])release(?![a-z0-9_]|[-\s]*(?:notes?|说明|备注))"),
    re.compile(r"(?<![a-z0-9_-])publish(?![a-z0-9_])"),
    re.compile(r"发布(?![说明备注])"),
    re.compile(r"部署"),
    re.compile(r"上线"),
)

#: 部署类合法跳步的目标节点（部署/发布落点）。
DEPLOY_TARGET_AGENTS = ("sre",)

#: Issue #2792 案 1 开关位（A2A 前向越站拒绝）——**默认关闭**，本期零语义变更。
#:
#: Spec 明确案 1「语义收窄需平台决策，本 Spec 不实现；实现时预留开关位」。开关放在
#: 这里而不是端点里，是为了让「要不要拒绝」成为一处可指认的平台决策，而跳步集合的
#: 计算口径（`compute_skipped_nodes`）在两种案下完全复用：采纳案 1 只需把本常量改为
#: True（端点据此把非空 `skipped_nodes` 转成 422 拒绝），不必再算一遍差集。
#: 回滚方向（`qa→coding` 等）在两案下都不受限制。
REJECT_FORWARD_SKIP = False


def _node_ids(nodes) -> list:
    """场景节点 id 序列（保持 pipelines.json 的声明顺序 = 流水线正序）。"""
    ids = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        _id = str(node.get("id") or "").strip()
        if _id:
            ids.append(_id)
    return ids


def _declared_skips(nodes, node_id: str) -> set:
    """当前节点显式声明的 `skip` 列表（场景设计内跳步，不算异常跳步）。"""
    for node in nodes or []:
        if isinstance(node, dict) and str(node.get("id") or "").strip() == node_id:
            declared = node.get("skip") or []
            if isinstance(declared, str):
                declared = [declared]
            return {str(x).strip() for x in declared if str(x).strip()}
    return set()


def compute_skipped_nodes(nodes, current_stage: str, target_agent: str) -> list:
    """计算前向跳步集合：当前节点与目标节点之间被越过的节点 id（正序）。

    - `nodes`：场景节点列表（`[{"id": ..., "next": ..., "skip": [...]}]`），
      来自 `_scene_node_check` 已读取的同一份场景配置；
    - `current_stage`：Issue 当前归属阶段（`get_issue_stage` 的 stage）；
    - `target_agent`：本次 A2A 的目标 agent。

    返回被跳过的节点 id 列表；非前向越站 / 不可解析 / 全部为声明内跳步时返回 []。
    """
    ids = _node_ids(nodes)
    current = str(current_stage or "").strip()
    target = str(target_agent or "").strip()
    if not ids or not current or not target or current == target:
        return []
    if current not in ids or target not in ids:
        return []
    current_idx, target_idx = ids.index(current), ids.index(target)
    if target_idx <= current_idx:
        # 回滚 / 重派 / 同节点：不是前向跳步，语义与现状一致（不标注）
        return []
    declared = _declared_skips(nodes, current)
    return [nid for nid in ids[current_idx + 1:target_idx] if nid not in declared]


def is_deploy_class(labels, issue_title: str = "") -> bool:
    """Issue 是否属部署/发布类（标签与标题任一命中即算，无优先级）。

    标签和标题都做部署类关键词匹配（大小写不敏感、按词边界收紧），任一命中
    即返回 True；调用方可在标签已命中时跳读标题。
    """
    tokens: list = []
    for item in labels or []:
        tokens.append(str(item or "").lower())
    if str(issue_title or "").strip():
        tokens.append(str(issue_title).lower())
    for token in tokens:
        for pattern in _DEPLOY_CLASS_PATTERNS:
            if pattern.search(token):
                return True
    return False


def is_legal_forward_skip(nodes, current_stage: str, target_agent: str,
                          labels=(), issue_title: str = "") -> bool:
    """Issue #5183：判断一次前向跳步是否属「合法跳步白名单」。

    判定口径（Spec 期望①：`issue→sre` **且** Issue 判定为 deploy 类，或场景已
    声明该 next/skip 路径）：
    1. 场景节点 `next/skip` 声明：当前节点已显式声明越过中间节点 → 合法；
    2. Issue 类别/标签（`deploy`/`发布` 等）命中且目标为部署落点 sre → 合法；
    3. 上述 deploy 证据为必要条件：`issue→sre` 组合本身不再无条件豁免——
       非部署类 Issue 直接 issue→sre 属前向越站，仍保留提醒（避免过度抑制）。

    只对「目标位于当前之后且不相邻」的前向跳步生效；回滚/相邻顺推/不可解析
    一律返回 False（与 `compute_skipped_nodes` 口径一致，回滚零回归）。
    调用方据此决定**是否发用户提醒评论**——`skipped_nodes` 仍照常落事件链，
    合法跳步只是不再产生用户可见噪声。
    """
    ids = _node_ids(nodes)
    current = str(current_stage or "").strip()
    target = str(target_agent or "").strip()
    if not ids or not current or not target or current == target:
        return False
    if current not in ids or target not in ids:
        return False
    current_idx, target_idx = ids.index(current), ids.index(target)
    if target_idx <= current_idx:
        return False
    if target_idx == current_idx + 1:
        # 相邻顺推不是跳步
        return False
    declared = _declared_skips(nodes, current)
    intervening = [nid for nid in ids[current_idx + 1:target_idx]
                   if nid not in declared]
    if not intervening:
        # 场景声明内跳步：全部越站节点都被当前节点显式跳过
        return True
    if target in DEPLOY_TARGET_AGENTS and is_deploy_class(labels, issue_title):
        # Issue 类别/标签判定：deploy 类交办部署落点（issue→sre 同样需此证据）
        return True
    return False


def attach_skipped_nodes(payload: dict, skipped_nodes) -> dict:
    """把跳步集合并入事件 payload；空集合不落键（Spec：缺省不写空数组）。

    返回新 dict，不改写入参：payload 在 a2a 端点内会被多处复用（幂等指纹、
    排队入队、事件落库），就地改写会让先算出来的指纹与落库内容不一致。
    """
    out = dict(payload or {})
    cleaned = [str(n).strip() for n in (skipped_nodes or []) if str(n).strip()]
    if cleaned:
        out[SKIPPED_NODES_FIELD] = cleaned
    return out


def build_skipped_nodes_notice(issue_number, target_agent: str,
                               skipped_nodes, scene_id: str = "") -> str:
    """生成 Issue 侧用户提醒文案；无跳步时返回空串（调用方据此决定不发评论）。

    提醒必须让用户一眼看清「哪张单、跳到了谁、中间漏了哪些节点、现在的后果」，
    否则标注只对读 payload 的人有意义。
    """
    cleaned = [str(n).strip() for n in (skipped_nodes or []) if str(n).strip()]
    if not cleaned:
        return ""
    target = str(target_agent or "").strip()
    scene_part = f"（场景 `{scene_id}`）" if str(scene_id or "").strip() else ""
    nodes_part = " → ".join(cleaned)
    return (
        f"⚠️ A2A 前向跳步提醒{scene_part}：本次交办直接派给 `{target}`，"
        f"跳过了中间节点 `{nodes_part}`。\n\n"
        f"- 被跳过的节点本轮未执行，其结论/产物不会出现在事件链上；\n"
        f"- 跳步已被如实标注在事件 payload 的 `skipped_nodes` 上，"
        f"回滚/重派路径不受影响；\n"
        f"- 如需补齐，请对 `{target}` 之前被跳过的节点单独发起 A2A，"
        f"或待平台决策后启用前向越站拒绝（Spec 案 1）。\n\n"
        f"_Issue #{issue_number} · auto reported by grape A2A_\n"
    )