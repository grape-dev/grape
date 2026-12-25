"""PR #4659 / QA 第 8 轮 D1 + CS1-17、第 10 轮 CS8-03：复制到个人技能的失败文案可本地化。

守三件事：
1. **行为**：直接调用路由函数，构造失败响应，断言 `HTTPException.detail` 里只有语言无关的
   `message_key` + 空 `message_params`（不把内部 reason token 拼上界面），并核对状态码
   （冲突 409 / 其余 502）。
2. **语言包**：每个可能返回的 `message_key` 在 zh/en 两份 `skills.json` 里都能解析，
   未登记的 reason 走 `copy_to_user_failed_unknown`（同样双语存在）。
3. **清点**：`skill_personal` 里能产出的 reason 字面量都已登记进映射表（静态清单守卫，
   因为 reason 是引擎侧字符串字面量，无法从运行时枚举）。
"""
import json
import pathlib
import re
import sys
from unittest import mock

import pytest
from fastapi import HTTPException

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.domains.mgmt import skill_personal  # noqa: E402
from src.domains.mgmt.auth import audit as skill_audit  # noqa: E402
from src.domains.mgmt.routes import skills as K  # noqa: E402

PERSONAL = ROOT / "src/domains/mgmt/skill_personal.py"
LOCALES = ROOT / "src/api/frontend/shell/locales"
USER = {"id": "user-1", "username": "tester"}
ROW = {"id": 1, "name": "demo", "scope": "repo"}


def _locale_toast(lang: str) -> dict:
    return json.loads((LOCALES / lang / "skills.json").read_text(encoding="utf-8"))["toast"]


def _short_key(key: str) -> str:
    return key.split("skills.toast.")[-1]


def _call_fail(reason: str) -> HTTPException:
    """真实走一遍失败分支：返回 HTTPException（含 detail 结构）。"""
    with mock.patch.object(K._rt_skills, "read_one_any", return_value=dict(ROW)), \
            mock.patch.object(K, "_require_skill_write_access",
                              return_value=("demo", "repo", "owner-1", "user-1")), \
            mock.patch.object(skill_personal, "ensure_personal_skill",
                              return_value={"reason": reason}):
        with pytest.raises(HTTPException) as ctx:
            K.copy_skill_to_user(1, dict(USER))
    return ctx.value


@pytest.mark.parametrize("reason", sorted(K._COPY_TO_USER_FAIL_KEYS))
def test_failure_detail_is_language_agnostic(reason):
    """每个登记过的 reason：detail 只带 key + 空 params，状态码冲突 409 其余 502。"""
    err = _call_fail(reason)
    detail = err.detail
    assert detail["message_key"] == K._COPY_TO_USER_FAIL_KEYS[reason]
    assert detail["message_params"] == {}
    assert detail["reason"] == reason
    assert err.status_code == (409 if reason == "conflict" else 502)
    # `message` 是给 API/CLI 的英文文本，不得混入界面的中文/英文短句
    assert "copy to the personal skill repo failed" in detail["message"]


def test_unknown_reason_falls_back_to_an_existing_key():
    err = _call_fail("some_unregistered_engine_reason")
    assert err.detail["message_key"] == "skills.toast.copy_to_user_failed_unknown"
    assert _short_key(err.detail["message_key"]) in _locale_toast("zh")
    assert _short_key(err.detail["message_key"]) in _locale_toast("en")


def test_every_returned_key_resolves_in_both_locales():
    keys = set(K._COPY_TO_USER_FAIL_KEYS.values()) | {"skills.toast.copy_to_user_failed_unknown",
                                                       "skills.toast.copy_to_user_ok",
                                                       "skills.toast.copy_to_user_exists"}
    zh, en = _locale_toast("zh"), _locale_toast("en")
    missing = [k for k in keys if _short_key(k) not in zh or _short_key(k) not in en]
    assert not missing, f"这些键在 zh/en 语言包里缺: {sorted(missing)}"


def test_success_path_returns_key_with_name_param():
    """复制成功/已存在都回 key + params，界面文案由语言包渲染。"""
    for copied, expected in ((True, "skills.toast.copy_to_user_ok"),
                             (False, "skills.toast.copy_to_user_exists")):
        with mock.patch.object(K._rt_skills, "read_one_any", return_value=dict(ROW)), \
                mock.patch.object(K, "_require_skill_write_access",
                                  return_value=("demo", "repo", "owner-1", "user-1")), \
                mock.patch.object(skill_personal, "ensure_personal_skill",
                                  return_value={"skill_id": 5, "copied": copied}), \
                mock.patch.object(skill_audit, "log_audit"):
            out = K.copy_skill_to_user(1, dict(USER))
        assert out["message_key"] == expected
        assert out["message_params"] == {"name": "demo"}
        assert out["copied"] is copied


def test_every_engine_reason_is_registered():
    """静态清单：技能复制引擎能产出的 reason 字面量都已登记映射表。"""
    src = PERSONAL.read_text(encoding="utf-8")
    reasons = set(re.findall(r'_fail\([^)]*?"([a-z_]+)"\)', src))
    reasons |= set(re.findall(r'return 0, "([a-z_]+)"', src))
    reasons.discard("")
    missing = sorted(reasons - set(K._COPY_TO_USER_FAIL_KEYS))
    assert not missing, f"这些 reason 没登记文案键，界面会回落成通用文案: {missing}"