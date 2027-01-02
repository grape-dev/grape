"""棘轮：迁移面上「丢数据的 SQL」必须走 `_destructive_ddl`，不能再新增旁路。

背景见 #171 / #8842：`_destructive_ddl` 是 cleanup gate（`meta.min_code_version`）
唯一的拦截面，全仓 51 处调用都受它保护。但迁移面（`src/api/db_setup.py` 的
legacy bootstrap + `src/domains/*/migrations/` 的注册迁移）里还有一批直接
`cursor.execute("DROP TABLE ...")` / `DELETE FROM ...`，它们完全绕过 gate：

- gate 拦不拦都照跑
- `_LEGACY_BLOCKED_DDL` 里不会留痕，于是 legacy 章照盖、下次启动不重试
- 出问题只有一句 `log.warning` / 干脆没有日志

本用例把现状钉住：数量只许降不许升，新增必须先登记理由。

口径（只在这个范围里算，不含运行时业务代码里合法的 DELETE）：
- 文件：`src/api/db_setup.py` + `src/domains/*/migrations/*.py`
- 语句：源文本里出现 `DROP TABLE` / `TRUNCATE` / `DELETE FROM`
- 排除：`_destructive_ddl` 函数体自身的 `execute`（那是受控执行）
- 不含 `DROP INDEX`：只动 schema 不动数据，风险等级不同
"""
import ast
import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[2]
DB_SETUP = REPO / "src" / "api" / "db_setup.py"
MIGRATION_DIRS = REPO / "src" / "domains"

# 现状（upstream/main @ 1ad794acb 实测）：21 条语句、20 条唯一（`_migrate_tables`
# 里两句 f"DROP TABLE IF EXISTS {tbl}" 文本相同）。只许降不许升。
BASELINE_UNGATED = 20

FROZEN_UNGATED = frozenset({
    # ---- db_setup.py：legacy bootstrap ----
    ("src/api/db_setup.py", "_fn_rebuild_grape_t_patrol_findings_unique",
     '"DROP TABLE grape_t_patrol_findings_old"'),
    ("src/api/db_setup.py", "_mig_issue627_drop_legacy_production_release",
     '"DROP TABLE IF EXISTS production_release"'),
    ("src/api/db_setup.py", "_migrate_knowledge_dedup_and_ref",
     '"DROP TABLE IF EXISTS scene_knowledge_ref"'),
    ("src/api/db_setup.py", "_migrate_tables", '"DROP TABLE backend_agents_old"'),
    ("src/api/db_setup.py", "_migrate_tables", '"DELETE FROM backend_agents WHERE id=?"'),
    ("src/api/db_setup.py", "_migrate_tables", 'f"DROP TABLE IF EXISTS {tbl}"'),
    ("src/api/db_setup.py", "_migrate_tables", '"DROP TABLE agent_sessions"'),
    ("src/api/db_setup.py", "_migrate_tables", '"DROP TABLE backend_agents"'),
    ("src/api/db_setup.py", "_rebuild_scene_market_unique", '"DROP TABLE scene_market_old"'),
    ("src/api/db_setup.py", "_rebuild_scene_market_unique",
     '"DROP TABLE IF EXISTS scene_market"'),
    ("src/api/db_setup.py", "_migrate_scene_table_to_repo_model",
     '"DROP TABLE IF EXISTS devops_pipeline_scene_new"'),
    ("src/api/db_setup.py", "_fn_retire_vcs_platforms_hidden",
     '"DELETE FROM meta WHERE key=\'vcs_platforms_hidden\'"'),
    ("src/api/db_setup.py", "_fn_category_dict_prefix_and_explicit_ids",
     '"DROP TABLE IF EXISTS category_dict"'),
    # ---- 注册迁移 ----
    ("src/domains/mgmt/migrations/drop_same_domain_links.py", "drop_same_domain_links",
     '"DELETE FROM grape_t_channel_repo_link WHERE oauth_provider = repo_provider"'),
    ("src/domains/runtime/migrations/ensure_pr_review_dedupe_keys_table.py",
     "_ensure_pr_review_dedupe_keys_table", 'f"DROP TABLE {_TABLE}"'),
    ("src/domains/runtime/migrations/event_agent_logs.py", "_trim_window",
     'f"DELETE FROM {TABLE} WHERE event_seq=? AND idx <= ?"'),
    ("src/domains/runtime/migrations/event_agent_logs.py", "_trim_window",
     'f"DELETE FROM {TABLE} WHERE event_seq=? AND idx=?"'),
    ("src/domains/runtime/migrations/event_agent_logs.py", "_trim_backup",
     'f"DELETE FROM {BACKUP_TABLE} WHERE event_seq <= ?"'),
    ("src/domains/runtime/migrations/event_agent_logs.py", "rollback_cleanup",
     'f"DELETE FROM {TABLE} WHERE event_seq=?"'),
    ("src/domains/runtime/migrations/sandbox_lifecycle_events_table.py",
     "_drop_duplicate_events",
     '"DELETE FROM grape_t_sandbox_lifecycle_events " "WHERE sandbox_id=? AND event_type=? AND id<>?"'),
})

# 每条冻结项都要有理由 —— 新增等价于「我要在 gate 之外丢数据」，请写清楚为什么。
ALLOWED_REASONS: dict[tuple[str, str], str] = {
    ("src/api/db_setup.py", "_fn_rebuild_grape_t_patrol_findings_unique"):
        "重建唯一索引时清 _old 临时表，数据已在同函数内 SELECT 迁走",
    ("src/api/db_setup.py", "_mig_issue627_drop_legacy_production_release"):
        "退役表整表丢弃，属既定意图（函数名就是 drop）",
    ("src/api/db_setup.py", "_migrate_knowledge_dedup_and_ref"):
        "已知缺陷：#171 已指出它把回填结果抹掉，PR #172 改成 ALTER",
    ("src/api/db_setup.py", "_migrate_tables"):
        "多张表的搬迁/去重混在一个巨型函数里，含 _old 临时表与两张真表的 DROP，"
        "拆分属重构范畴（同函数还有 4 条，见 FROZEN）",
    ("src/api/db_setup.py", "_rebuild_scene_market_unique"):
        "重建唯一键：先建 _old 备份表、再重建、再删备份，流程本身可接受",
    ("src/api/db_setup.py", "_migrate_scene_table_to_repo_model"):
        "重建中间表 _new 收尾清理",
    ("src/api/db_setup.py", "_fn_retire_vcs_platforms_hidden"):
        "只删 meta 里一个废弃开关，行级 DELETE，不碰业务表",
    ("src/api/db_setup.py", "_fn_category_dict_prefix_and_explicit_ids"):
        "旧字典表整体退役；风险是重跑时会再清一次，幂等但不可逆",
    ("src/domains/mgmt/migrations/drop_same_domain_links.py", "drop_same_domain_links"):
        "迁移语义就是按条件删链接，属正常数据迁移",
    ("src/domains/runtime/migrations/ensure_pr_review_dedupe_keys_table.py",
     "_ensure_pr_review_dedupe_keys_table"):
        "同类反模式：为加 dedupe_hash 列 DROP 整表，会丢历史去重键（待单独修）",
    ("src/domains/runtime/migrations/event_agent_logs.py", "_trim_window"):
        "按窗口裁剪日志行，属保留策略",
    ("src/domains/runtime/migrations/event_agent_logs.py", "_trim_backup"):
        "备份表裁剪，属保留策略",
    ("src/domains/runtime/migrations/event_agent_logs.py", "rollback_cleanup"):
        "回滚时删本次写入的行，属补偿动作",
    ("src/domains/runtime/migrations/sandbox_lifecycle_events_table.py",
     "_drop_duplicate_events"):
        "去重历史事件，幂等",
}

_DESTRUCTIVE = re.compile(r"\b(DROP\s+TABLE|TRUNCATE|DELETE\s+FROM)\b", re.I)


def _call_name(fn) -> str:
    return getattr(fn, "id", None) or getattr(fn, "attr", None) or ""


def _scan_file(path: pathlib.Path) -> set:
    src = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return set()

    funcs = []

    def walk(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs.append((child.name, child.lineno, child.end_lineno))
                walk(child)
            elif isinstance(child, ast.ClassDef):
                walk(child)

    walk(tree)

    gated = [(n.lineno, n.end_lineno) for n in ast.walk(tree)
             if isinstance(n, ast.FunctionDef) and n.name == "_destructive_ddl"]

    def owner(lineno):
        best = None
        for name, start, end in funcs:
            if start <= lineno <= end and (best is None or start > best[1]):
                best = (name, start, end)
        return best[0] if best else "<module>"

    rel = str(path.relative_to(REPO))
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _call_name(node.func) not in ("execute", "executemany"):
            continue
        if not node.args:
            continue
        seg = ast.get_source_segment(src, node.args[0]) or ""
        if not _DESTRUCTIVE.search(seg):
            continue
        if any(start <= node.lineno <= end for start, end in gated):
            continue
        found.add((rel, owner(node.lineno), " ".join(seg.split())))
    return found


def _scan() -> set:
    targets = [DB_SETUP] + sorted(MIGRATION_DIRS.rglob("migrations/*.py"))
    found = set()
    for path in targets:
        if path.is_file():
            found |= _scan_file(path)
    return found


def _fmt(entry) -> str:
    rel, fn, sql = entry
    return f"{rel}::{fn}  {sql[:80]}"


def test_no_new_ungated_destructive_sql():
    new = sorted(_scan() - FROZEN_UNGATED)
    if not new:
        return
    head = (
        f"迁移面上新增了 {len(new)} 处「绕过 _destructive_ddl 直接丢数据」的语句：\n"
    )
    body = "\n".join("  + " + _fmt(e) for e in new)
    raise AssertionError(head + body + (
        "\n\n这类语句不受 cleanup gate 保护、不写 _LEGACY_BLOCKED_DDL、失败也不阻止"
        "legacy 章，出问题只能靠翻日志。\n"
        "改法：把 DDL 交给 `_destructive_ddl(c, sql, kind_hint='cleanup', version=...)`。\n"
        "确实不能走 gate 的（例如纯临时表收尾），把它加进 FROZEN_UNGATED 并在 "
        "ALLOWED_REASONS 里写清理由。"
    ))


def test_every_frozen_entry_declares_a_reason():
    missing = sorted({(rel, fn) for rel, fn, _ in FROZEN_UNGATED} - set(ALLOWED_REASONS))
    assert not missing, (
        "以下冻结项没有登记理由：" + ", ".join(f"{r}::{f}" for r, f in missing))


def test_baseline_tracks_the_frozen_list():
    assert len(FROZEN_UNGATED) == BASELINE_UNGATED, (
        f"BASELINE_UNGATED={BASELINE_UNGATED} 与冻结清单 {len(FROZEN_UNGATED)} 条不一致；"
        f"改清单时同步改数字（只许往下调）")


def test_scanner_is_not_vacuous():
    """扫描器自身要有效：什么都不扫到的话这道门禁等于摆设。"""
    found = _scan()
    assert found, "迁移面上一条都没扫到，说明扫描口径失效（AST 结构变了？）"
    assert len(found) <= BASELINE_UNGATED, (
        f"扫到 {len(found)} 条，多于基线 {BASELINE_UNGATED}；"
        f"请确认扫描口径没放宽")


def test_gated_calls_are_not_counted():
    """走 `_destructive_ddl` 的语句不能被算成旁路，否则门禁会被噪音淹没。"""
    found = _scan()
    bare = [e for e in found if "_destructive_ddl" in e[2]]
    assert not bare, f"扫描把受控调用也算进来了：{bare[:3]}"

    # 走廊用例：受控调用确实存在，否则「扫不到」和「全走 gate」分不清
    gated = DB_SETUP.read_text(encoding="utf-8").count("_destructive_ddl(")
    assert gated > 30, f"db_setup 里 _destructive_ddl 调用只剩 {gated} 处，口径要重新核对"
