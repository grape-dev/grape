
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPOS = ROOT / "src/domains/mgmt/routes/repos.py"
GUARD = ROOT / "src/domains/mgmt/user/repo_credential_guard.py"
UPSTREAM = ROOT / "src/domains/mgmt/user/upstream_error.py"
SETTINGS_VUE = ROOT / "src/api/frontend/app/src/views/SettingsView.vue"
SHELL = ROOT / "src/api/frontend/shell/locales"
DOC = ROOT / "help/api/02-repos.md"
OWNERSHIP = ROOT / "src/domains/mgmt/user/repo_ownership.py"
HOSTING_REPAIR = ROOT / "src/domains/mgmt/user/hosting_repair.py"
HOSTING_PERMISSION = ROOT / "src/domains/mgmt/user/hosting_permission.py"

ACTION_ENDPOINTS = (
    "rebuild_repo_webhook_action",
    "generate_repo_webhook_secret_action",
    "rehost_repo_with_current_user",
    "request_repo_host",
)

_CODE_RE = re.compile(
    r'HTTPException\(status_code=\d+,\s*detail=\{\s*"code":\s*\d+,\s*"error_code":\s*'
    r'(?:"([A-Z][A-Z0-9_]+)"|([A-Z][A-Z0-9_]+)\b)',
    re.S,
)
_KEYWORD_CODE_RE = re.compile(r'error_code="([A-Z][A-Z0-9_]+)"')
_DEF_RE = re.compile(r"^def ([A-Za-z_]\w*)\(", re.M)
_CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\(")


def _defs(src: str) -> dict[str, str]:
    matches = list(_DEF_RE.finditer(src))
    out: dict[str, str] = {}
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(src)
        out[m.group(1)] = src[m.start():end]
    return out


def _codes_in(text: str) -> set[str]:
    codes = {a or b for a, b in _CODE_RE.findall(text)}
    codes |= set(_KEYWORD_CODE_RE.findall(text))
    return codes


def _closure(src: str, entry: str) -> tuple[set[str], set[str]]:
    defs = _defs(src)
    assert entry in defs, f"找不到入口函数 {entry}（改名了？）"
    seen: set[str] = set()
    stack = [entry]
    codes: set[str] = set()
    while stack:
        fn = stack.pop()
        if fn in seen or fn not in defs:
            continue
        seen.add(fn)
        body = defs[fn]
        codes |= _codes_in(body)
        for callee in set(_CALL_RE.findall(body)):
            if callee in defs and callee not in seen:
                stack.append(callee)
    return seen, codes


def _dynamic_result_codes() -> set[str]:
    src = UPSTREAM.read_text()
    results = set(re.findall(r'^RESULT_[A-Z_]+ = "([a-z_]+)"', src, re.M))
    assert results, "上游结果常量没解析到：抽取逻辑失效"
    handled_by_403 = {"no_admin", "credential_rejected"}
    repos_src = REPOS.read_text()
    assert "REPO_ADMIN_REQUIRED" in repos_src and "REPO_CREDENTIAL_REJECTED" in repos_src
    return {r.upper() for r in results - handled_by_403}


def _frontend_map() -> dict[str, str]:
    src = SETTINGS_VUE.read_text()
    start = src.index("const _ERR_KEYS = {")
    end = src.index("}", start)
    return dict(re.findall(r"([A-Z][A-Z0-9_]+):\s*'([^']+)'", src[start:end]))


def _locales(name: str) -> tuple[dict, dict]:
    zh = json.loads((SHELL / "zh" / name).read_text())
    en = json.loads((SHELL / "en" / name).read_text())
    return zh, en


def _derived_per_entry() -> dict[str, set[str]]:
    src = (REPOS.read_text() + "\n\n" + OWNERSHIP.read_text() + "\n\n"
           + HOSTING_REPAIR.read_text() + "\n\n" + HOSTING_PERMISSION.read_text())
    return {entry: _closure(src, entry)[1] for entry in ACTION_ENDPOINTS}


def test_every_endpoint_yields_codes_and_calls_shared_helpers():
    per_entry = _derived_per_entry()
    empty = [k for k, v in per_entry.items() if not v]
    assert not empty, f"这些入口沿调用图抽不到任何 error_code（抽取逻辑失效）：{empty}"
    src = REPOS.read_text()
    for entry in ("rebuild_repo_webhook_action", "generate_repo_webhook_secret_action",
                  "request_repo_host"):
        seen = _closure(src, entry)[0]
        assert "_resolve_repo_action_key" in seen, f"{entry} 闭包漏了仓库键解析"
    _rehost_seen = _closure(src, "rehost_repo_with_current_user")[0]
    assert ("bind_repo_host_user" in _rehost_seen
            or "_bind_repo_host_user_flow" in _rehost_seen), \
        "rehost 闭包漏了补绑入口"
    for entry in ("rebuild_repo_webhook_action", "generate_repo_webhook_secret_action",
                  "rehost_repo_with_current_user"):
        assert "_webhook_action_error" in _closure(src, entry)[0], f"{entry} 闭包漏了失败归因"


def test_extra_sources_yield_codes():
    assert _codes_in(GUARD.read_text()), "凭据守卫抽不到码：常量写法没被覆盖"
    dynamic = _dynamic_result_codes()
    assert {"REPO_MOVED", "REPO_DELETED"} <= dynamic, f"动态码漏了已知两类：{sorted(dynamic)}"


def test_repair_path_codes_all_have_bilingual_entries():
    codes: set[str] = set()
    for got in _derived_per_entry().values():
        codes |= got
    codes |= _codes_in(GUARD.read_text())
    codes |= _dynamic_result_codes()
    assert codes, "派生到空集合，抽取逻辑失效（不能静默通过）"

    emap = _frontend_map()
    zh_settings, en_settings = _locales("settings.json")
    zh_app, en_app = _locales("app.json")

    missing: list[str] = []
    for code in sorted(codes):
        key = emap.get(code)
        if key:
            short = key.split(".")[-1]
            zh_hit, en_hit = zh_settings["host"].get(short), en_settings["host"].get(short)
            if not zh_hit or not en_hit:
                missing.append(f"{code} → {key} 词条缺中/英（zh={bool(zh_hit)} en={bool(en_hit)}）")
            continue
        if code in zh_app.get("error", {}) and code in en_app.get("error", {}):
            continue
        missing.append(f"{code}: 既不在 _ERR_KEYS，也不在全局 error.<code> 表")
    assert not missing, "「一键修复」可达错误码缺本地化：\n" + "\n".join(missing)


def test_guard_constant_code_is_covered():
    assert "REPO_CREDENTIAL_INCOMPLETE" in _codes_in(GUARD.read_text()), (
        "守卫的常量码没被抽到：抽取正则退化，门禁对守卫形同虚设")
    key = _frontend_map().get("REPO_CREDENTIAL_INCOMPLETE")
    assert key, "REPO_CREDENTIAL_INCOMPLETE 未进 _ERR_KEYS"
    short = key.split(".")[-1]
    zh_settings, en_settings = _locales("settings.json")
    assert zh_settings["host"].get(short), "REPO_CREDENTIAL_INCOMPLETE zh 词条缺"
    assert en_settings["host"].get(short), "REPO_CREDENTIAL_INCOMPLETE en 词条缺"


def _doc_code_row(marker: str) -> set[str]:
    for line in DOC.read_text().splitlines():
        if marker in line and line.strip().startswith("|"):
            return set(re.findall(r"\b[A-Z][A-Z0-9_]{5,}\b", line))
    raise AssertionError(f"help/api/02-repos.md 里找不到 {marker} 的表格行")


def test_doc_lists_exactly_the_codes_each_endpoint_returns():
    derived = _derived_per_entry()
    dynamic = _dynamic_result_codes()

    def expected(entry: str) -> set[str]:
        return derived[entry] | (dynamic if entry != "request_repo_host" else set())

    pairs = (
        ("/webhook/rebuild`", expected("rebuild_repo_webhook_action")),
        ("/webhook/secret`", expected("generate_repo_webhook_secret_action")),
        ("/rehost`", expected("rehost_repo_with_current_user")),
        ("/host-request`", expected("request_repo_host")),
    )
    problems = []
    for marker, want in pairs:
        got = _doc_code_row(marker)
        if got != want:
            problems.append(
                f"{marker}: 文档缺 {sorted(want - got)} / 文档多 {sorted(got - want)}")
    assert not problems, "文档返回码与实现不一致：\n" + "\n".join(problems)
