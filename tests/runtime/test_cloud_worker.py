from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from src.domains.runtime.engine.claim_predicate import (
    ClaimDecision,
    ClaimPredicateChain,
    LlmCredentialPredicate,
)
from src.domains.runtime.engine.cloud_worker import _load_config, _refresh_templates



def _expand_templates(templates: list[dict]) -> list[dict]:
    runtimes = []
    import re as _re
    def _re_slug(_s, max_len=16):
        _s = _re.sub(r"[^a-z0-9]+", "-", (_s or "").strip().lower()).strip("-")
        if not _s:
            return ""
        if len(_s) > max_len:
            _m = _re.search(r"(\d+)$", _s)
            _tail = _m.group(1) if _m else _s[-3:]
            _s = (_s[: max_len - len(_tail) - 1] + "-" + _tail)[:max_len].strip("-")
        return _s
    def _tpl_slug(t):
        return _re_slug(t.get("name") or "") or f"t{t.get('id', 0)}"
    _used_slugs: dict = {}
    for t in sorted(templates, key=lambda t: (
        0 if t.get("platform") == "cubesandbox" else 1,
        0 if t.get("scope") == "system" else 1,
        t.get("provider_id", 0),
        t.get("template_id", ""),
    )):
        _provider_id = t.get("provider_id", 0)
        _platform = t.get("platform", "") or t.get("provider", "")
        _scope = t.get("scope", "system")
        if not _platform or _platform == "disabled":
            continue
        _provider_name = t.get("provider_name", "") or _platform
        _prov_s = _re_slug(_provider_name) or _platform
        _template_id = t.get("template_id", "")
        _template_name = t.get("name", "")
        _tpl_db_id = t.get("id", 0) or 0
        _tpl_s = _tpl_slug(t)
        if _tpl_s in _used_slugs and _used_slugs[_tpl_s] != _tpl_db_id:
            _tpl_s = f"t{_tpl_db_id}"
        _used_slugs[_tpl_s] = _tpl_db_id
        _preinstalled = t.get("preinstalled", False)
        _description = t.get("description", "")
        _disk_size_mb = t.get("disk_size_mb", 0)
        engines_raw = t.get("engines", "[]")
        try:
            _engines = json.loads(engines_raw) if isinstance(engines_raw, str) else (engines_raw or [])
        except Exception:
            _engines = []
        _agent_tags = ["all"] if _scope == "system" else []
        for _engine_type in _engines:
            _ri = json.dumps({
                "engine_type": _engine_type,
                "platform": _platform,
                "provider_id": _provider_id,
                "provider_name": _provider_name,
                "template_id": _template_id,
                "template_db_id": _tpl_db_id,
                "template_name": _template_name,
                "preinstalled": _preinstalled,
                "description": _description,
                "disk_size_mb": _disk_size_mb,
            })
            runtimes.append({
                "name": f"{_engine_type}:{_tpl_s}:{_prov_s}:{_provider_id}",
                "version": "",
                "healthy": True,
                "installed": True,
                "cli_path": "",
                "provider": _provider_name,
                "runtime_type": "cloud",
                "runtime_info": _ri,
                "agent_tags": _agent_tags,
            })
    return runtimes


def _sort_cubesandbox_first(templates: list[dict]) -> list[dict]:
    return sorted(templates, key=lambda t: (
        0 if t.get("platform") == "cubesandbox" else 1,
        0 if t.get("scope") == "system" else 1,
        t.get("provider_id", 0),
        t.get("template_id", ""),
    ))



class TestTemplateExpansion:

    def test_expand_single_template_single_engine(self):
        templates = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "name": "base",
             "engines": ["hermes"]},
        ]
        runtimes = _expand_templates(templates)
        assert len(runtimes) == 1
        assert runtimes[0]["name"] == "hermes:base:devbox:0"
        assert runtimes[0]["provider"] == "devbox"
        assert runtimes[0]["runtime_type"] == "cloud"
        assert runtimes[0]["healthy"] is True
        assert runtimes[0]["installed"] is True

    def test_expand_multi_engines(self):
        templates = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "name": "base",
             "engines": ["hermes", "opencode", "codex"]},
        ]
        runtimes = _expand_templates(templates)
        assert len(runtimes) == 3
        names = [r["name"] for r in runtimes]
        assert "hermes:base:devbox:0" in names
        assert "opencode:base:devbox:0" in names
        assert "codex:base:devbox:0" in names

    def test_expand_multiple_templates(self):
        templates = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "name": "base",
             "engines": ["hermes"]},
            {"provider": "cubesandbox", "platform": "cubesandbox", "provider_id": 1, "scope": "system", "template_id": "tpl-002", "name": "cube",
             "engines": ["hermes", "opencode"]},
        ]
        runtimes = _expand_templates(templates)
        assert len(runtimes) == 3
        providers = {r["provider"] for r in runtimes}
        assert "devbox" in providers
        assert "cubesandbox" in providers

    def test_cubesandbox_priority_sort(self):
        templates = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"]},
            {"provider": "cubesandbox", "platform": "cubesandbox", "provider_id": 1, "scope": "system", "template_id": "tpl-002", "engines": ["hermes"]},
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-003", "engines": ["opencode"]},
        ]
        sorted_templates = _sort_cubesandbox_first(templates)
        assert sorted_templates[0]["provider"] == "cubesandbox"
        assert all(t["provider"] == "devbox" for t in sorted_templates[1:])

    def test_expand_runtime_name_format(self):
        templates = [
            {"provider": "cubesandbox", "platform": "cubesandbox", "provider_id": 1, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"]},
        ]
        runtimes = _expand_templates(templates)
        assert runtimes[0]["name"] == "hermes:t0:cubesandbox:1"

    def test_expand_runtime_info_json_fields(self):
        templates = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "name": "base-tpl",
             "preinstalled": True, "description": "base image", "disk_size_mb": 20480,
             "engines": ["hermes"]},
        ]
        runtimes = _expand_templates(templates)
        ri = json.loads(runtimes[0]["runtime_info"])
        assert ri["engine_type"] == "hermes"
        assert ri["platform"] == "devbox"
        assert ri["provider_id"] == 0
        assert ri["provider_name"] == "devbox"
        assert ri["template_id"] == "tpl-001"
        assert ri["template_name"] == "base-tpl"
        assert ri["preinstalled"] is True
        assert ri["description"] == "base image"
        assert ri["disk_size_mb"] == 20480

    def test_expand_engines_json_string(self):
        templates = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001",
             "engines": '["hermes", "opencode"]'},
        ]
        runtimes = _expand_templates(templates)
        assert len(runtimes) == 2
        names = {r["name"] for r in runtimes}
        assert names == {"hermes:t0:devbox:0", "opencode:t0:devbox:0"}



class TestRefreshTemplates:

    def _make_templates(self) -> list[dict]:
        return [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "name": "base",
             "engines": ["hermes"]},
        ]

    def _reset_refresh_state(self):
        if hasattr(_refresh_templates, "_last_hash"):
            delattr(_refresh_templates, "_last_hash")
        if hasattr(_refresh_templates, "_last_names"):
            delattr(_refresh_templates, "_last_names")
        if hasattr(_refresh_templates, "_last_runtimes"):
            delattr(_refresh_templates, "_last_runtimes")

    def setup_method(self):
        self._reset_refresh_state()

    @pytest.mark.asyncio
    async def test_refresh_templates_no_change_no_reregister(self):
        templates = self._make_templates()
        config = {"device_name": "test-device"}

        client = MagicMock()
        client.get_templates = AsyncMock(return_value=templates)
        client.register = AsyncMock(return_value=([1], ""))

        await _refresh_templates(client, config)
        assert client.register.call_count == 1

        await _refresh_templates(client, config)
        assert client.register.call_count == 1

    @pytest.mark.asyncio
    async def test_refresh_templates_changed_reregister(self):
        templates_v1 = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"]},
        ]
        templates_v2 = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": ["hermes", "opencode"]},
        ]
        config = {"device_name": "test-device"}

        client = MagicMock()
        client.get_templates = AsyncMock(side_effect=[templates_v1, templates_v2])
        client.register = AsyncMock(return_value=([1, 2], ""))

        await _refresh_templates(client, config)
        assert client.register.call_count == 1

        await _refresh_templates(client, config)
        assert client.register.call_count == 2

    @pytest.mark.asyncio
    async def test_refresh_templates_empty_list_skips(self):
        config = {"device_name": "test-device"}
        client = MagicMock()
        client.get_templates = AsyncMock(return_value=[])

        await _refresh_templates(client, config)
        client.register.assert_not_called()

    @pytest.mark.asyncio
    async def test_refresh_templates_new_runtime_returns_rid_map(self):
        templates_v1 = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 3, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"]},
        ]
        templates_v2 = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 3, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"]},
            {"provider": "devbox", "platform": "devbox", "provider_id": 3, "scope": "system", "template_id": "tpl-opencode", "engines": ["opencode"]},
        ]
        config = {"device_name": "test-device"}

        client = MagicMock()
        client.get_templates = AsyncMock(side_effect=[templates_v1, templates_v2])
        client.register = AsyncMock(side_effect=[([4], ""), ([7], "")])

        new_map_1, deleted_1, _rt1 = await _refresh_templates(client, config)
        assert client.register.call_count == 1

        new_map_2, deleted_2, _rt2 = await _refresh_templates(client, config)
        assert client.register.call_count == 2
        assert new_map_2 == {"opencode:t0:devbox:3": 7}, \
            f"新增引擎必须返回 rid 映射供心跳列表 append，got {new_map_2}"
        assert deleted_2 == set()

    @pytest.mark.asyncio
    async def test_refresh_templates_changed_info_returns_empty_map(self):
        templates_v1 = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 3, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"], "description": "old"},
        ]
        templates_v2 = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 3, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"], "description": "new"},
        ]
        config = {"device_name": "test-device"}

        client = MagicMock()
        client.get_templates = AsyncMock(side_effect=[templates_v1, templates_v2])
        client.register = AsyncMock(side_effect=[([4], ""), ([4], "")])

        await _refresh_templates(client, config)
        new_map, deleted, _rts = await _refresh_templates(client, config)
        assert client.register.call_count == 2
        assert new_map == {}, "老引擎 info 变化不该进 new_map（rid 已在心跳列表）"
        assert deleted == set()

    @pytest.mark.asyncio
    async def test_refresh_templates_deleted_templates_set_offline(self):
        templates_v1 = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"]},
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-002", "engines": ["opencode"]},
        ]
        templates_v2 = [
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"]},
        ]
        config = {"device_name": "test-device"}

        client = MagicMock()
        client.get_templates = AsyncMock(side_effect=[templates_v1, templates_v2])
        client.register = AsyncMock(return_value=([1, 2], ""))

        await _refresh_templates(client, config)
        first_call_count = client.register.call_count

        await _refresh_templates(client, config)
        assert client.register.call_count > first_call_count

        last_call_args = client.register.call_args
        last_runtimes = last_call_args.kwargs.get("runtimes") or last_call_args.args[0]
        offline_names = [r["name"] for r in last_runtimes if not r.get("healthy", True)]
        assert "opencode:t0:devbox:0" in offline_names



class TestClaimPredicate:

    def test_claim_decision_dataclass(self):
        d1 = ClaimDecision(allowed=True)
        assert d1.allowed is True
        assert d1.reason == ""

        d2 = ClaimDecision(allowed=False, reason="no key")
        assert d2.allowed is False
        assert d2.reason == "no key"

        with pytest.raises(AttributeError):
            d1.allowed = False

    def test_llm_credential_predicate_cloud_with_key(self):
        mock_reader = MagicMock()
        mock_reader.query_llm_env.return_value = {
            "_LLM_API_KEY": "sk-test-123",
            "_LLM_PROVIDER": "openai",
        }
        pred = LlmCredentialPredicate(credential_reader=mock_reader)
        task = {"runtime_type": "cloud", "user_id": 42}
        decision = pred.check(task, runtime_id=1)
        assert decision.allowed is True
        mock_reader.query_llm_env.assert_called_once_with(42, "")

    def test_llm_credential_predicate_cloud_no_key(self):
        mock_reader = MagicMock()
        mock_reader.query_llm_env.return_value = {"_LLM_API_KEY": ""}
        pred = LlmCredentialPredicate(credential_reader=mock_reader)
        task = {"runtime_type": "cloud", "user_id": 42}
        decision = pred.check(task, runtime_id=1)
        assert decision.allowed is False
        assert "no LLM credentials" in decision.reason

    def test_llm_credential_predicate_non_cloud_pass(self):
        mock_reader = MagicMock()
        pred = LlmCredentialPredicate(credential_reader=mock_reader)
        task = {"runtime_type": "local", "user_id": 42}
        decision = pred.check(task, runtime_id=1)
        assert decision.allowed is True
        mock_reader.query_llm_env.assert_not_called()

    @pytest.mark.asyncio
    async def test_claim_chain_fail_open_on_exception(self):
        class BoomPredicate:
            def check(self, task, runtime_id):
                raise RuntimeError("DB connection lost")

        chain = ClaimPredicateChain([BoomPredicate()])
        decision = chain.check({"user_id": 1}, runtime_id=1)
        assert decision.allowed is True



class TestEngineSelect:

    def test_engine_name_zero_returns_empty(self):
        from src.domains.runtime.engine.engine_select import engine_name
        assert engine_name(0) == ""



class TestTemplateExpansionEdgeCases:

    def _expand(self, templates):
        from src.domains.runtime.engine.cloud_worker import _expand_templates
        return _expand_templates(templates)

    def test_engines_empty_list(self):
        runtimes = self._expand([
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": []},
        ])
        assert runtimes == []

    def test_engines_missing(self):
        runtimes = self._expand([
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001"},
        ])
        assert runtimes == []

    def test_engines_invalid_json_string(self):
        runtimes = self._expand([
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": "{invalid json}"},
        ])
        assert runtimes == []

    def test_engines_invalid_json_partial(self):
        runtimes = self._expand([
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": "[\"hermes\","},
        ])
        assert runtimes == []

    def test_provider_disabled_skipped(self):
        runtimes = self._expand([
            {"provider": "disabled", "platform": "disabled", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"]},
        ])
        assert runtimes == []

    def test_provider_empty_string_skipped(self):
        runtimes = self._expand([
            {"provider": "", "template_id": "tpl-001", "engines": ["hermes"]},
        ])
        assert runtimes == []

    def test_multiple_templates_same_provider(self):
        runtimes = self._expand([
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "name": "base",
             "engines": ["hermes"]},
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-002", "name": "full",
             "engines": ["opencode", "codex"]},
        ])
        assert len(runtimes) == 3
        names = [r["name"] for r in runtimes]
        assert "hermes:base:devbox:0" in names
        assert "opencode:full:devbox:0" in names
        assert "codex:full:devbox:0" in names
        for r in runtimes:
            ri = json.loads(r["runtime_info"])
            if ri["engine_type"] == "hermes":
                assert ri["template_id"] == "tpl-001"
                assert ri["template_name"] == "base"
            elif ri["engine_type"] == "opencode":
                assert ri["template_id"] == "tpl-002"
                assert ri["template_name"] == "full"
            elif ri["engine_type"] == "codex":
                assert ri["template_id"] == "tpl-002"

    def test_mixed_disabled_and_valid(self):
        runtimes = self._expand([
            {"provider": "disabled", "platform": "disabled", "provider_id": 0, "scope": "system", "template_id": "tpl-x", "engines": ["hermes"]},
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": ["opencode"]},
        ])
        assert len(runtimes) == 1
        assert runtimes[0]["name"] == "opencode:t0:devbox:0"

    def test_runtime_info_uses_engine_type_not_agent_type(self):
        runtimes = self._expand([
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"]},
        ])
        ri = json.loads(runtimes[0]["runtime_info"])
        assert "engine_type" in ri
        assert ri["engine_type"] == "hermes"
        assert "agent_type" not in ri

    def test_cubesandbox_priority_sort_in_expand(self):
        runtimes = self._expand([
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system", "template_id": "tpl-001", "engines": ["hermes"]},
            {"provider": "cubesandbox", "platform": "cubesandbox", "provider_id": 1, "scope": "system", "template_id": "tpl-002", "engines": ["hermes"]},
        ])
        assert runtimes[0]["provider"] == "cubesandbox"
        assert runtimes[1]["provider"] == "devbox"


class TestMultiTemplatePerEngine:

    def test_same_engine_two_templates_two_rows(self):
        runtimes = _expand_templates([
            {"provider": "cubesandbox", "platform": "cubesandbox", "provider_id": 38, "scope": "user",
             "template_id": "tpl-a", "id": 25, "name": "hermes-git-acp", "engines": ["hermes"]},
            {"provider": "cubesandbox", "platform": "cubesandbox", "provider_id": 38, "scope": "user",
             "template_id": "tpl-b", "id": 29, "name": "hermes-git", "engines": ["hermes"]},
        ])
        assert len(runtimes) == 2
        names = {r["name"] for r in runtimes}
        assert names == {"hermes:hermes-git-acp:cubesandbox:38", "hermes:hermes-git:cubesandbox:38"}

    def test_slug_collision_falls_back_to_db_id(self):
        runtimes = _expand_templates([
            {"provider": "devbox", "platform": "devbox", "provider_id": 3, "scope": "system",
             "template_id": "tpl-1", "id": 11, "name": "My Template!", "engines": ["hermes"]},
            {"provider": "devbox", "platform": "devbox", "provider_id": 3, "scope": "system",
             "template_id": "tpl-2", "id": 12, "name": "my-template", "engines": ["hermes"]},
        ])
        names = [r["name"] for r in runtimes]
        assert len(set(names)) == 2, f"slug 撞名未兜底: {names}"
        assert "hermes:my-template:devbox:3" in names
        assert "hermes:t12:devbox:3" in names

    def test_empty_name_uses_db_id(self):
        runtimes = _expand_templates([
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system",
             "template_id": "tpl-x", "id": 7, "engines": ["opencode"]},
        ])
        assert runtimes[0]["name"] == "opencode:t7:devbox:0"

    def test_runtime_info_carries_template_db_id(self):
        import json as _j
        runtimes = _expand_templates([
            {"provider": "devbox", "platform": "devbox", "provider_id": 3, "scope": "system",
             "template_id": "tpl-1", "id": 11, "name": "base", "engines": ["hermes"]},
        ])
        ri = _j.loads(runtimes[0]["runtime_info"])
        assert ri["template_db_id"] == 11

    def test_long_name_slug_truncated_keep_tail_digits(self):
        runtimes = _expand_templates([
            {"provider": "devbox", "platform": "devbox", "provider_id": 0, "scope": "system",
             "template_id": "tpl-l", "id": 1, "name": "a-very-long-template-name-0007", "engines": ["hermes"]},
        ])
        seg = runtimes[0]["name"].split(":")[1]
        assert len(seg) <= 16 and seg.endswith("0007"), seg

    def test_provider_name_segment(self):
        runtimes = _expand_templates([
            {"provider": "cubesandbox", "platform": "cubesandbox", "provider_id": 38, "scope": "user",
             "provider_name": "cubesandbox-sbx-e2e", "template_id": "tpl-a", "id": 25, "name": "hermes-git-acp",
             "engines": ["hermes"]},
        ])
        assert runtimes[0]["name"] == "hermes:hermes-git-acp:cubesandbox--e2e:38"

    def test_provider_name_fallback_platform(self):
        runtimes = _expand_templates([
            {"provider": "devbox", "platform": "devbox", "provider_id": 3, "scope": "system",
             "template_id": "tpl-1", "id": 11, "name": "base", "engines": ["hermes"]},
        ])
        assert runtimes[0]["name"] == "hermes:base:devbox:3"
