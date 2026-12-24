"""Issue #6776：技能市场概览批量重新生成。

覆盖：
- 批量生成内核与详情页 ai-fill 同源（同一 SKILL.md 下提示词逐字一致、哈希一致）；
- 未变化技能不写库且 updated=0，重复 apply 幂等；
- 生成失败保留旧值、不写库；
- official scope 由维护态脚本直写并留审计（source=batch_regenerate）；
- 分类建议按分类树校验，非法值归 0；
- 空 SKILL.md 跳过、scope/only/limit 过滤、dry-run 只报告不落库。
"""
import asyncio
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import zipfile

import pytest

from src.domains.mgmt.routes import skills as skills_route
from scripts import regenerate_skill_overviews as regen

_SKILL_DDL = """
CREATE TABLE IF NOT EXISTS skill (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_name TEXT NOT NULL,
    display_name TEXT DEFAULT '',
    description TEXT DEFAULT '',
    agent_type TEXT DEFAULT '',
    skill_path TEXT DEFAULT '',
    file_path VARCHAR(512) DEFAULT '',
    scope TEXT DEFAULT 'official',
    owner_id TEXT DEFAULT '',
    created_by VARCHAR(64) DEFAULT '',
    updated_by VARCHAR(64) DEFAULT '',
    is_active INTEGER DEFAULT 1,
    is_featured INTEGER DEFAULT 0,
    like_count INTEGER DEFAULT 0,
    sub_scene TEXT DEFAULT '',
    category_id INTEGER DEFAULT 0,
    cat_l1_id INTEGER DEFAULT 0,
    cat_l2_id INTEGER DEFAULT 0,
    tags TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    intro_override TEXT DEFAULT '',
    custom_vars TEXT DEFAULT '',
    download_count INTEGER DEFAULT 0,
    content_hash VARCHAR(256) DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (skill_name, scope, owner_id)
)
"""

_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seq INTEGER NOT NULL UNIQUE,
    event_type VARCHAR(64) NOT NULL,
    user_id TEXT DEFAULT 0,
    operator_id TEXT DEFAULT '0',
    ip VARCHAR(64) DEFAULT '',
    detail TEXT DEFAULT '{}',
    prev_hash VARCHAR(64) DEFAULT '',
    curr_hash VARCHAR(64) DEFAULT '',
    created_at TEXT DEFAULT (datetime('now'))
)
"""


@pytest.fixture()
def sdb(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="issue6776-")
    conn = sqlite3.connect(os.path.join(tmp, "s.db"), check_same_thread=False)
    conn.execute(_SKILL_DDL)
    conn.commit()

    class _DB:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    db_obj = _DB()
    lock = threading.RLock()
    import src.domains.mgmt.user.db as user_db
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", db_obj)
    monkeypatch.setattr(sm, "db_lock", lock)
    monkeypatch.setattr(user_db, "db", db_obj)
    monkeypatch.setattr(user_db, "db_lock", lock)
    yield {"conn": conn, "tmp": tmp}
    conn.close()


class _MemStorage:
    def __init__(self):
        self.objects = {}

    def read_bytes(self, key):
        return self.objects.get(key)

    def save_bytes(self, key, data):
        self.objects[key] = data
        return key

    def backend_name(self):
        return "test"


def _make_zip(skill_name: str, body: str = "# v1") -> bytes:
    md = f"---\nname: {skill_name}\ndescription: desc\nversion: 1.0.0\n---\n\n{body}\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{skill_name}/SKILL.md", md)
    return buf.getvalue()


def _seed(sdb, name="overview-skill", scope="user", owner="7", file_path="obs/o.zip"):
    conn = sdb["conn"]
    cur = conn.execute(
        "INSERT INTO skill (skill_name, display_name, description, agent_type, skill_path, "
        "file_path, scope, owner_id, is_active, category_id, cat_l1_id, cat_l2_id, "
        "tags, summary, intro_override, custom_vars) "
        "VALUES (?,?,?,?,?,?,?,?,1,0,0,0,'','旧摘要','','')",
        (name, name, "旧描述", "coding", name, file_path, scope, owner))
    conn.commit()
    return cur.lastrowid


def _patch_storage(monkeypatch, storage, content):
    import src.domains.runtime.public as rt
    monkeypatch.setattr(rt, "get_skill_storage", lambda: storage)
    monkeypatch.setattr(rt, "skill_md_content", lambda key, name: content)
    return rt


def _candidate(**overrides):
    base = {
        "id": 1, "skill_name": "demo", "scope": "user", "owner_id": "7",
        "description": "旧描述", "summary": "旧摘要", "intro_override": "",
        "tags": "", "custom_vars": "", "cat_l1_id": 0, "cat_l2_id": 0,
        "agent_type": "coding", "skill_path": "demo",
    }
    base.update(overrides)
    return base


def _meta(**overrides):
    base = {
        "summary": "新摘要", "description": "新描述",
        "intro": {"scope": "适用范围"},
        "tags": [{"name": "AI", "source": "manual"}],
        "custom_vars": [], "cat_l1_id": 0, "cat_l2_id": 0,
    }
    base.update(overrides)
    return base


# ===== 同源：详情页 ai-fill 与批量脚本使用同一提示词 =====

def test_batch_and_detail_ai_fill_share_prompt_and_hash(sdb, monkeypatch):
    sid = _seed(sdb, name="same-source", file_path="obs/same.zip")
    storage = _MemStorage()
    storage.objects["obs/same.zip"] = _make_zip("same-source")
    _patch_storage(monkeypatch, storage, "# same source body")

    prompts = []

    def _fake_llm(prompt, max_tokens=1200):
        prompts.append(prompt)
        return json.dumps({
            "summary": "摘要", "description": "描述",
            "intro": {"scope": "范围"}, "tags": ["AI"],
            "custom_vars": [], "cat_l1_id": 0, "cat_l2_id": 0,
        }, ensure_ascii=False)

    monkeypatch.setattr(skills_route, "_platform_llm_chat", _fake_llm)

    detail_meta = asyncio.run(skills_route.ai_fill_skill_meta(sid, user={"id": "7"}))
    batch_meta = regen.generate_overview("# same source body", [], llm_chat=_fake_llm)

    assert len(prompts) == 2
    detail_prompt, batch_prompt = prompts
    assert hashlib.sha256(detail_prompt.encode()).hexdigest() == \
        hashlib.sha256(batch_prompt.encode()).hexdigest()
    assert detail_meta["summary"] == batch_meta["summary"]
    assert detail_meta["description"] == batch_meta["description"]
    assert detail_meta["intro"] == batch_meta["intro"]


# ===== 幂等 / 跳过未变化 =====

def test_unchanged_skill_is_not_written_and_apply_is_idempotent():
    candidate = _candidate(
        summary="新摘要", description="新描述",
        intro_override=json.dumps({"scope": "适用范围"}, ensure_ascii=False),
        tags=json.dumps([{"name": "AI", "source": "manual"}], ensure_ascii=False),
        custom_vars="[]")
    calls = []

    def _exec(values, sid):
        calls.append((values, sid))

    report = regen.run(
        apply=True, read_candidates=lambda: [candidate], load_content=lambda c: "# body",
        generate=lambda content, tree: _meta(), exec_update=_exec,
        audit=lambda c, changed: None, cat_tree=[])

    assert report["unchanged"] == 1
    assert report["updated"] == 0
    assert calls == []


def test_apply_writes_changed_fields_once_then_is_idempotent():
    candidate = _candidate()
    writes, audits = [], []

    def _exec(values, sid):
        writes.append((dict(values), sid))
        candidate.update({
            "description": values["description"], "summary": values["summary"],
            "cat_l1_id": values["cat_l1_id"], "cat_l2_id": values["cat_l2_id"],
            "tags": values["tags"], "intro_override": values["intro_override"],
            "custom_vars": values["custom_vars"],
        })

    first = regen.run(
        apply=True, read_candidates=lambda: [candidate], load_content=lambda c: "# body",
        generate=lambda content, tree: _meta(), exec_update=_exec,
        audit=lambda c, changed: audits.append((c["id"], sorted(changed))), cat_tree=[])
    assert first["updated"] == 1 and first["failed"] == 0
    assert first["changes"][0]["changed_fields"] == [
        "description", "intro_override", "summary", "tags"]
    assert len(writes) == 1
    values, sid = writes[0]
    assert sid == candidate["id"]
    assert values["summary"] == "新摘要"
    assert values["description"] == "新描述"
    assert json.loads(values["intro_override"]) == {"scope": "适用范围"}
    assert [t["name"] for t in json.loads(values["tags"])] == ["AI"]
    assert audits == [(candidate["id"], ["description", "intro_override",
                                         "summary", "tags"])]

    second = regen.run(
        apply=True, read_candidates=lambda: [candidate], load_content=lambda c: "# body",
        generate=lambda content, tree: _meta(), exec_update=_exec,
        audit=lambda c, changed: audits.append((c["id"], sorted(changed))), cat_tree=[])
    assert second["updated"] == 0 and second["unchanged"] == 1
    assert len(writes) == 1


def test_dry_run_reports_changes_without_writing():
    candidate = _candidate()

    def _boom(*_a, **_k):
        raise AssertionError("dry-run 不得写库")

    report = regen.run(
        apply=False, read_candidates=lambda: [candidate], load_content=lambda c: "# body",
        generate=lambda content, tree: _meta(), exec_update=_boom,
        audit=_boom, cat_tree=[])
    assert report["mode"] == "dry-run"
    assert report["updated"] == 0
    assert len(report["changes"]) == 1
    assert report["changes"][0]["id"] == candidate["id"]


# ===== 失败保留旧值 / 空内容跳过 =====

def test_generation_failure_keeps_old_values():
    candidate = _candidate()
    writes = []

    def _boom_generate(content, tree):
        raise RuntimeError("llm down")

    report = regen.run(
        apply=True, read_candidates=lambda: [candidate], load_content=lambda c: "# body",
        generate=_boom_generate, exec_update=lambda v, s: writes.append((v, s)),
        audit=lambda c, changed: None, cat_tree=[])
    assert report["failed"] == 1 and report["updated"] == 0
    assert report["failures"][0]["reason"].startswith("generate_failed")
    assert writes == []
    assert candidate["summary"] == "旧摘要" and candidate["description"] == "旧描述"


def test_empty_skill_md_is_skipped_without_generating():
    candidate = _candidate()

    def _boom_generate(content, tree):
        raise AssertionError("空正文不应触发生成")

    report = regen.run(
        apply=True, read_candidates=lambda: [candidate], load_content=lambda c: "   ",
        generate=_boom_generate, exec_update=lambda v, s: None,
        audit=lambda c, changed: None, cat_tree=[])
    assert report["skipped_empty"] == 1
    assert report["failed"] == 0 and report["updated"] == 0


# ===== official 直写 + 审计来源 =====

def test_official_skill_is_written_and_audited_by_maintenance_script():
    candidate = _candidate(scope="official", owner_id="")
    writes, audits = [], []

    report = regen.run(
        apply=True, read_candidates=lambda: [candidate], load_content=lambda c: "# body",
        generate=lambda content, tree: _meta(),
        exec_update=lambda v, s: writes.append((dict(v), s)),
        audit=lambda c, changed: audits.append((c, sorted(changed))), cat_tree=[])
    assert report["updated"] == 1
    assert len(writes) == 1
    audited_candidate, fields = audits[0]
    assert audited_candidate["scope"] == "official"
    assert "summary" in fields


# ===== 分类校验（共享 generate_skill_meta 口径） =====

def test_category_suggestion_is_validated_against_tree():
    tree = [{"id": 5, "name": "领域", "children": [{"id": 9, "name": "子领域"}]}]

    def _llm(payload):
        return lambda prompt, max_tokens=1200: json.dumps(payload, ensure_ascii=False)

    # 合法子领域，父领域乱填 → 按子领域反查父领域
    meta, _ = skills_route.generate_skill_meta("# body", tree, llm_chat=_llm({
        "summary": "摘要", "description": "描述", "cat_l1_id": 999, "cat_l2_id": 9}))
    assert meta["cat_l1_id"] == 5 and meta["cat_l2_id"] == 9

    # 子领域不存在 → 归 0，父领域保留合法值
    meta2, _ = skills_route.generate_skill_meta("# body", tree, llm_chat=_llm({
        "summary": "摘要", "description": "描述", "cat_l1_id": 5, "cat_l2_id": 999}))
    assert meta2["cat_l1_id"] == 5 and meta2["cat_l2_id"] == 0

    # 父子都不存在 → 均归 0
    meta3, _ = skills_route.generate_skill_meta("# body", tree, llm_chat=_llm({
        "summary": "摘要", "description": "描述", "cat_l1_id": 999, "cat_l2_id": 999}))
    assert meta3["cat_l1_id"] == 0 and meta3["cat_l2_id"] == 0

    # 空分类树 → 归 0
    meta4, _ = skills_route.generate_skill_meta("# body", [], llm_chat=_llm({
        "summary": "摘要", "description": "描述", "cat_l1_id": 5, "cat_l2_id": 9}))
    assert meta4["cat_l1_id"] == 0 and meta4["cat_l2_id"] == 0


# ===== scope / only / limit =====

def test_scope_only_limit_filters_candidates():
    rows = [
        (1, "a", "official", "", "d", "s", "", "", "", 0, 0, "coding", "a"),
        (2, "b", "repo", "gitcode:o/r", "d", "s", "", "", "", 0, 0, "coding", "b"),
        (3, "c", "user", "7", "d", "s", "", "", "", 0, 0, "coding", "c"),
    ]
    assert [c["skill_name"] for c in regen.select_candidates(rows, scope="user")] == ["c"]
    assert [c["skill_name"] for c in regen.select_candidates(rows, only="1,c")] == ["a", "c"]
    assert [c["skill_name"] for c in regen.select_candidates(rows, limit=2)] == ["a", "b"]


def test_read_failure_does_not_abort_batch():
    good = _candidate(id=1, skill_name="good")
    bad = _candidate(id=2, skill_name="bad")
    writes = []

    def _load(candidate):
        if candidate["id"] == 2:
            raise RuntimeError("obs missing")
        return "# body"

    report = regen.run(
        apply=True, read_candidates=lambda: [good, bad], load_content=_load,
        generate=lambda content, tree: _meta(), exec_update=lambda v, s: writes.append(s),
        audit=lambda c, changed: None, cat_tree=[])
    assert report["failed"] == 1 and report["updated"] == 1
    assert report["failures"][0]["skill_name"] == "bad"
    assert writes == [1]


# ===== 真实写库 + 审计（仅桩 LLM/OBS，不桩 exec/audit/取数） =====

def _llm_json(monkeypatch, payload=None):
    body = payload or {
        "summary": "落库摘要", "description": "落库描述", "intro": {"scope": "范围"},
        "tags": ["AI"], "custom_vars": [], "cat_l1_id": 0, "cat_l2_id": 0,
    }
    monkeypatch.setattr(
        skills_route, "_platform_llm_chat",
        lambda prompt, max_tokens=1200: json.dumps(body, ensure_ascii=False))
    return body


def _install_audit_table(sdb):
    sdb["conn"].execute(_AUDIT_DDL)
    sdb["conn"].commit()


def test_apply_executes_real_write_and_audit(sdb, monkeypatch):
    sid = _seed(sdb, name="real-write", scope="user", owner="7", file_path="obs/rw.zip")
    storage = _MemStorage()
    storage.objects["obs/rw.zip"] = _make_zip("real-write")
    _patch_storage(monkeypatch, storage, "# real body")
    _llm_json(monkeypatch)
    _install_audit_table(sdb)

    report = regen.run(apply=True, scope="user", cat_tree=[])

    assert report["aborted"] == ""
    assert report["updated"] == 1 and report["failed"] == 0
    row = sdb["conn"].execute(
        "SELECT description, summary, intro_override, tags FROM skill WHERE id=?",
        (sid,)).fetchone()
    assert row[0] == "落库描述"
    assert row[1] == "落库摘要"
    assert json.loads(row[2]) == {"scope": "范围"}
    assert [t["name"] for t in json.loads(row[3])] == ["AI"]

    audit = sdb["conn"].execute(
        "SELECT event_type, operator_id, detail FROM audit_logs "
        "ORDER BY seq DESC LIMIT 1").fetchone()
    assert audit[0] == "skill_meta_patched"
    assert audit[1] == "batch_regenerate"
    detail = json.loads(audit[2])
    assert detail["source"] == "batch_regenerate"
    assert detail["skill_id"] == sid
    assert {"description", "summary"} <= set(detail["fields"])


# ===== OBS 对象缺失：记失败并继续；official 回退磁盘 =====

def test_obs_missing_non_official_raises(sdb, monkeypatch):
    sid = _seed(sdb, name="obs-missing", scope="user", owner="7",
                file_path="obs/miss.zip")
    import src.domains.runtime.public as rt
    monkeypatch.setattr(rt, "get_skill_storage", lambda: _MemStorage())
    monkeypatch.setattr(rt, "skill_md_content", lambda key, name: None)
    with pytest.raises(RuntimeError):
        regen.read_skill_content({"id": sid, "skill_name": "obs-missing",
                                  "scope": "user", "skill_path": "obs-missing"})


def test_obs_missing_is_failed_and_batch_continues(sdb, monkeypatch):
    good = _seed(sdb, name="good-obs", scope="user", owner="7", file_path="obs/good.zip")
    bad = _seed(sdb, name="bad-obs", scope="user", owner="7", file_path="obs/bad.zip")

    def _smc(key, name):
        return "# body" if key == "obs/good.zip" else None

    import src.domains.runtime.public as rt
    monkeypatch.setattr(rt, "get_skill_storage", lambda: _MemStorage())
    monkeypatch.setattr(rt, "skill_md_content", _smc)
    _llm_json(monkeypatch)
    _install_audit_table(sdb)

    report = regen.run(apply=True, scope="user", cat_tree=[])

    assert report["skipped_empty"] == 0
    assert report["failed"] == 1 and report["updated"] == 1
    assert report["failures"][0]["skill_name"] == "bad-obs"
    assert report["failures"][0]["reason"].startswith("read_failed")
    row = sdb["conn"].execute(
        "SELECT description FROM skill WHERE id=?", (bad,)).fetchone()
    assert row[0] == "旧描述"
    assert sdb["conn"].execute(
        "SELECT description FROM skill WHERE id=?", (good,)).fetchone()[0] == "落库描述"


def test_official_obs_missing_falls_back_to_disk(sdb, monkeypatch, tmp_path):
    sid = _seed(sdb, name="official-missing", scope="official", owner="",
                file_path="obs/o.zip")
    import src.domains.runtime.public as rt
    monkeypatch.setattr(rt, "get_skill_storage", lambda: _MemStorage())
    monkeypatch.setattr(rt, "skill_md_content", lambda key, name: None)
    md = tmp_path / "SKILL.md"
    md.write_text("# disk body", encoding="utf-8")
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: str(md))

    content = regen.read_skill_content({
        "id": sid, "skill_name": "official-missing", "scope": "official",
        "skill_path": "official-missing"})
    assert content == "# disk body"


# ===== 分类树不可判定时中止（不降级空树清零分类） =====

def _abort_runner(regen_module, monkeypatch, cat_tree):
    monkeypatch.setattr(regen_module, "load_category_tree", lambda: cat_tree)
    writes = []
    report = regen_module.run(
        apply=True, read_candidates=lambda: [_candidate()],
        load_content=lambda c: "# body", generate=lambda c, t: _meta(),
        exec_update=lambda v, s: writes.append(s), audit=lambda c, changed: None)
    return report, writes


def test_category_tree_load_failure_aborts_batch(monkeypatch):
    def _boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(regen, "load_category_tree", _boom)
    writes = []
    report = regen.run(
        apply=True, read_candidates=lambda: [_candidate()],
        load_content=lambda c: "# body", generate=lambda c, t: _meta(),
        exec_update=lambda v, s: writes.append(s), audit=lambda c, changed: None)
    assert report["aborted"].startswith("category_tree_unavailable")
    assert report["candidates"] == 0 and writes == []


def test_empty_category_tree_aborts_apply(monkeypatch):
    report, writes = _abort_runner(regen, monkeypatch, [])
    assert report["aborted"].startswith("category_tree_empty")
    assert report["candidates"] == 0 and writes == []


def test_empty_category_tree_allows_dry_run(monkeypatch):
    monkeypatch.setattr(regen, "load_category_tree", lambda: [])
    report = regen.run(
        apply=False, read_candidates=lambda: [_candidate()],
        load_content=lambda c: "# body", generate=lambda c, t: _meta(),
        exec_update=lambda v, s: None, audit=lambda c, changed: None)
    assert report["aborted"] == "" and report["candidates"] == 1


# ===== skill_sync 空值回填守卫（official description 不被周期同步回滚） =====

def test_official_sync_preserves_generated_description(sdb, monkeypatch):
    import threading
    import src.domains.mgmt.public as mgmt_public
    import src.kernel.owner_db as owner_db
    from src.domains.runtime.storage import skill_sync

    lock = threading.RLock()
    monkeypatch.setattr(owner_db, "db_pair", lambda domain: (sdb["conn"], lock))
    monkeypatch.setattr(skill_sync, "_resolve_skill_category", lambda info, dm: (0, 0))
    monkeypatch.setattr(mgmt_public, "skill_category_active_map", dict)
    monkeypatch.setattr(mgmt_public, "category_dict_active_map", lambda *a, **k: {})

    sid = _seed(sdb, name="official-desc", scope="official", owner="",
                file_path="obs/od.zip")
    sdb["conn"].execute(
        "UPDATE skill SET description=? WHERE id=?", ("批量生成概述", sid))
    sdb["conn"].commit()

    skill_sync._sync_skills_to_db({
        "official-desc": {"name": "official-desc", "description": "源概述",
                          "agent_type": "coding"}})

    row = sdb["conn"].execute(
        "SELECT description FROM skill WHERE id=?", (sid,)).fetchone()
    assert row[0] == "批量生成概述"