"""Issue #7037：错误码 → 前端词条的覆盖门禁（沿调用图从后端 raise 站点派生）。

「一键修复 / 仓库接入」链上，后端会抛多种 `error_code`；前端 `_errText` 按码取词条，
取不到就回退后端 `message`（中文单语）——英文界面就会冒中文。手抄清单守不住：
新增码时没人记得同步，用例照样绿。所以这里**顺着调用图抽码**再逐个要求有词条：

    - 前端映射表 `_ERR_KEYS`（SettingsView.vue）指向的 `settings.host.err_*`，或
    - 全局 `error.<code>` 表（`shell/locales/*/app.json`），

两种来源都要求 zh/en 双侧齐备。要点：
    * 从四个动作入口出发做调用图闭包——入口本身通常不直接 raise，码在被调函数里
      （`_resolve_repo_action_key` / `_require_repo_bot_token_owner` / `_webhook_action_error` /
      `repair_host` / 补绑入口）。只扫入口函数会抽到空集，门禁就是摆设。
    * 同时匹配 `"error_code": "X"` 字面量与 `"error_code": CONSTANT` 常量引用（守卫用常量）。
    * `_webhook_action_error` 的 409 码是 `_result.upper()`（动态），按上游结果常量补登记。
    * 每个入口、每个附加来源都必须非空——抽取逻辑退化时用例必须红。
"""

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
#: Issue #7632 复审 A8：归属/接管/认领与失败状态映射已拆到独立模块，
#: 调用图抽取必须跟过去，否则「文档列了这个码」会被误判成「实现没有」。
OWNERSHIP = ROOT / "src/domains/mgmt/user/repo_ownership.py"

# 四个「仓库接入」写动作的入口（控制器函数名）。
ACTION_ENDPOINTS = (
    "rebuild_repo_webhook_action",
    "generate_repo_webhook_secret_action",
    "rehost_repo_with_current_user",
    "request_repo_host",
)

_CODE_RE = re.compile(
    r'HTTPException\(status_code=\d+,\s*detail=\{\s*"code":\s*\d+,\s*"error_code":\s*'
    r'(?:"([A-Z][A-Z0-9_]+)"|([A-Z][A-Z0-9_]+)\b)',   # 字面量或常量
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
    """返回 (调用图里出现的函数名集合, 这些函数里出现过的 error_code 集合)。"""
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
    """`_webhook_action_error` 的 409 码是 `_result.upper()`：按上游结果常量还原。

    这里用**差集**而不是白名单：结果常量全集减去已在 403 分支出码的两类
    （`no_admin` / `credential_rejected`），剩下的每一个都会经兜底 409 变成
    `REPO_<RESULT>` 抛给前端。新增结果常量因此自动进入本地化校验——白名单写法
    会在新增常量时静默跳过，那正是「门禁看着在守、实际没守」的盲区。
    """
    src = UPSTREAM.read_text()
    results = set(re.findall(r'^RESULT_[A-Z_]+ = "([a-z_]+)"', src, re.M))
    assert results, "上游结果常量没解析到：抽取逻辑失效"
    handled_by_403 = {"no_admin", "credential_rejected"}
    # 403 分支必须有对应实现（码名不同，单独核对），否则差集前提不成立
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
    # 两个源拼起来再抽：路由只做编排，归属/认领/失败码的实现在 repo_ownership。
    src = REPOS.read_text() + "\n\n" + OWNERSHIP.read_text()
    return {entry: _closure(src, entry)[1] for entry in ACTION_ENDPOINTS}


def test_every_endpoint_yields_codes_and_calls_shared_helpers():
    per_entry = _derived_per_entry()
    empty = [k for k, v in per_entry.items() if not v]
    assert not empty, f"这些入口沿调用图抽不到任何 error_code（抽取逻辑失效）：{empty}"
    # 闭包里必须真的走到判定/兜底函数，而不是碰巧在入口里就有码
    src = REPOS.read_text()
    for entry in ("rebuild_repo_webhook_action", "generate_repo_webhook_secret_action",
                  "request_repo_host"):
        seen = _closure(src, entry)[0]
        assert "_resolve_repo_action_key" in seen, f"{entry} 闭包漏了仓库键解析"
    # rehost 的入口不复用该解析，改为走补绑入口（归属 + 凭据上游校验都在里面）
    assert "bind_repo_host_user" in _closure(src, "rehost_repo_with_current_user")[0], \
        "rehost 闭包漏了补绑入口"
    for entry in ("rebuild_repo_webhook_action", "generate_repo_webhook_secret_action",
                  "rehost_repo_with_current_user"):
        assert "_webhook_action_error" in _closure(src, entry)[0], f"{entry} 闭包漏了失败归因"


def test_extra_sources_yield_codes():
    assert _codes_in(GUARD.read_text()), "凭据守卫抽不到码：常量写法没被覆盖"
    dynamic = _dynamic_result_codes()
    # 差集口径：兜底 409 的每个结果常量都必须进集合（新增常量时本断言与词条校验同时生效）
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
    """凭据守卫的码是模块常量（`"error_code": REPO_CREDENTIAL_INCOMPLETE`）：
    只匹配字面量时守卫会被抽成空集，此处单独钉住抽取结果与词条。"""
    assert "REPO_CREDENTIAL_INCOMPLETE" in _codes_in(GUARD.read_text()), (
        "守卫的常量码没被抽到：抽取正则退化，门禁对守卫形同虚设")
    key = _frontend_map().get("REPO_CREDENTIAL_INCOMPLETE")
    assert key, "REPO_CREDENTIAL_INCOMPLETE 未进 _ERR_KEYS"
    short = key.split(".")[-1]
    zh_settings, en_settings = _locales("settings.json")
    assert zh_settings["host"].get(short), "REPO_CREDENTIAL_INCOMPLETE zh 词条缺"
    assert en_settings["host"].get(short), "REPO_CREDENTIAL_INCOMPLETE en 词条缺"


def _doc_code_row(marker: str) -> set[str]:
    """取 help/api 里某个端点所在表格行的码集合（同一行同时写状态码与 error_code）。"""
    for line in DOC.read_text().splitlines():
        if marker in line and line.strip().startswith("|"):
            return set(re.findall(r"\b[A-Z][A-Z0-9_]{5,}\b", line))
    raise AssertionError(f"help/api/02-repos.md 里找不到 {marker} 的表格行")


def test_doc_lists_exactly_the_codes_each_endpoint_returns():
    """文档返回码必须与该端点的真实可达码一致。

    这条链上文档漂移过一次：把 host-request 的码写进 rehost、又漏掉 rehost 自己的
    409。客户端按文档实现就会处理不存在的码、漏处理真实存在的码。
    """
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
