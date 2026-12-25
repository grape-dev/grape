import pytest


class TestCloudEngineTagDerivation:
    def test_cloud_four_segment_name_derives_by_engine_type(self):
        from src.domains.runtime.engine.agent_tags import derive_agent_tags
        tags = derive_agent_tags("hermes:hermes-git-acp:s2:4", "repo", None,
                                 engine_type="hermes")
        assert "engine:hermes" in tags
        assert not any(t == "engine:hermes:hermes-git-acp:s2:4" for t in tags), \
            "云四段名不得作为 engine: 标签值（selector 精确匹配永不命中）"

    def test_local_engine_falls_back_to_name(self):
        from src.domains.runtime.engine.agent_tags import derive_agent_tags
        tags = derive_agent_tags("hermes", "global", None)
        assert "engine:hermes" in tags
        assert "scope:global" in tags

    def test_selector_matches_cloud_engine_by_type(self):
        from src.domains.runtime.engine.agent_tags import derive_agent_tags
        from src.domains.runtime.engine.engine_select import _selector_match
        tags = derive_agent_tags("opencode:hermes-git-a-ode:s2:4", "repo", None,
                                 engine_type="opencode")
        assert _selector_match({"tags": ["engine:opencode"]}, set(tags))
        assert not _selector_match({"tags": ["engine:hermes"]}, set(tags)), \
            "engine_type=opencode 的云引擎不得命中 engine:hermes"

    def test_reachability_query_hits_cloud_engine(self):
        from src.domains.runtime.engine.agent_tags import derive_agent_tags
        from src.domains.runtime.engine.engine_select import _selector_match
        tags = set(derive_agent_tags("hermes:hermes-git-acp:s2:4", "repo", None,
                                     engine_type="hermes"))
        sel = {"tags": ["engine:hermes", "scope:repo"]}
        assert _selector_match(sel, tags)
        assert not _selector_match({"tags": ["engine:hermes", "scope:user"]}, tags)
