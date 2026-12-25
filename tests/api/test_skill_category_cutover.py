from collections import Counter
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

from src.domains.mgmt.migrations.skill_category_cutover_dict import (
    MIGRATION as MGMT_MIGRATION,
)
from src.domains.runtime.migrations.skill_category_cutover import (
    EXPECTED_DISTRIBUTION,
    OFFICIAL_SKILL_L2_MAP,
    MIGRATION as RT_MIGRATION,
)
from src.kernel.category import (
    CATEGORY_DICT_SEED as _CATEGORY_DICT_SEED,
    category_dict_seed_id,
)



def test_migration_registration_contract():
    assert MGMT_MIGRATION["version"] == "202611230001"
    assert MGMT_MIGRATION["kind"] == "backfill"
    assert MGMT_MIGRATION["domains"] == ("mgmt",)
    assert callable(MGMT_MIGRATION["post_check"])
    assert RT_MIGRATION["version"] == "202611230002"
    assert RT_MIGRATION["kind"] == "backfill"
    assert RT_MIGRATION["domains"] == ("runtime",)
    assert callable(RT_MIGRATION["post_check"])


def test_migration_sql_lives_in_owner_domain():
    db_setup = (REPO / "src" / "api" / "db_setup.py").read_text(encoding="utf-8")
    i = db_setup.find("from src.domains.mgmt.migrations.skill_category_cutover_dict import")
    assert i > 0, "db_setup.py 缺 cutover 接线"
    wiring = db_setup[i:i + 900]
    assert "from src.domains.mgmt.migrations.skill_category_cutover_dict import" in wiring
    assert "from src.domains.runtime.migrations.skill_category_cutover import" in wiring
    assert "_OFFICIAL_SKILL_L2_MAP" not in db_setup



REGISTRY_OFFICIAL_SKILLS = frozenset({
    "article-coding",
    "article-issue",
    "article-qa",
    "article-sre",
    "article-vod",
    "grape-skill-coding",
    "open-source-compliance-review",
    "org-aggregate-cli",
    "org-dispatch-cli",
    "org-intake-cli",
    "proj-coding",
    "proj-issue",
    "proj-qa",
    "proj-sre",
    "proj-vod",
    "_template", "ai-blog-generation", "auto-review-pr", "blog-issue",
    "blog-manager", "blog-publish", "blog-vod", "build-debug",
    "changelog-gen", "chat", "chat-cli", "cloud-deploy",
    "coding-cli", "coding-mattpocock", "common-skill-creator", "common-skill-tester",
    "deploy-cli", "deploy-guard", "devbridge-deploy", "domain-coding",
    "domain-deploy", "domain-issue", "domain-qa", "domain-vod",
    "event-dialogue", "grape-skill-generator", "grape-skill-issue", "grape-skill-uploader",
    "grape-skill-validator", "grape-vod-cli", "huawei-cloud", "huawei-cloud-devbridge-deploy",
    "iac-coding", "iac-issue", "iac-qa", "iac-sre",
    "iac-vod", "im-notify", "impact-analysis", "implementation",
    "incident-triage", "issue", "issue-advance", "issue-cli",
    "issue-mattpocock", "issue-multitask", "narrated-explainer-video", "nine-grid-storyboard",
    "novel-to-manga", "org-repo-analyzer", "os-disk-list", "plugin-creator",
    "plugin-publish", "plugin-tester", "pr", "qa",
    "qa-cli", "qa-mattpocock", "qwen-image-generation", "repo-onboarding",
    "rest-api-skill-creator", "rest-api-skill-tester", "runtime-install", "skill-creator",
    "skill-issue", "skill-pr", "skill-publish", "skill-tester",
    "vod", "vod-advance", "vod-cli", "vod-mattpocock",
    "vod-strict", "wan-video-generation",
})

KNOWN_DEV_ONLY = frozenset({"cce-terrapilot", "egress-test"})


def test_map_entries_unique():
    names = [n for n, _ in OFFICIAL_SKILL_L2_MAP]
    assert len(names) == len(set(names)), "skill_name 重复：唯一性被破坏"


def test_map_aligned_with_registry():
    names = {n for n, _ in OFFICIAL_SKILL_L2_MAP}
    missing = REGISTRY_OFFICIAL_SKILLS - names
    assert not missing, f"映射表漏配注册表内 official 技能: {sorted(missing)}"
    extra = names - REGISTRY_OFFICIAL_SKILLS
    assert extra == KNOWN_DEV_ONLY, (
        f"映射表相对注册表的漂移超出已知死条目: {sorted(extra)}"
        "（新增/删除条目须同步 REGISTRY_OFFICIAL_SKILLS 与 KNOWN_DEV_ONLY）")


def test_all_l2_slugs_resolvable_in_seed():
    id_by_slug = {}
    for idx, row in enumerate(_CATEGORY_DICT_SEED):
        id_by_slug[row[3]] = category_dict_seed_id(_CATEGORY_DICT_SEED, idx)
    missing = sorted({slug for _, slug in OFFICIAL_SKILL_L2_MAP} - set(id_by_slug))
    assert not missing, f"种子字典缺二级 slug: {missing}"



def test_pinned_ids_and_decisions():
    id_by_slug = {}
    l1_of_l2 = {}
    for idx, row in enumerate(_CATEGORY_DICT_SEED):
        id_by_slug[row[3]] = category_dict_seed_id(_CATEGORY_DICT_SEED, idx)
        if int(row[1]) == 2:
            l1_of_l2[row[3]] = id_by_slug.get(row[0], 0)
    from src.domains.mgmt.migrations.skill_category_cutover_dict import NEW_L2_SLUG
    assert id_by_slug[NEW_L2_SLUG] == 100109
    assert l1_of_l2[NEW_L2_SLUG] == 1001
    assert dict(OFFICIAL_SKILL_L2_MAP)["org-repo-analyzer"] == "it-rd-test-quality"
    assert id_by_slug["it-rd-test-quality"] == 100104


def test_distribution_pinned():
    c = Counter(slug for _, slug in OFFICIAL_SKILL_L2_MAP)
    assert dict(c) == EXPECTED_DISTRIBUTION, f"归属分布漂移: {dict(c)}"



def _make_conn():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE skill (skill_name TEXT, scope TEXT, cat_l1_id INTEGER DEFAULT 0,"
        " cat_l2_id INTEGER DEFAULT 0, category_id INTEGER DEFAULT 0)")
    return conn


def test_fn_raises_when_no_official_skills():
    import src.domains.runtime.migrations.skill_category_cutover as mod

    conn = _make_conn()
    with pytest.raises(RuntimeError, match="官方技能尚未入库"):
        mod.cutover_official_skills(conn=conn)


def test_fn_raises_when_db_has_unmapped_official():
    import src.domains.runtime.migrations.skill_category_cutover as mod

    conn = _make_conn()
    conn.execute("INSERT INTO skill (skill_name, scope) VALUES ('vod', 'official')")
    conn.execute(
        "INSERT INTO skill (skill_name, scope) VALUES ('brand-new-official', 'official')")
    conn.commit()
    with pytest.raises(RuntimeError, match="未被映射表覆盖"):
        mod.cutover_official_skills(conn=conn)
    row = conn.execute(
        "SELECT cat_l1_id, cat_l2_id FROM skill WHERE skill_name='vod'").fetchone()
    assert row == (0, 0), f"raise 前不应写入，实际 {row}"


def test_fn_warns_and_stamps_when_map_has_extra(monkeypatch):
    import src.domains.runtime.migrations.skill_category_cutover as mod
    import src.kernel.config as config_mod

    warnings: list = []
    infos: list = []
    fake_log = type("_L", (), {
        "warning": staticmethod(lambda msg: warnings.append(msg)),
        "info": staticmethod(lambda msg: infos.append(msg)),
    })
    monkeypatch.setattr(config_mod, "log", fake_log)

    conn = _make_conn()
    for name in sorted(REGISTRY_OFFICIAL_SKILLS):
        conn.execute(
            "INSERT INTO skill (skill_name, scope) VALUES (?, 'official')", (name,))
    conn.commit()

    mod.cutover_official_skills(conn=conn)

    assert len(warnings) == 1, f"应聚合为 1 条 WARNING，实际 {len(warnings)}"
    assert "cce-terrapilot" in warnings[0] and "egress-test" in warnings[0]
    assert len(infos) == 1, f"应仅 1 条 INFO，实际 {len(infos)}"
    assert f"/{len(REGISTRY_OFFICIAL_SKILLS)}" in infos[0]

    unmapped = conn.execute(
        "SELECT COUNT(*) FROM skill WHERE scope='official' AND cat_l1_id=0"
    ).fetchone()[0]
    assert unmapped == 0, f"仍有 {unmapped} 条 official 未挂靠"


def test_fn_idempotent_second_run(monkeypatch):
    import src.domains.runtime.migrations.skill_category_cutover as mod
    import src.kernel.config as config_mod

    fake_log = type("_L", (), {
        "warning": staticmethod(lambda msg: None),
        "info": staticmethod(lambda msg: None),
    })
    monkeypatch.setattr(config_mod, "log", fake_log)

    conn = _make_conn()
    for name in sorted(REGISTRY_OFFICIAL_SKILLS):
        conn.execute(
            "INSERT INTO skill (skill_name, scope) VALUES (?, 'official')", (name,))
    conn.commit()

    mod.cutover_official_skills(conn=conn)
    mod.cutover_official_skills(conn=conn)

    stale = conn.execute(
        "SELECT COUNT(*) FROM skill WHERE category_id<>0").fetchone()[0]
    assert stale == 0
