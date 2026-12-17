"""评论语义路由（Issue #6466）。

评论按内容语义分流而不是按当前阶段硬派：需求类回 issue、缺陷类回 qa、
环境类回 sre。阶段矩阵仍是兜底——本模块在语义有明确类别时给出类别，调用方
据此覆盖阶段结论，避免把评论派给已终态的节点形成死路。

语义只做确定性词面判定，不做模型推理：同一评论在任意节点上得到同一结论，
可复现、可审计。
"""
from __future__ import annotations

import re

from src.kernel.failure_terms import FAILURE_WORDS_EN, FAILURE_WORDS_ZH

CATEGORY_ISSUE = "issue"
CATEGORY_QA = "qa"
CATEGORY_SRE = "sre"

CATEGORIES = (CATEGORY_ISSUE, CATEGORY_QA, CATEGORY_SRE)

# 显式前缀（如``[缺陷]``/``【环境】``）是最强信号：作者已经声明了意图。
_EXPLICIT_RE = re.compile(
    r"^\s*[\[【]\s*(需求|功能|缺陷|bug|环境|部署|运维)\s*[\]】]",
    re.IGNORECASE)

_WORD_RE = {
    CATEGORY_ISSUE: re.compile(
        r"需求|功能|新增|增加|支持|希望|建议|优化|调整|改造|补充|细化|"
        r"文案|交互|界面|改版|策划|方案|feature|enhancement|requirement|"
        r"proposal|user\s*story",
        re.IGNORECASE),
    CATEGORY_QA: re.compile(
        r"报错|报障|异常|闪退|复现|不生效|无效|无法|不能|回归|broken|error|"
        + FAILURE_WORDS_EN + r"|" + FAILURE_WORDS_ZH,
        re.IGNORECASE),
    CATEGORY_SRE: re.compile(
        r"部署|环境|配置|权限|证书|令牌|密钥|服务|重启|发布|运维|网络|磁盘|"
        r"端口|集群|流水线|引擎|回滚|监控|告警|证书过期|token|"
        r"deploy|environment|infra|rollback|terraform|kubernetes|k8s|"
        r"pipeline|runtime|timeout",
        re.IGNORECASE),
}

# 词面出现次数不是强度：同一词重复不构成更强意图；按类别取唯一命中词数。
def _distinct_hits(pattern: re.Pattern, text: str) -> list[str]:
    seen: list[str] = []
    for match in pattern.finditer(text):
        token = match.group(0).lower()
        if token not in seen:
            seen.append(token)
    return seen


def classify_comment(text, *, min_score: int = 1) -> dict:
    """把评论正文归类为 issue/qa/sre。

    返回 ``{"category", "score", "scores", "hits", "reason"}``；无明确类别时
    ``category`` 为空串（调用方保持阶段矩阵结论）。显式前缀直接定类，权重足以
    压过正文关键词；无前缀时取最高分，最高分需达到 ``min_score``，同分按固定
    优先级定序（环境 > 缺陷 > 需求）。
    """
    body = str(text or "").strip()
    out = {"category": "", "score": 0, "scores": {}, "hits": {}, "reason": ""}
    if not body:
        out["reason"] = "empty"
        return out
    # 命令与审批结论没有业务语义，交给既有指令通道处理。
    if body.startswith("/") or len(body) < 3:
        out["reason"] = "command_or_too_short"
        return out

    scores = {category: 0 for category in CATEGORIES}
    hits = {category: [] for category in CATEGORIES}
    explicit = _EXPLICIT_RE.match(body)
    if explicit:
        token = explicit.group(1).strip().lower()
        if token in ("需求", "功能"):
            scores[CATEGORY_ISSUE] += 5
        elif token in ("缺陷", "bug"):
            scores[CATEGORY_QA] += 5
        else:
            scores[CATEGORY_SRE] += 5

    for category in CATEGORIES:
        found = _distinct_hits(_WORD_RE[category], body)
        hits[category] = found
        scores[category] += len(found)

    out["scores"] = scores
    out["hits"] = hits
    # 同分时按「环境 > 缺陷 > 需求」定序：「部署失败」是环境事件而非通用缺陷，
    # 「功能失败」是缺陷而非需求；确定性定序避免同一评论在不同轮次漂移。
    _priority = {CATEGORY_SRE: 2, CATEGORY_QA: 1, CATEGORY_ISSUE: 0}
    ranked = sorted(scores.items(), key=lambda item: (-item[1], -_priority[item[0]]))
    top_category, top_score = ranked[0]
    if top_score < int(min_score) or top_score <= 0:
        out["reason"] = "below_min_score"
        return out
    out.update(category=top_category, score=top_score,
               reason=f"semantic:{','.join(hits[top_category][:3])}")
    return out