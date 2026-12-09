"""复盘素材聚合与报告标注（Issue #5416）。

为 intake / 复盘链路提供统一的四类素材聚合：Issue / PR / 事件 / 技能。
含 PR 号的链路追加 PR 评论与事件 detail 两路拉取；缺失类别生成显式提示；
每条结论必须声明素材来源，报告统一渲染来源标注。

本模块只依赖标准库，取数由调用方注入 fetcher，便于各 intake 复用同一实现。
"""
from __future__ import annotations

import os

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

# 数值口径（架构守护 B2 占位法，policy bound 非实测最终值）：
#   _CLIP_BODY_LIMIT=20000 <undecided: 需要评论/事件 detail 正文字节数分布（p95）实测
#     来收敛（超限静默截断，影响素材召回面）>
#   _CLIP_TITLE_LIMIT=500 <undecided: 需要标题长度分布（p95）实测>
#   _CLIP_SUMMARY_LIMIT=2000 <undecided: 需要摘要字段长度分布（p95）实测>
#   _CLIP_DETAIL_SUMMARY_LIMIT=4000 <undecided: 需要事件 detail 摘要长度分布实测>
#   _CLIP_DETAIL_TITLE_LIMIT=1000 <undecided: 需要事件 detail 标题长度分布实测>
# 已有 env override（GRAPE_REVIEW_CLIP_*），测量到位后收敛最终值
# （见 docs/issue-5416/pending-values.md）。


# 注：与 failure_phrasing._env_int / event_store._env_int 为同口径三副本；
# 仓库既有约定是每文件本地小 helper（全库 ~20 处同形），跨文件抽公共件收益小
# 且会新增横切 import，故不复用、保持本地。
def _clip_env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except Exception:
        return default


_CLIP_BODY_LIMIT = _clip_env_int("GRAPE_REVIEW_CLIP_BODY", 20000)
_CLIP_TITLE_LIMIT = _clip_env_int("GRAPE_REVIEW_CLIP_TITLE", 500)
_CLIP_SUMMARY_LIMIT = _clip_env_int("GRAPE_REVIEW_CLIP_SUMMARY", 2000)
_CLIP_DETAIL_SUMMARY_LIMIT = _clip_env_int("GRAPE_REVIEW_CLIP_DETAIL_SUMMARY", 4000)
_CLIP_DETAIL_TITLE_LIMIT = _clip_env_int("GRAPE_REVIEW_CLIP_DETAIL_TITLE", 1000)

SOURCE_ISSUE_DETAIL = "issue_detail"
SOURCE_ISSUE_COMMENT = "issue_comment"
SOURCE_PR_DETAIL = "pr_detail"
SOURCE_PR_COMMENT = "pr_comment"
SOURCE_EVENT_DETAIL = "event_detail"
SOURCE_SKILL_DOC = "skill_doc"

SOURCE_LABELS: dict[str, str] = {
    SOURCE_ISSUE_DETAIL: "issue 详情",
    SOURCE_ISSUE_COMMENT: "issue 评论",
    SOURCE_PR_DETAIL: "PR 详情",
    SOURCE_PR_COMMENT: "PR 评论",
    SOURCE_EVENT_DETAIL: "事件 detail",
    SOURCE_SKILL_DOC: "技能文档",
}

CATEGORY_LABELS: dict[str, str] = {
    "issue": "Issue",
    "pr": "PR",
    "event": "事件",
    "skill": "技能",
}

ALLOWED_CONCLUSION_SOURCES = frozenset(SOURCE_LABELS)

CONCLUSION_TEXT_REQUIRED = "CONCLUSION_TEXT_REQUIRED"
CONCLUSION_SOURCE_REQUIRED = "CONCLUSION_SOURCE_REQUIRED"
CONCLUSION_SOURCE_UNKNOWN = "CONCLUSION_SOURCE_UNKNOWN"


class ReviewMaterialError(ValueError):
    """素材/结论校验失败（带稳定错误码，供 API 层转 400）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class MaterialItem:
    source: str
    ref: str = ""
    author: str = ""
    title: str = ""
    body: str = ""
    summary: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS.get(self.source, self.source)

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "source_label": self.source_label,
            "ref": self.ref,
            "author": self.author,
            "title": self.title,
            "body": self.body,
            "summary": self.summary,
            "extra": self.extra,
        }


@dataclass(frozen=True)
class MissingMaterial:
    category: str
    source: str
    message: str
    affects: tuple[str, ...]
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "category": self.category,
            "category_label": CATEGORY_LABELS.get(self.category, self.category),
            "source": self.source,
            "source_label": SOURCE_LABELS.get(self.source, self.source),
            "message": self.message,
            "affects": list(self.affects),
            "error": self.error,
        }


@dataclass(frozen=True)
class ReviewMaterialBundle:
    repository: str
    issue_number: int
    pr_number: int | None
    event_seq: int | None
    pr_chain: bool
    items: tuple[MaterialItem, ...]
    missing: tuple[MissingMaterial, ...]

    def items_for(self, source: str) -> tuple[MaterialItem, ...]:
        return tuple(item for item in self.items if item.source == source)

    def has(self, source: str) -> bool:
        return any(item.source == source for item in self.items)

    def to_dict(self) -> dict:
        sources: dict[str, dict] = {}
        for source, label in SOURCE_LABELS.items():
            items = self.items_for(source)
            sources[source] = {
                "label": label,
                "present": bool(items),
                "count": len(items),
                "items": [item.to_dict() for item in items],
            }
        return {
            "repository": self.repository,
            "issue_number": self.issue_number,
            "pr_number": self.pr_number,
            "event_seq": self.event_seq,
            "pr_chain": self.pr_chain,
            "material_count": len(self.items),
            "sources": sources,
            "missing": [entry.to_dict() for entry in self.missing],
        }


@dataclass(frozen=True)
class Conclusion:
    text: str
    sources: tuple[str, ...]
    source_labels: tuple[str, ...]
    annotated_text: str

    def to_dict(self) -> dict:
        return {
            "text": self.text,
            "sources": list(self.sources),
            "source_labels": list(self.source_labels),
            "annotated_text": self.annotated_text,
        }


def _author_of(raw: Mapping[str, Any]) -> str:
    for key in ("user", "author"):
        value = raw.get(key)
        if isinstance(value, Mapping):
            for name_key in ("login", "username", "name"):
                name = value.get(name_key)
                if name:
                    return str(name)
        elif value:
            return str(value)
    return ""


def _id_of(raw: Mapping[str, Any]) -> str:
    for key in ("id", "note_id", "seq"):
        value = raw.get(key)
        if value not in (None, ""):
            return str(value)
    return ""


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _clip(value: Any, limit: int = _CLIP_BODY_LIMIT) -> str:
    text = _as_text(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _call(fetcher: Callable[[], Any] | None) -> tuple[Any, str]:
    if fetcher is None:
        return None, "未提供拉取器"
    try:
        return fetcher(), ""
    except Exception as exc:  # noqa: BLE001 - 缺失一律转显式提示，不静默跳过
        return None, f"{type(exc).__name__}: {exc}"


def _normalize_comments(raw: Any, source: str) -> list[MaterialItem]:
    if not isinstance(raw, (list, tuple)):
        return []
    items: list[MaterialItem] = []
    for one in raw:
        if not isinstance(one, Mapping):
            continue
        items.append(MaterialItem(
            source=source,
            ref=_id_of(one),
            author=_author_of(one),
            title=_clip(one.get("title"), _CLIP_TITLE_LIMIT),
            body=_clip(one.get("body")),
            summary=_clip(one.get("summary"), _CLIP_SUMMARY_LIMIT),
            extra=dict(one),
        ))
    return items


def _normalize_detail(raw: Any, source: str, fallback_ref: str = "") -> MaterialItem | None:
    if not isinstance(raw, Mapping) or not raw:
        return None
    body = _clip(raw.get("body") or raw.get("result"))
    summary = _clip(raw.get("summary") or raw.get("result"), _CLIP_DETAIL_SUMMARY_LIMIT)
    return MaterialItem(
        source=source,
        ref=_id_of(raw) or fallback_ref,
        author=_author_of(raw),
        title=_clip(raw.get("title"), _CLIP_DETAIL_TITLE_LIMIT),
        body=body,
        summary=summary,
        extra=dict(raw),
    )


def _normalize_skills(raw: Any) -> list[MaterialItem]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
    items: list[MaterialItem] = []
    for one in raw:
        if isinstance(one, Mapping):
            name = _as_text(one.get("name") or one.get("skill") or one.get("path"))
            content = _as_text(one.get("content") or one.get("body"))
            items.append(MaterialItem(
                source=SOURCE_SKILL_DOC,
                ref=_as_text(one.get("path") or name),
                author="",
                title=name,
                body=_clip(content),
                summary=_clip(content, _CLIP_SUMMARY_LIMIT),
                extra=dict(one),
            ))
        elif one:
            items.append(MaterialItem(
                source=SOURCE_SKILL_DOC,
                title=_as_text(one),
                body=_clip(one),
                summary=_clip(one, _CLIP_SUMMARY_LIMIT),
            ))
    return items


def _missing(category: str, source: str, message: str,
             affects: Sequence[str], error: str = "") -> MissingMaterial:
    return MissingMaterial(category=category, source=source, message=message,
                           affects=tuple(affects), error=error)


def collect_review_materials(
    *,
    repository: str,
    issue_number: int,
    pr_number: int | None = None,
    event_seq: int | None = None,
    fetch_issue_detail: Callable[[], Any],
    fetch_issue_comments: Callable[[], Any],
    fetch_pr_detail: Callable[[], Any] | None = None,
    fetch_pr_comments: Callable[[], Any] | None = None,
    fetch_event_detail: Callable[[], Any] | None = None,
    skill_docs: Sequence[Mapping[str, Any]] | None = None,
) -> ReviewMaterialBundle:
    """按链路是否含 PR 聚合四类素材，缺失类别输出显式提示。

    - 无 PR：只取 Issue 详情/评论 + 技能文档，不调用 PR/事件拉取器（行为不变）。
    - 含 PR：追加 PR 详情/评论 + 事件 detail 两路。
    """
    pr_chain = pr_number is not None
    items: list[MaterialItem] = []
    missing: list[MissingMaterial] = []

    raw_issue, issue_err = _call(fetch_issue_detail)
    issue_item = _normalize_detail(raw_issue, SOURCE_ISSUE_DETAIL, str(issue_number))
    if issue_item is None:
        missing.append(_missing(
            "issue", SOURCE_ISSUE_DETAIL,
            "缺少 Issue 详情素材（issues detail）：影响问题背景/需求描述类结论",
            ("问题背景/需求描述",), issue_err))
    else:
        items.append(issue_item)

    raw_issue_comments, issue_comments_err = _call(fetch_issue_comments)
    issue_comments = _normalize_comments(raw_issue_comments, SOURCE_ISSUE_COMMENT)
    if not issue_comments:
        missing.append(_missing(
            "issue", SOURCE_ISSUE_COMMENT,
            "缺少 Issue 评论素材（issues comments list）：影响需求讨论/澄清类结论",
            ("需求讨论/澄清",), issue_comments_err))
    else:
        items.extend(issue_comments)

    skill_items = _normalize_skills(skill_docs)
    if not skill_items:
        missing.append(_missing(
            "skill", SOURCE_SKILL_DOC,
            "缺少技能素材（SKILL 文档）：影响流程规范/技能约定类结论",
            ("流程规范/技能约定",), ""))
    else:
        items.extend(skill_items)

    if pr_chain:
        raw_pr, pr_err = _call(fetch_pr_detail)
        pr_item = _normalize_detail(raw_pr, SOURCE_PR_DETAIL, str(pr_number))
        if pr_item is not None:
            items.append(pr_item)

        raw_pr_comments, pr_comments_err = _call(fetch_pr_comments)
        pr_comments = _normalize_comments(raw_pr_comments, SOURCE_PR_COMMENT)
        if not pr_comments:
            missing.append(_missing(
                "pr", SOURCE_PR_COMMENT,
                "缺少 PR 评论素材（pulls comments list）：影响 QA 审查结论/代码变更讨论",
                ("QA 审查结论", "代码变更讨论"),
                pr_comments_err or pr_err))
        else:
            items.extend(pr_comments)

        raw_event, event_err = _call(fetch_event_detail)
        event_item = _normalize_detail(raw_event, SOURCE_EVENT_DETAIL, str(event_seq or ""))
        if event_item is None:
            missing.append(_missing(
                "event", SOURCE_EVENT_DETAIL,
                "缺少事件 detail 素材（events detail）：影响执行过程/异常分析类结论",
                ("执行过程/异常分析",), event_err))
        else:
            items.append(event_item)

    return ReviewMaterialBundle(
        repository=repository,
        issue_number=issue_number,
        pr_number=pr_number,
        event_seq=event_seq,
        pr_chain=pr_chain,
        items=tuple(items),
        missing=tuple(missing),
    )


def _conclusion_sources(raw: Mapping[str, Any]) -> list[str]:
    value = raw.get("sources")
    if value is None:
        value = raw.get("source")
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple, set)):
        return [str(one) for one in value if one]
    return [str(value)]


def build_conclusions(
    conclusions: Sequence[Mapping[str, Any]] | None,
) -> list[Conclusion]:
    """校验并标注结论来源；无来源或未知来源显式拒绝。"""
    out: list[Conclusion] = []
    for raw in conclusions or []:
        if not isinstance(raw, Mapping):
            raise ReviewMaterialError(CONCLUSION_TEXT_REQUIRED, "结论条目必须是对象")
        text = _as_text(raw.get("text")).strip()
        if not text:
            raise ReviewMaterialError(CONCLUSION_TEXT_REQUIRED, "结论正文不能为空")
        sources: list[str] = []
        for one in _conclusion_sources(raw):
            if one not in ALLOWED_CONCLUSION_SOURCES:
                raise ReviewMaterialError(
                    CONCLUSION_SOURCE_UNKNOWN,
                    f"未知素材来源 {one!r}；允许：{', '.join(sorted(ALLOWED_CONCLUSION_SOURCES))}")
            if one not in sources:
                sources.append(one)
        if not sources:
            raise ReviewMaterialError(
                CONCLUSION_SOURCE_REQUIRED,
                "每条结论必须声明素材来源（sources），不允许无来源结论进入报告")
        labels = tuple(SOURCE_LABELS[one] for one in sources)
        annotated = f"{text}（来源：{'、'.join(labels)}）"
        out.append(Conclusion(text=text, sources=tuple(sources),
                              source_labels=labels, annotated_text=annotated))
    return out


def render_review_report(bundle: ReviewMaterialBundle,
                         conclusions: Sequence[Conclusion] | None = None,
                         title: str = "复盘素材报告") -> str:
    """渲染带来源标注与缺失提示的复盘报告。"""
    lines: list[str] = [f"# {title}", ""]
    lines.append(f"- 仓库：{bundle.repository}")
    lines.append(f"- Issue：#{bundle.issue_number}")
    lines.append(f"- PR：{'#' + str(bundle.pr_number) if bundle.pr_chain else '无（纯 Issue 链路）'}")
    if bundle.pr_chain:
        lines.append(f"- 事件 seq：{bundle.event_seq if bundle.event_seq else '未命中'}")
    lines.append("")

    lines.append("## 素材概览")
    for source, label in SOURCE_LABELS.items():
        count = len(bundle.items_for(source))
        lines.append(f"- {label}：{count} 条")
    lines.append("")

    lines.append("## 素材缺失提示")
    if bundle.missing:
        for entry in bundle.missing:
            suffix = f"（原因：{entry.error}）" if entry.error else ""
            affects = "、".join(entry.affects) or "相关结论"
            lines.append(f"- [缺少{entry.to_dict()['category_label']}素材] {entry.message}"
                         f"；影响：{affects}{suffix}")
    else:
        lines.append("- 无缺失素材")
    lines.append("")

    lines.append("## 复盘结论")
    if conclusions:
        for idx, item in enumerate(conclusions, start=1):
            lines.append(f"{idx}. {item.annotated_text}")
    else:
        lines.append("- （未提供结论，仅返回素材与缺失提示）")
    return "\n".join(lines)
