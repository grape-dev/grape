from __future__ import annotations

import importlib.util
import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
MANIFEST = ROOT / "configs" / "table_ownership.json"

LEGACY_TABLES = (
    "grape_t_sandbox_probe_jobs",
    "grape_t_sandbox_scan_jobs",
    "grape_t_sandbox_probe_job_events",
    "grape_t_sandbox_probe_claim_rate",
)
CONVERGENCE_MODULES = (
    "src/domains/mgmt/migrations/worker_core.py",
    "src/domains/mgmt/migrations/legacy_job_retirement.py",
)
LEGACY_RE = re.compile("|".join(re.escape(name) for name in LEGACY_TABLES))

OLD_MIGRATION_MODULES = (
    "admin_global_worker", "admin_job_reliability", "admin_probe_claim_credential",
    "admin_probe_columns", "admin_probe_jobs", "admin_provider_name",
    "admin_provider_validation", "admin_scan_jobs", "admin_template_source",
    "admin_template_uid", "admin_worker_binding_status", "admin_worker_integrity",
    "admin_worker_job_perf_indexes", "probe_claim_legacy",
    "admin_worker_job_convergence",
)
# 允许"已知撞号"继续存在的白名单：{版本号: (上限, 理由)}。
#
# 加一条就等于同意这个号继续撞下去，所以每条都必须带理由，理由里还要有跟踪用的
# issue 号（如 "#8814"）——否则这个字典会变成撞号的垃圾桶：想变绿就往里加一条，
# 而撞号真正造成的问题（后注册的那条被版本表判成「已执行」、DDL 永远不执行）一条
# 都没解决。
#
# 注意 tests/mgmt/test_worker_job_convergence.py 里有个**同名**常量，那边是
# {版本号: 理由} 且上限写死 2。两处不得互相拷条目：这里的值必须是二元组。
KNOWN_BASELINE_COLLISIONS: dict[str, tuple[int, str]] = {}

# 理由里必须出现的跟踪号，例如 "#8814"。
_TRACKING_REF_RE = re.compile(r"#\d{2,}")

NEW_MIGRATIONS = {
    "202612230004": "worker-core-unified-queue",
    "202612230005": "template-governance-columns-and-uid",
    "202612230006": "provider-config-name-and-validation",
    "202612230007": "binding-repair-status-unique-lease",
    "202612230008": "legacy-job-tables-retirement",
}


def _python_files():
    return [p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts]


def _rel(path: pathlib.Path) -> str:
    return path.relative_to(ROOT).as_posix()


def test_no_runtime_code_references_legacy_job_tables():
    offenders = []
    for path in _python_files():
        rel = _rel(path)
        if rel in CONVERGENCE_MODULES:
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if LEGACY_RE.search(line):
                offenders.append(f"{rel}:{lineno}: {line.strip()[:160]}")
    assert not offenders, (
        "运行代码仍在引用已收敛的旧 job 表（只允许收敛迁移读旧表做 backfill/备份 DROP）：\n"
        + "\n".join(offenders[:30]))


def test_single_queue_and_event_table_are_provisioned():
    from src.domains.mgmt.migrations import worker_core as core

    assert core.WORKER_JOBS == "grape_t_sandbox_worker_jobs"
    assert core.WORKER_EVENTS == "grape_t_sandbox_worker_job_events"
    assert core.PROVIDER_WORKERS == "grape_t_sandbox_provider_workers"
    assert core.WORKER_JOBS in core._WORKER_JOBS_DDL
    assert core.WORKER_EVENTS in core._WORKER_EVENTS_DDL
    assert {"scan_total", "scan_done", "scan_failed", "scan_added",
            "scan_disabled", "scan_updated", "locked_until",
            "source_table", "legacy_id", "claim_credential_id", "claim_legacy",
            "next_attempt_at", "dead_letter_at", "max_attempts"}.issubset(
        {name for name, _ddl in core.WORKER_JOB_COLUMNS})
    assert {"worker_version", "supported_job_types",
            "capabilities_updated_at"}.issubset(
        {name for name, _ddl in core.PROVIDER_WORKER_CAPABILITY_COLUMNS})
    names = {name for name, _table, _ddl in core.INDEXES}
    assert {"uq_worker_jobs_legacy", "idx_worker_jobs_claimed_at",
            "idx_worker_jobs_claim_cred", "idx_worker_job_events_created"}.issubset(names)


def test_old_migration_modules_are_gone_and_five_new_are_registered():
    from src.api import db_setup

    for name in OLD_MIGRATION_MODULES:
        spec = importlib.util.find_spec(f"src.domains.mgmt.migrations.{name}")
        assert spec is None, f"旧迁移模块仍存在：{name}"
    versions = {m.version: m.name for m in db_setup._MIGRATIONS}
    for version, name in NEW_MIGRATIONS.items():
        assert versions.get(version) == name, (version, versions.get(version))
    by_version: dict[str, list[str]] = {}
    for m in db_setup._MIGRATIONS:
        by_version.setdefault(m.version, []).append(m.name)

    # 白名单也要反向体检：条目对应的号必须真的还在撞（至少两条）。
    # 否则就是「过期豁免」——豁免理由是照着已经不存在的情况写的，留着只会
    # 在下次真撞号时把它默默吃掉（与静默 except 的过期配额同源，见 #140）。
    stale_waivers = sorted(v for v in KNOWN_BASELINE_COLLISIONS
                           if len(by_version.get(v, ())) < 2)
    assert not stale_waivers, (
        "撞号白名单里有过期条目：%s\n"
        "→ 这些版本号在注册表里已不再撞号（迁移被删或已改号），豁免应当一起删掉。"
        % stale_waivers)

    for version, names in sorted(by_version.items()):
        cap, _reason = KNOWN_BASELINE_COLLISIONS.get(version, (1, ""))
        assert len(names) <= cap, (
            "迁移版本号撞号：%s 被 %d 条迁移占用（允许 %d）——\n  %s\n"
            "→ 台账按版本号盖章，先跑的那条盖完章，另一条在任何环境都会被判"
            "「已执行」而永久跳过，它建的表/补的列永远不会出现。\n"
            "→ 请把**尚未发布**的那条改成未占用号（日期+序号顺延，先对 weekly-10 "
            "注册表核号）；不要往 KNOWN_BASELINE_COLLISIONS 加一条来变绿。"
            % (version, len(names), cap, "\n  ".join(names)))
    for version in NEW_MIGRATIONS:
        assert len(by_version.get(version, ())) == 1, (
            "本次收敛迁移版本号必须唯一：%s x%d"
            % (version, len(by_version.get(version, ()))))


def test_collision_waivers_carry_a_tracked_reason():
    """撞号白名单的每条豁免都必须写明理由并带上跟踪 issue 号。

    这个用例本身不改任何行为，它保证的是「加一条豁免不是零成本的」：没有它的
    时候，`KNOWN_BASELINE_COLLISIONS["202612170003"] = 2` 一行就能让撞号门禁
    转绿，而撞号导致的那条迁移被永久跳过这件事一点没变。
    """
    for version, value in KNOWN_BASELINE_COLLISIONS.items():
        assert isinstance(value, tuple) and len(value) == 2, (
            "撞号豁免的值必须是 (上限, 理由) 二元组，当前 %s = %r。\n"
            "→ tests/mgmt/test_worker_job_convergence.py 里同名常量是 "
            "{版本号: 理由}，两处格式不同，条目不要互相拷。" % (version, value))
        cap, reason = value
        assert isinstance(cap, int) and not isinstance(cap, bool) and cap >= 2, (
            "撞号豁免 %s 的上限必须是 >= 2 的整数（上限 1 等于没有豁免）。" % version)
        assert len(reason.strip()) >= 12, (
            "撞号豁免 %s 的理由太短，写清为什么必须撞、影响哪条迁移。" % version)
        assert _TRACKING_REF_RE.search(reason), (
            "撞号豁免 %s 的理由缺少跟踪号（形如 \"#8814\"），没有对应 issue/PR 的"
            "豁免无法评审也无法过期清理。" % version)


def test_legacy_tables_are_not_created_anywhere():
    from src.api import db_setup

    declared = {name for name, _ddl in db_setup._SANDBOX_CONTROL_TABLES}
    assert not (declared & set(LEGACY_TABLES)), (
        f"新库建表仍包含旧 job 表：{sorted(declared & set(LEGACY_TABLES))}")


def test_ownership_manifest_lists_only_converged_tables():
    tables = json.loads(MANIFEST.read_text(encoding="utf-8"))["tables"]
    assert tables.get("grape_t_sandbox_worker_jobs") == "mgmt"
    assert tables.get("grape_t_sandbox_worker_job_events") == "mgmt"
    assert tables.get("grape_t_sandbox_provider_workers") == "mgmt"
    assert tables.get("grape_t_system_llm_credentials") == "mgmt"
    remaining = sorted(set(LEGACY_TABLES) & set(tables))
    assert not remaining, f"归属清单仍登记已 DROP 的旧表：{remaining}"