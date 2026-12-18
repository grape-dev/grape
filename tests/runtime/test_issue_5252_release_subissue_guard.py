"""Issue #5252：发布子单 webhook 回声守卫源码契约。

发布子单由发布入口直通 sre（Issue #627 Plan C），其 issue_opened 回声不得再路由 vod。
守卫判定必须先于 set_issue_stage，命中后 append_skipped_event(reason='release_subissue')
并以 _PIPELINE_STOP 早退。本测试锁定唯一实现的源码顺序（按执行段定位）。
"""

import inspect


def _stage_source_containing(anchor: str) -> str:
    from src.domains.runtime.pipeline import event_pipeline as ep

    for stage in ep.PIPELINE_STAGE_FUNCS:
        src = inspect.getsource(stage)
        if anchor in src:
            return src
    raise AssertionError(f"no pipeline stage contains {anchor!r}")


def test_release_subissue_guard_precedes_stage_init():
    guard = "is_release_subissue(repo_key, _rel_rid)"
    stage = "set_issue_stage(repo_key, _rid,"
    src = _stage_source_containing(guard)
    assert stage in src, "发布子单守卫与其后的 set_issue_stage 必须在同一路由段"
    assert src.find(guard) < src.find(stage), "发布子单判定必须先于 set_issue_stage"


def test_release_subissue_guard_uses_true_import_path():
    src = _stage_source_containing("is_release_subissue(repo_key, _rel_rid)")
    assert "from src.domains.runtime.issues_center import is_release_subissue" in src
    skip_at = src.find('append_skipped_event(repo_key, event_type, "release_subissue"')
    assert skip_at != -1, "命中后须 append_skipped_event(reason='release_subissue')"
    stop_at = src.find("return _PIPELINE_STOP", skip_at)
    assert stop_at != -1, "命中后须以 _PIPELINE_STOP 早退"
    assert stop_at < src.find("set_issue_stage(repo_key, _rid,"), \
        "早退必须先于 set_issue_stage"