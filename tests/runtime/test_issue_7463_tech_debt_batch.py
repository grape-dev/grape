"""Issue #7463：PR #3672/#3826 收敛遗留项的行为回归。

覆盖 OBS 引用单写格式必须按绑定技能名取键——多技能载荷取首个键会拉到非绑定技能包，
随后物化校验失败并把任务归为可重派（QA 双轨第 13 轮）。
"""
from src.domains.runtime.engine import agent


def test_obs_ref_key_follows_bound_skill():
    skill_files = {
        "sre-cli": {"__obs_key__": "skills/sre-cli/sre-cli.zip"},
        "coding-cli": {"__obs_key__": "skills/coding-cli/coding-cli.zip"},
    }
    assert agent._select_obs_ref_key(skill_files, "coding-cli") == \
        "skills/coding-cli/coding-cli.zip"


def test_obs_ref_key_single_entry_falls_back_without_skill():
    skill_files = {"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}}
    assert agent._select_obs_ref_key(skill_files, "") == \
        "skills/qa-cli/qa-cli.zip"


def test_obs_ref_key_ignores_non_matching_skill():
    skill_files = {
        "sre-cli": {"__obs_key__": "skills/sre-cli/sre-cli.zip"},
        "coding-cli": {"__obs_key__": "skills/coding-cli/coding-cli.zip"},
    }
    assert agent._select_obs_ref_key(skill_files, "qa-cli") == ""