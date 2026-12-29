from src.domains.mgmt.knowledge import derive_knowledge_description, derive_knowledge_name


def test_knowledge_name_resolves_role_source():
    assert derive_knowledge_name("project", agent_type="vod") == "项目知识 - VOD Agent"
    assert derive_knowledge_name("project", agent_type="coding") == "项目知识 - Coding Agent"
    assert derive_knowledge_name("project") == "项目知识"
    assert derive_knowledge_name("issue_agent", agent_type="aligner", issue_num=7) == "Issue #7 - VOD Agent 知识"
    assert derive_knowledge_name("issue_agent", agent_type="custom", issue_num=5) == "Issue #5 - custom 知识"


def test_knowledge_description_resolves_role_source():
    assert (
        derive_knowledge_description("project", agent_type="vod")
        == "VOD Agent：收集需求、引导澄清并收敛为清晰目标 沉淀的项目级经验"
    )
    assert derive_knowledge_description("project") == "Agent 沉淀的项目级经验"
    assert (
        derive_knowledge_description("issue_agent", agent_type="coding", issue_num=5)
        == "Issue #5 Coding Agent：编写代码、修改文件、运行构建与测试 沉淀的经验"
    )
    assert derive_knowledge_description("issue_agent", agent_type="custom", issue_num=5) == "Issue #5 custom 沉淀的经验"