"""错误码多语言覆盖率门禁（error_code → locales/*/app.json 的 ``error`` 命名空间）。

## 为什么需要这道门禁

前端 ``errMsg()``（``src/api/frontend/shell/js/app.js``）的取值顺序是：

1. 拿 ``e.error_code`` 去查 ``app.error.<CODE>``；
2. 查不到（``I18N.t`` 原样返回 key）就**回落到 ``e.message``**；
3. ``e.message`` 是后端英文原文（例如 ``"webhook_url not configured"``）；
4. 连 message 都没有才用 ``common.request_failed``。

所以「缺文案」不会报错、不会崩溃，只会让中文界面**静默显示一句英文**。
这类问题在测试里永远不红，只有用户截图才看得见——正是需要门禁守的那种债。

## 为什么用「基线 ratchet」而不是一次性补齐

现状是路由层 204 个 ``error_code``、只有 37 个有文案。一次性补 167 条要逐条定文案，
属于产品决策，不适合夹在一个技术 PR 里硬塞（措辞猜错比英文原文更糟）。
因此这里只做**只减不增**：历史缺口记进 ``configs/error_code_i18n_baseline.json``，
新加的错误码一旦没有对应文案就立刻红；补齐一条就必须同步收紧基线。

## 口径

只统计「用户真正会从 HTTP 响应里拿到」的位置：``src/domains/*/routes/`` 下的路由模块，
加上几个直接对外抛错的 API 层模块（见 ``_EXTRA_FILES``）。审计日志、内部异常、
事件总线里的 ``error_code`` 不在其列——补文案对其没有意义。

## 维护

    python3 tests/api/test_error_code_i18n_coverage.py --update-baseline

改了错误码或补了文案后跑一次，基线会与当前源码对齐（``total`` 必须单调不增，
除非同一次改动里新增了错误码——那时总误会变大，属预期，PR 里说明即可）。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_LOCALES = _ROOT / "src" / "api" / "frontend" / "shell" / "locales"
_BASELINE = _ROOT / "configs" / "error_code_i18n_baseline.json"

# 直接对外抛错、但不落在 routes/ 目录下的 API 层模块。
_EXTRA_FILES = (
    "src/api/deps.py",
    "src/api/errors.py",
    "src/api/authz_pep.py",
    "src/domains/mgmt/routes/_vcs_error_map.py",
)

_ERROR_CODE_RE = re.compile(r'"error_code"\s*:\s*"([A-Z][A-Z0-9_]{3,})"')


def _is_route_module(path: Path) -> bool:
    rel = path.relative_to(_ROOT).as_posix()
    if rel in _EXTRA_FILES:
        return True
    return "/routes/" in rel and rel.startswith("src/")


def collect_route_error_codes() -> dict[str, set[str]]:
    """扫描源码，返回 {error_code: {出现它的文件名, ...}}。"""
    found: dict[str, set[str]] = {}
    for path in (_ROOT / "src").rglob("*.py"):
        if not _is_route_module(path):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:  # pragma: no cover - 权限/编码异常时跳过，不影响门禁主体
            continue
        for code in _ERROR_CODE_RE.findall(text):
            found.setdefault(code, set()).add(path.name)
    return found


def load_locale_error_keys(lang: str) -> set[str]:
    data = json.loads((_LOCALES / lang / "app.json").read_text(encoding="utf-8"))
    return set(data.get("error", {}))


def load_baseline() -> dict:
    return json.loads(_BASELINE.read_text(encoding="utf-8"))


def _untranslated() -> dict[str, set[str]]:
    known = load_locale_error_keys("en") & load_locale_error_keys("zh")
    return {c: f for c, f in collect_route_error_codes().items() if c not in known}


def _write_baseline(missing: dict[str, set[str]]) -> None:
    payload = {
        "total": len(missing),
        "missing": sorted(missing),
    }
    _BASELINE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def test_no_new_untranslated_error_codes() -> None:
    """新增的 error_code 必须同时补 en / zh 文案，否则中文界面回落英文原文。"""
    baseline = set(load_baseline()["missing"])
    missing = _untranslated()
    new_codes = sorted(set(missing) - baseline)

    assert not new_codes, (
        "以下 error_code 是新增的、但没有在 locales/{en,zh}/app.json 的 error 命名空间里"
        "补文案。前端 errMsg() 查不到 key 会回落到后端英文 message，中文界面会直接显示英文。\n\n"
        + "\n".join(f"  {c}  ← {', '.join(sorted(missing[c]))}" for c in new_codes)
        + "\n\n修法二选一：\n"
        "  1) 在 en/zh 的 app.json 里补 \"error.<CODE>\"（推荐）；\n"
        "  2) 若确认这条 code 不会呈现给用户，就把它加进 "
        "configs/error_code_i18n_baseline.json 的 missing 列表并说明理由。"
    )


def test_baseline_is_not_stale() -> None:
    """基线只允许收紧：补了文案却留着旧条目，会让基线失去「还欠多少」的意义。"""
    baseline = set(load_baseline()["missing"])
    fixed = sorted(baseline - set(_untranslated()))

    assert not fixed, (
        "以下 error_code 已经补上文案（或已从源码移除），但基线里还留着，需要收紧：\n\n"
        + "\n".join(f"  {c}" for c in fixed)
        + "\n\n执行：python3 tests/api/test_error_code_i18n_coverage.py --update-baseline"
    )


def test_baseline_total_matches_list() -> None:
    """``total`` 是给人读的概览，必须与列表长度一致，避免看数字误判进度。"""
    data = load_baseline()
    assert data["total"] == len(data["missing"])


def test_en_and_zh_error_namespaces_agree() -> None:
    """两种语言的 error key 必须一一对应，否则等于某一侧悄悄缺文案。"""
    en = load_locale_error_keys("en")
    zh = load_locale_error_keys("zh")
    assert not (en - zh), f"仅 en 有、zh 缺：{sorted(en - zh)}"
    assert not (zh - en), f"仅 zh 有、en 缺：{sorted(zh - en)}"


def test_collector_actually_sees_error_codes() -> None:
    """扫描器自检：正则或目录口径写错时，上面几道门禁会「因为什么都没扫到」而永远绿。"""
    found = collect_route_error_codes()
    assert len(found) > 150, f"只扫到 {len(found)} 个 error_code，扫描口径可能已失效"
    # 一个稳定存在、且长期缺文案的样本，用来锚定正则与路径规则
    assert "WEBHOOK_URL_NOT_CONFIGURED" in found


if __name__ == "__main__":  # pragma: no cover - 维护入口
    if "--update-baseline" not in sys.argv:
        raise SystemExit(
            "用法：python3 tests/api/test_error_code_i18n_coverage.py --update-baseline"
        )
    _missing = _untranslated()
    _write_baseline(_missing)
    print(f"基线已更新：{len(_missing)} 个 error_code 无文案 -> {_BASELINE}")
