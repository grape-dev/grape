from __future__ import annotations

import re

from src.kernel.failure_terms import FAILURE_WORDS_EN, FAILURE_WORDS_ZH

CATEGORY_ISSUE = "issue"
CATEGORY_QA = "qa"
CATEGORY_SRE = "sre"

CATEGORIES = (CATEGORY_ISSUE, CATEGORY_QA, CATEGORY_SRE)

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

def _distinct_hits(pattern: re.Pattern, text: str) -> list[str]:
    seen: list[str] = []
    for match in pattern.finditer(text):
        token = match.group(0).lower()
        if token not in seen:
            seen.append(token)
    return seen


def classify_comment(text, *, min_score: int = 1) -> dict:
    body = str(text or "").strip()
    out = {"category": "", "score": 0, "scores": {}, "hits": {}, "reason": ""}
    if not body:
        out["reason"] = "empty"
        return out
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
    _priority = {CATEGORY_SRE: 2, CATEGORY_QA: 1, CATEGORY_ISSUE: 0}
    ranked = sorted(scores.items(), key=lambda item: (-item[1], -_priority[item[0]]))
    top_category, top_score = ranked[0]
    if top_score < int(min_score) or top_score <= 0:
        out["reason"] = "below_min_score"
        return out
    out.update(category=top_category, score=top_score,
               reason=f"semantic:{','.join(hits[top_category][:3])}")
    return out
