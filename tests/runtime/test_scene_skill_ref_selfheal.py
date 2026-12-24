import pathlib
import re

import src.domains.mgmt.public as mgmt_public
from src.domains.runtime.storage import scene_sync

NODES = [{"skill": "vod", "skill_id": 0}, {"skill": "implementation"}]


def _stub_mgmt(monkeypatch, unresolved: int):
    monkeypatch.setattr("src.kernel.domain_read.mgmt_lib", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_public, "count_unresolved_scene_skill_ref", lambda sid: unresolved)


def test_selfheal_rebuilds_when_refs_unresolved(monkeypatch):
    _stub_mgmt(monkeypatch, 2)
    seen = {}
    monkeypatch.setattr(
        scene_sync, "_rebuild_scene_skill_ref",
        lambda market_id, nodes, name="", repo_key="": seen.update(market_id=market_id, name=name))
    scene_sync._repair_scene_skill_ref_if_unresolved("demo", 42, NODES)
    assert seen.get("market_id") == 42 and seen.get("name") == "demo"


def test_selfheal_skips_when_all_resolved(monkeypatch):
    _stub_mgmt(monkeypatch, 0)
    called = []
    monkeypatch.setattr(scene_sync, "_rebuild_scene_skill_ref", lambda *a, **k: called.append(a))
    scene_sync._repair_scene_skill_ref_if_unresolved("demo", 42, NODES)
    assert called == [], "没有未解析引用时不应写库"


def test_selfheal_skips_without_market_id(monkeypatch):
    _stub_mgmt(monkeypatch, 3)
    called = []
    monkeypatch.setattr(scene_sync, "_rebuild_scene_skill_ref", lambda *a, **k: called.append(a))
    scene_sync._repair_scene_skill_ref_if_unresolved("demo", 0, NODES)
    assert called == [], "market_id 未知时无法定位归属行，不应重建"


def test_declared_skill_nodes_decision():
    assert scene_sync._declares_skill_nodes([{"skill": "vod"}]) is True
    assert scene_sync._declares_skill_nodes([{"skill": ""}, {"skill": "  "}]) is False
    assert scene_sync._declares_skill_nodes([]) is False
    assert scene_sync._declares_skill_nodes(None) is False


def test_runtime_domain_never_queries_foreign_scene_skill_ref():
    root = pathlib.Path(scene_sync.__file__).resolve().parents[1]
    pat = re.compile(r"\b(FROM|INTO|UPDATE)\s+scene_skill_ref\b", re.I)
    offenders = sorted(str(p.relative_to(root)) for p in root.rglob("*.py")
                       if pat.search(p.read_text(encoding="utf-8")))
    assert offenders == [], f"runtime 域出现 scene_skill_ref 直读: {offenders}"
