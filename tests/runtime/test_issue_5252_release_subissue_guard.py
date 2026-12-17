"""Issue #5252：发布子单 webhook 回声守卫源码契约。

发布子单由发布入口直通 sre（Issue #627 Plan C），其 issue_opened 回声不得再路由 vod。
守卫判定必须先于 set_issue_stage，命中后 append_skipped_event(reason='release_subissue')
并 return。本测试锁定唯一实现（src/domains/runtime/pipeline/event_pipeline.py）的源码顺序。
"""

import inspect


def _run_pipeline_source() -> str:
    from src.domains.runtime.pipeline import event_pipeline as ep
    return (inspect.getsource(ep.run_pipeline) + "".join(inspect.getsource(f) for f in ep.PIPELINE_STAGE_FUNCS))


def test_release_subissue_guard_precedes_stage_init():
    src = _run_pipeline_source()
    _guard = src.find("is_release_subissue(repo_key, _rel_rid)")
    _stage = src.find("set_issue_stage(repo_key, _rid,")
    assert _guard != -1, "run_pipeline 必须恢复 is_release_subissue 回声守卫"
    assert _stage != -1, "issue_opened 生命周期阶段初始化应存在"
    assert _guard < _stage, "发布子单判定必须先于 set_issue_stage"


def test_release_subissue_guard_uses_true_import_path():
    src = _run_pipeline_source()
    assert "from src.domains.runtime.issues_center import is_release_subissue" in src
    assert 'append_skipped_event(repo_key, event_type, "release_subissue"' in src
    assert "return _PIPELINE_STOP" in src