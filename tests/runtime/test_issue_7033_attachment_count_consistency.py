"""Issue #7033：issues detail.attachments_count 恒等于附件清单条数。

`_repo_keys_of` 给出的候选集含裸键与各平台前缀别名，它们映射到同一个
(owner, repo) 附件存储前缀；逐别名枚举会把同一批附件重复计数（1 个附件被数成
5 个）。本用例覆盖 0 / 1 / 多条附件下的同源同口径，以及仓库级聚合、单 issue
清单、详情计数三条读路径的一致性。
"""
from __future__ import annotations

import os

import pytest

# 候选集形态与 `_repo_keys_of` 一致：裸键 + 每个平台前缀别名，指向同一 owner/repo。
REPO_ALIASES = [
    "own/repo7033a",
    "gitcode:own/repo7033a",
    "gitee:own/repo7033a",
    "github:own/repo7033a",
    "gitlab:own/repo7033a",
]

ISSUE = "9"


class _FakeObs:
    """模拟 OBS：对象键已剥全局前缀，入参前缀可带全局前缀（与 ObsStorage 幂等）。"""

    def __init__(self, keys: list[str]):
        self.keys = keys

    def list_objects_with_meta(self, prefix: str, cursor: str = "", limit: int = 1000):
        from src.kernel.config import OBS_PREFIX
        _gp = (OBS_PREFIX or "").strip("/")
        p = prefix[len(_gp) + 1:] if _gp and prefix.startswith(_gp + "/") else prefix
        return [{"key": k, "size": 5} for k in self.keys if k.startswith(p)], None

    def temporary_url(self, key: str, expires: int = 300) -> str:
        return f"https://obs.example/{key}?Expires={expires}"


def _keys(n: int) -> list[str]:
    names = ["spec.md", "img.png", "data.zip"]
    return [f"issue_attachments/own/repo7033a/{ISSUE}/{names[i]}" for i in range(n)]


def _patch_storage(monkeypatch, keys: list[str]):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod
    fake = _FakeObs(keys)
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    ri._ATTACH_CACHE.clear()
    return fake


@pytest.mark.parametrize("count", [0, 1, 3])
def test_repo_batch_dedupes_provider_aliases(monkeypatch, count):
    import src.domains.runtime.routes.issues as ri
    _patch_storage(monkeypatch, _keys(count))
    batch = ri._issue_attachments_batch_uncached(REPO_ALIASES)
    assert len(batch.get(ISSUE, [])) == count


@pytest.mark.parametrize("count", [0, 1, 3])
def test_list_and_count_share_one_query(monkeypatch, count):
    import src.domains.runtime.issues_center as ic
    _patch_storage(monkeypatch, _keys(count))
    atts = ic._attach_list("own", "repo7033a", ISSUE)
    assert len(atts) == count
    assert ic._attach_count("own", "repo7033a", ISSUE) == len(atts)


def test_detail_count_equals_list_across_aliases(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.issues_center as ic
    import src.domains.runtime.pipeline_status as ps

    _patch_storage(monkeypatch, _keys(3))
    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: list(REPO_ALIASES))
    monkeypatch.setattr(ri, "_enforce_session_repo_scope", lambda u, ks: None)
    monkeypatch.setattr(ri, "_repo_is_hosted", lambda o, r: True)
    monkeypatch.setattr(ri, "_issue_stage_map",
                        lambda ks, numbers=None, include_detail=False: {ISSUE: {"stage": "vod"}})
    monkeypatch.setattr(ri, "_task_status_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {ISSUE: []})
    monkeypatch.setattr(ri, "_issue_title_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_pipeline_from_events",
                        lambda rk, n, evs: {"issue": {}, "summary": "", "status": "unknown",
                                            "segments": []})
    monkeypatch.setattr(ps, "load_issue_business_status", lambda ks, n: ("", ""))
    monkeypatch.setattr(ps, "load_segment_task_refs", lambda ks, seqs: {})
    monkeypatch.setattr(ps, "enrich_pipeline_business_status", lambda *a, **k: None)
    monkeypatch.setattr(ps, "_pipeline_segment_seqs", lambda p: [])

    out = ri.get_issue_detail("own", "repo7033a", ISSUE, user={"id": 1, "auth_type": "jwt"})
    listed = ic._attach_list("own", "repo7033a", ISSUE)
    assert out["attachments_count"] == len(listed) == 3
    # 同一存储前缀只枚举一次：多平台别名不再把 1 个附件数成多条
    assert sorted(a["filename"] for a in listed) == ["data.zip", "img.png", "spec.md"]


def test_issue_dirs_single_source(monkeypatch):
    import src.domains.runtime.issues_center as ic
    # 已建单：只看本单目录，共享 pending 不计入（建单时已迁移）
    assert ic._attach_issue_dirs(7033) == ["7033"]
    assert ic._attach_issue_dirs("7033") == ["7033"]
    # 未建单：只有建单前临时目录
    assert ic._attach_issue_dirs(None) == ["pending"]
    assert ic._attach_issue_dirs("") == ["pending"]


def test_local_backend_count_equals_list(monkeypatch, tmp_path):
    import src.domains.runtime.issues_center as ic
    import src.domains.runtime.storage as storage_mod

    monkeypatch.setattr(storage_mod, "get_storage", lambda: None)
    monkeypatch.setattr(ic, "WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr("src.domains.mgmt.public.get_browser_callback_url",
                        lambda: "https://grape.test")
    ic._attach_save("own", "repo7033a", ISSUE, "a.md", b"1")
    ic._attach_save("own", "repo7033a", ISSUE, "b.png", b"2")
    # 目录项不是附件：计数与清单都必须跳过
    os.makedirs(os.path.join(ic._attach_base_dir("own", "repo7033a", ISSUE), "sub"))

    atts = ic._attach_list("own", "repo7033a", ISSUE)
    assert [a["filename"] for a in atts] == ["a.md", "b.png"]
    assert ic._attach_count("own", "repo7033a", ISSUE) == len(atts) == 2