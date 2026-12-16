"""Issue #7037：`host_status` 取值域必须收敛成一张表，写入方不得用未登记标记。

背景（第 14 轮审查 CS2-07 / REQ-D14）
------------------------------------
`host_status` 原先由四个消费面各自解释，终态词表也在四处手写同一集合；本轮把取值域
收进 ``mgmt/user/host_status.py``。但「收敛成一张表」只有在**写入方也没法绕过去**时
才成立——所以这里不手抄清单，而是扫源码：把每个 ``set_host_status`` /
``upsert_host_status`` 调用与 ``"host_status": ...`` 字典字面量的取值抽出来，逐个比对
分类表。新增标记不登记即红。

同时还钉两件容易被改回去的事：
1. 终态词表的其它消费面（对齐动作、上游结果映射、指标 label）必须与唯一来源一致；
2. 分类表本身的行为（齐备清残留、不齐备收窄、重建类标记两侧都保留、终态永远优先）。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

from src.domains.mgmt.user import host_status as hs  # noqa: E402

SRC = ROOT / "src"

WRITERS = {"set_host_status", "upsert_host_status"}


def _module_constants(tree: ast.Module) -> dict[str, str]:
    """模块级 `NAME = "literal"` 常量表（写入方常把状态写成常量）。"""
    consts: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    consts[tgt.id] = node.value.value
    return consts


def _resolve(node, consts: dict[str, str]):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    return None


def _written_status_values() -> dict[str, list[str]]:
    """{取值: [来源位置...]} —— 扫全部写入点。"""
    found: dict[str, list[str]] = {}

    def record(value: str, where: str) -> None:
        found.setdefault(value, []).append(where)

    for path in sorted(SRC.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):  # pragma: no cover - 非源码文件
            continue
        consts = _module_constants(tree)
        rel = str(path.relative_to(ROOT))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else (
                    fn.attr if isinstance(fn, ast.Attribute) else "")
                # 前缀匹配：``set_host_status_for_host_credential`` 这类派生写入函数也算。
                if name in WRITERS or name.startswith("set_host_status"):
                    arg = node.args[1] if len(node.args) > 1 else None
                    for kw in node.keywords:
                        if kw.arg == "status":
                            arg = kw.value
                    val = _resolve(arg, consts) if arg is not None else None
                    if val is not None:
                        record(val, f"{rel}:{node.lineno}")
            elif isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values):
                    if isinstance(k, ast.Constant) and k.value == "host_status":
                        val = _resolve(v, consts)
                        if val is not None:
                            record(val, f"{rel}:{node.lineno}")
            elif isinstance(node, ast.Assign):
                # 「健康值 → host_status 值」这类映射表（如 credential_health._HOST_STATUS）
                # 也把取值写进库，经 set_host_status_for_host_credential 落盘；只扫调用点
                # 会漏掉它，新增健康态就能带出未登记的 host_status 而用例仍绿。
                tgts = [t.id for t in node.targets if isinstance(t, ast.Name)]
                if any("host_status" in _n.lower() for _n in tgts) \
                        and isinstance(node.value, ast.Dict):
                    for v in node.value.values:
                        val = _resolve(v, consts)
                        if val is not None:
                            record(val, f"{rel}:{node.lineno}")
    return found


def test_every_written_host_status_value_is_registered():
    written = _written_status_values()
    assert written, "没扫到任何写入点——抽取规则失效，等于没检查"
    unknown = {v: locs for v, locs in written.items() if v not in hs.KNOWN}
    assert not unknown, (
        "host_status 出现未登记的取值（先登记到 mgmt/user/host_status.py 的分类表）: "
        + "; ".join(f"{v} @ {locs[0]}" for v, locs in sorted(unknown.items())))


def test_terminal_list_matches_every_consumer():
    from src.kernel import webhook_metrics
    from src.domains.mgmt.user import upstream_error, webhook_alignment

    assert set(upstream_error.RESULT_HOST_STATUS.values()) == set(hs.TERMINAL)
    # 对齐模块直接引用同一个常量，所以「集合相等」对它恒真；真正要钉的是它没在本地
    # 重新手抄一份终态字面量（手抄过就会与单一来源漂移）。扫源码而非比对象。
    _align_src = Path(webhook_alignment.__file__).read_text(encoding="utf-8")
    # 允许一处具名常量定义（ADMIN_REQUIRED_STATUS 供其它模块引用），但必须是终态集合的成员，
    # 且不得在别处再写裸字面量。
    assert webhook_alignment.ADMIN_REQUIRED_STATUS in hs.TERMINAL
    assert webhook_alignment.ADMIN_REQUIRED_STATUS in hs.TERMINAL
    # 「集合相等」对它恒真（它直接引用同一个常量）。真正会出问题的是**在本地重新
    # 手抄一张终态表**——所以扫 AST：任何字面量集合/元组里若出现 ≥2 个终态取值，
    # 就是第二份表，必须删掉改引用单一来源。（统计字典把终态当 key/计数器名不算。）
    _align_tree = ast.parse(_align_src)
    _redeclared = []
    for _node in ast.walk(_align_tree):
        if isinstance(_node, (ast.Tuple, ast.List, ast.Set)):
            _vals = [e.value for e in _node.elts
                     if isinstance(e, ast.Constant) and isinstance(e.value, str)]
            _hit = [v for v in _vals if v in hs.TERMINAL]
            if len(_hit) >= 2:
                _redeclared.append(f"{_node.lineno}: {_hit}")
    assert not _redeclared, (
        "webhook_alignment 里手抄了第二份终态表（应引用 host_status.TERMINAL）: "
        + "; ".join(_redeclared))
    # kernel 层不反向依赖 mgmt 域，所以指标 label 独立声明；这里只要求「不少于」终态集合，
    # 新增终态忘了加 label 会在这里红。
    assert set(hs.TERMINAL) <= set(webhook_metrics.ALIGNMENT_OUTCOMES)


@pytest.mark.parametrize("raw,complete,expected", [
    ("", True, ""),
    ("", False, hs.CREDENTIAL_MISSING),
    ("webhook_pending", True, ""),
    ("partial", True, ""),
    ("credential_missing", True, ""),
    ("webhook_pending", False, hs.CREDENTIAL_MISSING),
    ("partial", False, hs.CREDENTIAL_MISSING),
    ("webhook_missing", False, "webhook_missing"),
    ("bot_missing", False, "bot_missing"),
    # 重建类标记：两侧都要指路（下一步是重建 hook，不是补凭据）
    ("webhook_stale", True, "webhook_stale"),
    ("webhook_stale", False, "webhook_stale"),
    ("webhook_mismatch", True, "webhook_mismatch"),
    ("webhook_mismatch", False, "webhook_mismatch"),
    # 终态永远优先，判定不可用时不改写
    ("admin_required", False, "admin_required"),
    ("admin_required", True, "admin_required"),
    ("repo_moved", False, "repo_moved"),
    ("credential_denied", True, "credential_denied"),
    ("webhook_pending", None, "webhook_pending"),
])
def test_compose_precedence(raw, complete, expected):
    assert hs.compose(complete, raw) == expected


def test_known_set_covers_every_category():
    assert "" in hs.KNOWN
    assert set(hs.TERMINAL) <= hs.KNOWN
    assert set(hs.SPECIFIC_MISSING) <= hs.KNOWN
    assert set(hs.FLOW_MARKERS) <= hs.KNOWN
    assert set(hs.REBUILD_HINTS) <= hs.KNOWN
    assert hs.CREDENTIAL_MISSING in hs.KNOWN
    # 分类之间不重叠，否则优先级靠字典顺序（不可接受）
    categories = [set(hs.TERMINAL), set(hs.SPECIFIC_MISSING),
                  set(hs.FLOW_MARKERS), set(hs.REBUILD_HINTS)]
    for i in range(len(categories)):
        for j in range(i + 1, len(categories)):
            assert not (categories[i] & categories[j]), f"分类重叠: {categories[i]} & {categories[j]}"


