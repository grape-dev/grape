"""调用点 / 签名一致性守卫：`repo_credential_health` 调用点实传参数必须被实现接受。

调用点参数集合取自 `settings.py` 的 AST（不执行路由模块），签名取自模块真身的
`inspect.signature`；两侧参数集合的差集（签名不接受的关键字、调用点未供的必填参数）
即判失败——单侧单元测试看不到这个差集。
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SETTINGS_PY = ROOT / "src" / "domains" / "mgmt" / "routes" / "settings.py"
CALL_SITE_FN = "_repo_credential_health"
CALLEE = "repo_credential_health"

#: 设置页契约里的状态词汇：实现返回的 `state` 落在表外即视为口径漂移。
STATES = frozenset({"ok", "soon", "expired", "denied", "none", "unknown"})


def _signature():
    from src.domains.mgmt.user.credential_expiry import repo_credential_health

    return inspect.signature(repo_credential_health)


def _call_site_invocations():
    """`settings.py` 的 `_repo_credential_health` 里对 `repo_credential_health` 的调用。

    返回 [(位置参数个数, [关键字名, ...]), ...]；不 import 路由模块，避免测试依赖运行期装配。
    """
    tree = ast.parse(SETTINGS_PY.read_text(encoding="utf-8"))
    fn = next(
        (n for n in ast.walk(tree)
         if isinstance(n, ast.FunctionDef) and n.name == CALL_SITE_FN),
        None,
    )
    assert fn is not None, f"{CALL_SITE_FN} 不在 {SETTINGS_PY}：调用点已改名，本守卫失去作用点"
    found = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        name = callee.id if isinstance(callee, ast.Name) else getattr(callee, "attr", "")
        if name == CALLEE:
            found.append((len(node.args), [kw.arg for kw in node.keywords]))
    return found


def test_call_site_arguments_match_signature():
    calls = _call_site_invocations()
    assert len(calls) == 1, f"预期 {CALL_SITE_FN} 只有一个 {CALLEE} 调用点，实际 {len(calls)}：{calls}"
    n_pos, kw_names = calls[0]

    sig = _signature()
    params = sig.parameters

    swallowing = [p.name for p in params.values() if p.kind is p.VAR_KEYWORD]
    assert not swallowing, f"签名出现 {swallowing}，未知关键字被静默吞掉，守卫失效"

    positional = [p for p in params.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    assert n_pos <= len(positional), (
        f"调用点传了 {n_pos} 个位置参数，签名只接受 {len(positional)} 个：{sig}")

    unknown = [k for k in kw_names if k not in params]
    assert not unknown, f"调用点传了签名不接受的参数 {unknown}（{sig}）"

    for name in kw_names:
        kind = params[name].kind
        assert kind in (kind.POSITIONAL_OR_KEYWORD, kind.KEYWORD_ONLY), (
            f"参数 {name} 无法按关键字传入（kind={kind.name}）")

    covered = {p.name for p in positional[:n_pos]} | set(kw_names)
    missing = [p.name for p in params.values()
               if p.default is p.empty
               and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
               and p.name not in covered]
    assert not missing, f"调用点未传签名必填参数 {missing}（{sig}）"


@pytest.mark.parametrize("expires_at, marked_expired, marked_denied, has_credential, expected", [
    ("2099-01-01", False, False, True, "ok"),
    ("2000-01-01", False, False, True, "expired"),
    ("", True, False, True, "expired"),
    ("2099-01-01", False, True, True, "denied"),
    ("", False, True, True, "denied"),
    ("", False, False, True, "none"),
    ("", False, False, False, "none"),
    ("not-a-date", False, False, True, "unknown"),
])
def test_state_is_in_contract_vocabulary(expires_at, marked_expired, marked_denied,
                                         has_credential, expected):
    from src.domains.mgmt.user.credential_expiry import repo_credential_health

    out = repo_credential_health(expires_at, marked_expired=marked_expired,
                                 marked_denied=marked_denied,
                                 has_credential=has_credential)
    assert out["state"] in STATES, f"状态 {out['state']!r} 不在设置页词汇表内"
    assert out["state"] == expected
    assert out["has_credential"] is bool(has_credential)


def test_marked_denied_always_wins_over_expiry_state():
    from datetime import date, timedelta

    from src.domains.mgmt.user.credential_expiry import repo_credential_health

    for offset in (-1, 3, 100):
        at = (date.today() + timedelta(days=offset)).strftime("%Y-%m-%d")
        out = repo_credential_health(at, marked_denied=True, has_credential=True)
        assert out["state"] == "denied", f"到期偏移 {offset} 天时 denied 被盖过：{out}"


@pytest.mark.parametrize("bot_token_status, has_credential, expected", [
    ("denied", True, "denied"),
    ("expired", True, "expired"),
    ("", True, "none"),
    ("", False, "none"),
])
def test_route_helper_projects_status_through_real_signature(bot_token_status, has_credential,
                                                             expected):
    """经路由侧 `_repo_credential_health` 真调一次：签名漂移在这里就是 TypeError。"""
    from src.domains.mgmt.routes.settings import _repo_credential_health

    out = _repo_credential_health("7101/signature-probe",
                                  bot_token_status=bot_token_status,
                                  has_credential=has_credential)
    assert out["state"] == expected