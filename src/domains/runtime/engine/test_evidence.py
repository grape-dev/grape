"""测试证据单一来源（Issue #4419）。

背景：同一批测试在 PR 描述与 QA 报告中出现不同的「新增数量」——两处各自统计，
循环 / subTest 参数组合被当作独立方法累计，也没有绑定同一提交 SHA 与执行日志。

本模块只做确定性提取与渲染（纯函数，零 DB / 零网络）：

- 从 test discovery 输出（unittest `-v` / pytest collect 或 verbose）解析测试标识；
- 与基线测试清单做差异，得到总数 / 原有 / 新增；
- 方法数与参数组合数分列，subTest / 参数组合不并入方法数；
- 类别子集显式标注为「新增」的子集，不二次相加；
- 基线缺失时标记 `unconfirmed`，只输出「无法确认新增数」，不生成推测数字；
- PR 描述与 QA 报告共用同一证据记录渲染，两处差异经 `diff_evidence` 提示。

与 Issue #4417 的关系：本模块产出的 `TestEvidenceRecord` 就是门禁与报告共用的证据源，
门禁的红 / 绿判定不在本模块内实现。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Optional

__all__ = [
    "BASELINE_CONFIRMED",
    "BASELINE_UNCONFIRMED",
    "CategorySubset",
    "TestEvidenceRecord",
    "parse_test_ids",
    "build_evidence",
    "render_summary",
    "diff_evidence",
    "record_from_dict",
    "parse_evidence",
    "render_report_section",
    "merge_report_section",
]

BASELINE_CONFIRMED = "confirmed"
BASELINE_UNCONFIRMED = "unconfirmed"

# pytest 参数化标识：`tests/test_x.py::TestC::test_m[a-1]`
_PARAM_SUFFIX_RE = re.compile(r"\[.*\]$")
# unittest -v：`test_m (tests.test_x.TestC.test_m) ... ok`
_UNITTEST_RE = re.compile(
    r"^(?P<name>[A-Za-z_]\w*)\s+\((?P<loc>[^()]+)\)(?:\s+\.\.\.)?"
    r"(?:\s+(?P<status>[A-Za-z_]+))?"
)
# 允许的 unittest 状态词（避免把任意括号行当测试）
_UNITTEST_STATUS = frozenset({
    "", "ok", "FAIL", "ERROR", "skipped", "expectedFailure", "unexpectedSuccess",
})
# 已知 pytest 逐条状态后缀
_PYTEST_STATUS = frozenset({
    "PASSED", "FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS",
})


def _base_method_id(test_id: str) -> str:
    """去掉 pytest 参数组合后缀，得到方法级标识。"""
    return _PARAM_SUFFIX_RE.sub("", (test_id or "").strip())


def _has_param(test_id: str) -> bool:
    return bool(_PARAM_SUFFIX_RE.search((test_id or "").strip()))


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        text = (item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def _unittest_id(line: str) -> Optional[str]:
    m = _UNITTEST_RE.match(line)
    if not m:
        return None
    name = m.group("name") or ""
    loc = (m.group("loc") or "").strip()
    status = m.group("status") or ""
    if status not in _UNITTEST_STATUS:
        return None
    if not name.startswith(("test", "Test")):
        return None
    if not loc:
        return None
    if loc.endswith("." + name):
        return loc
    return f"{loc}.{name}"


def _pytest_id(line: str) -> Optional[str]:
    stripped = line.strip()
    if not stripped or stripped.startswith(("#", "=", "-")):
        return None
    token = stripped.split()[0]
    if "::" not in token:
        return None
    rest = stripped[len(token):].strip()
    if rest:
        first = rest.split()[0]
        if first not in _PYTEST_STATUS and not first.startswith("["):
            # collect-only 后续说明文字（如 `tests collected`）不是标识
            return None
    return token


def _manifest_id(line: str) -> Optional[str]:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    token = stripped.split()[0]
    if "::" in token:
        return token
    parts = token.split(".")
    if len(parts) < 2:
        return None
    if not parts[-1].startswith(("test", "Test")):
        return None
    return token


def parse_test_ids(text: str, source: str = "auto") -> list[str]:
    """从 discovery 输出或基线清单解析测试标识（顺序保留、去重）。

    source: ``auto`` / ``unittest`` / ``pytest`` / ``manifest``。``auto`` 依次尝试
    unittest 与 pytest 形态，最后回退到「一行一个标识」的清单形态；无法识别的行
    直接忽略，绝不猜测。
    """
    if not text:
        return []
    out: list[str] = []
    for raw in str(text).splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        found: Optional[str] = None
        if source in ("auto", "unittest"):
            found = _unittest_id(line)
        if found is None and source in ("auto", "pytest"):
            found = _pytest_id(line)
        if found is None and source in ("auto", "manifest"):
            found = _manifest_id(line)
        if found:
            out.append(found)
    return _dedupe(out)


def _as_ids(value, source: str = "auto") -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return parse_test_ids(value, source=source)
    return _parse_iterable(value)


def _parse_iterable(value: Iterable[str]) -> list[str]:
    out: list[str] = []
    for item in value or []:
        if isinstance(item, str):
            parsed = parse_test_ids(item, source="auto")
            if parsed:
                out.extend(parsed)
            else:
                out.append(item.strip())
        else:
            text = str(item or "").strip()
            if text:
                out.append(text)
    return _dedupe(out)


@dataclass
class CategorySubset:
    """类别子集：显式标注它属于哪个计数（默认新增方法），避免二次相加。"""

    name: str
    method_ids: list[str] = field(default_factory=list)
    subset_of: str = "added"

    @property
    def count(self) -> int:
        return len(self.method_ids)

    def to_dict(self) -> dict:
        return {"name": self.name, "count": self.count,
                "subset_of": self.subset_of, "method_ids": list(self.method_ids)}


@dataclass
class TestEvidenceRecord:
    """一份测试证据记录：PR 描述与 QA 报告共同消费它渲染统计段。"""

    commit_sha: str = ""
    execution_log: str = ""
    source: str = "auto"
    generated_at: str = ""
    baseline_status: str = BASELINE_UNCONFIRMED
    total: int = 0
    case_count: int = 0
    existing: Optional[int] = None
    added: Optional[int] = None
    method_count: int = 0
    param_combo_count: int = 0
    categories: list[CategorySubset] = field(default_factory=list)

    @property
    def baseline_confirmed(self) -> bool:
        return self.baseline_status == BASELINE_CONFIRMED

    def to_dict(self) -> dict:
        return {
            "commit_sha": self.commit_sha,
            "execution_log": self.execution_log,
            "source": self.source,
            "generated_at": self.generated_at,
            "baseline_status": self.baseline_status,
            "total": self.total,
            "case_count": self.case_count,
            "existing": self.existing,
            "added": self.added,
            "method_count": self.method_count,
            "param_combo_count": self.param_combo_count,
            "categories": [c.to_dict() for c in self.categories],
        }


def _normalize_rules(category_rules) -> list[tuple[str, str]]:
    """类别规则归一为 [(name, regex)]，顺序即优先级（首个命中即归类）。"""
    out: list[tuple[str, str]] = []
    if not category_rules:
        return out
    if isinstance(category_rules, dict):
        category_rules = list(category_rules.items())
    for item in category_rules:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            pattern = str(item.get("pattern") or item.get("regex") or "").strip()
        else:
            name = str(item[0] or "").strip()
            pattern = str(item[1] or "").strip()
        if name and pattern:
            out.append((name, pattern))
    return out


def _match_key(pattern: str, method_id: str) -> Optional[tuple[int, int]]:
    """返回 (命中长度, 命中起点)；无效正则或未命中返回 None。"""
    try:
        match = re.search(pattern, method_id)
    except re.error:
        return None
    if not match:
        return None
    return match.end() - match.start(), match.start()


def _classify(added_methods: list[str], rules: list[tuple[str, str]]) -> list[CategorySubset]:
    """按「命中具体度」归类，不依赖规则顺序。

    同一方法命中多条规则时，取命中文本最长者（更具体的类别）；命中长度与起点
    都相同时才按规则声明顺序兜底。这样把 `order|cli` 排在 `checkout` 之前也不会
    把 `test_checkout_order` 误归入订单/CLI，计数不随规则书写顺序漂移。
    """
    if not rules:
        return []
    buckets: dict[str, list[str]] = {name: [] for name, _ in rules}
    for method_id in added_methods:
        best_name = None
        best_key: Optional[tuple[int, int, int]] = None
        for index, (name, pattern) in enumerate(rules):
            span = _match_key(pattern, method_id)
            if span is None:
                continue
            # 长度越大越具体；同长取更靠前命中；再同则更早声明的规则优先。
            key = (span[0], -span[1], -index)
            if best_key is None or key > best_key:
                best_key = key
                best_name = name
        if best_name is not None:
            buckets[best_name].append(method_id)
    return [CategorySubset(name=name, method_ids=ids, subset_of="added")
            for name, ids in buckets.items() if ids]


def build_evidence(discovered, *, baseline=None, commit_sha: str = "",
                   execution_log: str = "", source: str = "auto",
                   category_rules=None, generated_at: str = "") -> TestEvidenceRecord:
    """构建测试证据记录。

    - ``discovered``：discovery 原始输出或多条测试标识；
    - ``baseline``：基线测试清单；``None`` 表示无可靠基线 → ``unconfirmed``；
    - 方法数按去参数后的唯一方法计，参数组合单列，二者不混算；
    - 类别规则只作用于新增方法，结果标注 ``subset_of=added``。
    """
    ids = _as_ids(discovered, source=source)
    methods = _dedupe(_base_method_id(i) for i in ids)
    param_combo_count = sum(1 for i in ids if _has_param(i))
    record = TestEvidenceRecord(
        commit_sha=(commit_sha or "").strip(),
        execution_log=(execution_log or "").strip(),
        source=source,
        generated_at=generated_at or datetime.now(timezone.utc).isoformat(),
        total=len(methods),
        case_count=len(ids),
        method_count=len(methods),
        param_combo_count=param_combo_count,
    )
    if baseline is None:
        record.baseline_status = BASELINE_UNCONFIRMED
        record.existing = None
        record.added = None
        return record

    baseline_ids = _as_ids(baseline, source="auto")
    baseline_methods = set(_dedupe(_base_method_id(i) for i in baseline_ids))
    existing = [m for m in methods if m in baseline_methods]
    added = [m for m in methods if m not in baseline_methods]
    record.baseline_status = BASELINE_CONFIRMED
    record.existing = len(existing)
    record.added = len(added)
    record.categories = _classify(added, _normalize_rules(category_rules))
    return record


def _fmt(value, fallback: str = "未提供") -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    return text or fallback


def render_summary(record: TestEvidenceRecord, *, audience: str = "pr",
                   counterpart: Optional[TestEvidenceRecord] = None,
                   title: str = "") -> str:
    """从同一证据记录渲染统计段（PR 描述 / QA 报告共用）。

    ``counterpart`` 存在时追加 ``diff_evidence`` 的差异提示，不静默各写各的。
    ``audience`` 仅决定标题后缀，统计字段完全一致。
    """
    label = {"pr": "PR 描述", "qa": "QA 报告"}.get(audience, audience or "摘要")
    heading = title or f"## 测试证据（{label}）"
    lines = [
        heading,
        f"- 提交 SHA: {_fmt(record.commit_sha)}",
        f"- 执行日志: {_fmt(record.execution_log)}",
    ]
    if not record.baseline_confirmed:
        lines.extend([
            "- 基线状态: 无法确认（未提供基线测试清单）",
            f"- 测试方法总数: {record.method_count}",
            "- 原有 / 新增: 无法确认新增数（无可靠基线，不生成推测数字）",
        ])
    else:
        lines.extend([
            "- 基线状态: 已确认",
            f"- 测试方法总数: {record.total}",
            f"- 原有方法: {_fmt(record.existing)}",
            f"- 新增方法: {_fmt(record.added)}",
        ])
    param_note = "独立统计，不并入方法数"
    if record.param_combo_count:
        lines.append(
            f"- 参数组合: {record.param_combo_count}（{param_note}；"
            f"测试用例总数 {record.case_count}）")
    else:
        lines.append(
            f"- 参数组合: 0（{param_note}；subTest / 参数组合不当作独立方法）")
    if record.categories:
        subset_of = record.added if record.added is not None else record.method_count
        lines.append(
            f"- 类别子集（均属于新增 {subset_of} 的子集，不二次相加）:")
        for cat in record.categories:
            lines.append(f"  - {cat.name}: {cat.count}")
        lines.append(
            f"- 统计口径: 类别子集包含在新增方法数内，禁止与新增数二次相加。")
    if counterpart is not None:
        differences = diff_evidence(record, counterpart)
        if differences:
            lines.append("- ⚠️ 一致性差异（两处摘要未从同一证据生成）:")
            lines.extend(f"  - {d}" for d in differences)
    return "\n".join(lines)


def diff_evidence(a: TestEvidenceRecord, b: TestEvidenceRecord) -> list[str]:
    """比较两处证据，返回人类可读差异（空列表 = 一致）。"""
    diffs: list[str] = []

    def _cmp(label: str, left, right):
        if left != right:
            diffs.append(f"{label}不一致：{left} vs {right}")

    _cmp("提交 SHA", a.commit_sha or "未提供", b.commit_sha or "未提供")
    _cmp("执行日志引用", a.execution_log or "未提供", b.execution_log or "未提供")
    _cmp("基线状态", a.baseline_status, b.baseline_status)
    _cmp("测试方法总数", a.total, b.total)
    _cmp("原有方法数", a.existing, b.existing)
    _cmp("新增方法数", a.added, b.added)
    _cmp("参数组合数", a.param_combo_count, b.param_combo_count)
    cat_a = {c.name: c.count for c in a.categories}
    cat_b = {c.name: c.count for c in b.categories}
    if cat_a != cat_b:
        diffs.append(f"类别子集不一致：{cat_a} vs {cat_b}")
    return diffs


def record_from_dict(data: dict) -> TestEvidenceRecord:
    """从 JSON 证据记录还原（PR / QA 共用同一份落盘证据）。"""
    data = data or {}
    categories = [
        CategorySubset(
            name=str(c.get("name") or ""),
            method_ids=[str(x) for x in (c.get("method_ids") or [])],
            subset_of=str(c.get("subset_of") or "added"),
        )
        for c in (data.get("categories") or [])
        if c.get("name")
    ]
    return TestEvidenceRecord(
        commit_sha=str(data.get("commit_sha") or ""),
        execution_log=str(data.get("execution_log") or ""),
        source=str(data.get("source") or "auto"),
        generated_at=str(data.get("generated_at") or ""),
        baseline_status=str(data.get("baseline_status") or BASELINE_UNCONFIRMED),
        total=int(data.get("total") or 0),
        case_count=int(data.get("case_count") or data.get("total") or 0),
        existing=None if data.get("existing") is None else int(data.get("existing")),
        added=None if data.get("added") is None else int(data.get("added")),
        method_count=int(data.get("method_count") or data.get("total") or 0),
        param_combo_count=int(data.get("param_combo_count") or 0),
        categories=categories,
    )

_MAX_EVIDENCE_JSON = 256 * 1024


def parse_evidence(value) -> Optional[TestEvidenceRecord]:
    """把外部证据（dict / JSON 文本 / 记录对象）还原为证据记录。

    仅接受内存中的结构化数据，不读取请求方给出的文件路径——报告链路接入口
    不允许用任意路径读取服务器本地文件。无法解析或超限返回 None（调用方按
    「无证据」降级，不猜测数字）。
    """
    if value is None or isinstance(value, TestEvidenceRecord):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > _MAX_EVIDENCE_JSON:
            return None
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return None
    if not isinstance(value, dict):
        return None
    payload = value.get("test_evidence")
    if isinstance(payload, dict):
        value = payload
    try:
        return record_from_dict(value)
    except (TypeError, ValueError):
        return None


def render_report_section(evidence, *, audience: str = "pr",
                          counterpart=None, title: str = "") -> str:
    """报告链路入口：从同一证据记录渲染统计段（无有效证据返回空串）。"""
    record = parse_evidence(evidence)
    if record is None:
        return ""
    return render_summary(
        record,
        audience=audience,
        counterpart=parse_evidence(counterpart),
        title=title,
    )


def merge_report_section(body: str, section: str) -> str:
    """把统计段幂等并入报告正文（已包含同一段时不再重复追加）。"""
    body = body or ""
    section = (section or "").strip()
    if not section:
        return body
    if section in body:
        return body
    base = body.rstrip()
    return f"{base}\n\n{section}" if base else section
