"""`_run_all_migrations()` 的步骤清单必须冻结。

它不是一条迁移通道，而是**只跑一次的 bootstrap**：`# 无台账 → 跑一遍 → 盖
`legacy-run-all-migrations` 章`。章一盖上，`applied` 非空，这个函数就再也不会
被调用（`db_setup.py` 里 `if not applied and allow_legacy:` 是唯一入口）。

所以往里加一步的后果和直觉相反：

    在一个已经盖过 legacy 章的环境里，新加的步骤**永远不会执行**。

对全部存量环境来说，`_run_all_migrations()` 里今天有的 28 个调用就是它永远的样子。
新步骤必须写成注册迁移（`register_migration(...)` + `post_check`），才能被
`pending = [m for m in registry if m.version not in applied]` 拣到。

本用例把清单钉住，就是为了在有人「顺手在这里加一行」时把上面这段话说出来。
它和 `tests/arch/test_silent_except_ratchet.py` 不重复：那个数的是 except 子句
条数，管不到「多了/少了一个步骤调用」。

判别口径：只数 `_run_all_migrations` 函数体里**直接调用**的顶层函数，以及被
`try` 包住时**第一层**的调用。深层调用（比如 `_create_tables()` 内部再调什么）
不算——那不是这个函数的编排职责。
"""
from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DB_SETUP = REPO / "src" / "api" / "db_setup.py"

# 2026-12 现状：28 个步骤，其中 6 个的失败被 try/except 吞成一行 warning。
LEGACY_STEPS = frozenset({
    "_tasks_to_issue_rename_pre_create",
    "_create_tables",
    "_seed_admin_accounts",
    "_migrate_tables",
    "_create_indexes",
    "_seed_from_json",
    "_seed_event_action_filter",
    "_align_agent_enable",
    "_cleanup_stale_meta",
    "_cleanup_chat_shared_worker_runtime",
    "_migrate_whitelist_from_file",
    "_ensure_platform_storage_columns",
    "_ensure_case_insensitive_indexes",
    "_migrate_allow_signup_default",
    "_cleanup_old_latency_logs",
    "_init_scene_category_data",
    "_init_scene_market_data",
    "_init_scene_skill_ref",
    "_init_skill_featured",
    "_init_skill_category_data",
    "_backfill_skill_category_id",
    "_backfill_scene_display_names",
    "_migrate_knowledge_dedup_and_ref",
    "_migrate_event_status_pending",
    "_cleanup_dup_chat_config_rows",
    "_migrate_a2a_idempotency_key",
    "_migrate_issue_created_by",
    "bump_schema_epoch",
    "_inv_schema",
})

# 被 try/except 吞掉失败、只留一行 warning 的步骤 → 为什么可以吞。
# 允许为空前提是「失败可重试」或「目标已由注册迁移覆盖」，否则会变成一次性数据修复
# 静默丢失。新增条目请写清理由并带上跟踪编号。
SWALLOWED_OK: dict[str, str] = {
    "_backfill_scene_display_names":
        "纯回填且幂等，下次 legacy 首跑会重做；但 legacy 只跑一次，#0000 见 issue",
    "_migrate_knowledge_dedup_and_ref":
        "内部另有 meta.migrate_knowledge_dedup 标记做二次幂等，失败后可用该标记清零重跑",
    "_migrate_event_status_pending":
        "按 status 值收敛，幂等；失败不回滚已改行，重跑安全",
    "_cleanup_dup_chat_config_rows":
        "DELETE 判重行，幂等；但删数据不可逆，失败后需要人工核对",
    "_migrate_a2a_idempotency_key":
        "_ensure_column + 唯一索引，幂等；索引建失败只影响去重强度，不阻塞启动",
    "_migrate_issue_created_by":
        "_ensure_column，幂等；缺列会让 issue 写入退化，属需要观测的项",
    "bump_schema_epoch":
        "只是 schema 版本号自增，失败最多让别的进程多读一次 information_schema",
    "_inv_schema":
        "只是本地进程内存缓存失效，本进程紧接着就会自己读 schema，影响面仅限同进程",
}

# 编排函数体里除迁移步骤外的两个 schema cache 调用，不是迁移语义。
_NOT_MIGRATIONS = {"bump_schema_epoch", "_inv_schema"}


def _legacy_body() -> ast.FunctionDef:
    tree = ast.parse(DB_SETUP.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_run_all_migrations":
            return node
    raise AssertionError("src/api/db_setup.py 里找不到 _run_all_migrations()")


def _scan() -> tuple[list[str], list[str]]:
    """返回 (全部步骤, 被 try/except 吞掉的步骤)。"""
    fn = _legacy_body()
    every: list[str] = []
    swallowed: list[str] = []
    for stmt in fn.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            name = getattr(stmt.value.func, "id", None)
            if name:
                every.append(name)
        elif isinstance(stmt, ast.Try):
            for inner in stmt.body:
                if isinstance(inner, ast.Expr) and isinstance(inner.value, ast.Call):
                    name = getattr(inner.value.func, "id", None)
                    if name:
                        every.append(name)
                        swallowed.append(name)
    return every, swallowed


def test_legacy_step_list_is_frozen():
    """往 bootstrap 里加步骤 = 对全部存量环境无效，必须走注册迁移。"""
    every, _ = _scan()
    actual = set(every)
    added = actual - LEGACY_STEPS
    removed = LEGACY_STEPS - actual
    assert not (added or removed), (
        "`_run_all_migrations()` 的步骤清单变了。\n"
        f"  新增: {sorted(added) or '无'}\n"
        f"  移除: {sorted(removed) or '无'}\n"
        "→ 这个函数是**只跑一次的 bootstrap**：它只在 `grape_t_schema_migrations`"
        " 为空时进入，跑完立刻盖 `legacy-run-all-migrations` 章。\n"
        "  章一盖上，`if not applied and allow_legacy:` 就永远不成立——\n"
        "  所以在这里新增的步骤，对**已经部署过的所有环境永远不会执行**。\n"
        "→ 要加新的 schema 变更，请写注册迁移：\n"
        "     register_migration(version=..., name=..., kind=..., domains=...,\n"
        "                        fn=..., post_check=...)\n"
        "  并用 `pending = [m for m in registry if m.version not in applied]` 拣到。\n"
        "→ 只有「从远古版本升级上来的库必须补一次」的历史包袱才留在这里；\n"
        "  确实要改这份清单，请同时更新本文件的 LEGACY_STEPS 并说明为什么不能写注册迁移。")


def test_swallowed_legacy_steps_are_declared():
    """被吞掉失败的步骤必须在 SWALLOWED_OK 里写明理由。"""
    _, swallowed = _scan()
    undeclared = sorted(set(swallowed) - set(SWALLOWED_OK))
    assert not undeclared, (
        "以下 bootstrap 步骤的失败被 try/except 吞成一行 warning，且没有登记理由：\n  "
        + "\n  ".join(undeclared)
        + "\n→ 它们的失败既不会重试（legacy 只跑一次），也不会进 _LEGACY_BLOCKED_DDL"
        "（那只由 _destructive_ddl 写入），\n"
        "  所以 legacy-stamp 照样会盖，这次修复就永久丢失了。\n"
        "→ 请在 SWALLOWED_OK 里写清「为什么失败可以接受、怎么重跑」，或改成让失败冒泡。")


def test_no_stale_swallowed_entries():
    """反向体检：SWALLOWED_OK 里不能有已经不再被吞的条目。"""
    _, swallowed = _scan()
    stale = sorted(set(SWALLOWED_OK) - set(swallowed))
    assert not stale, (
        "SWALLOWED_OK 里有过期条目（这些步骤现在不再吞异常，或已不存在）：\n  "
        + "\n  ".join(stale)
        + "\n→ 请删掉，否则这张表会逐渐变成「看着有登记、其实什么都拦不住」。")


def test_registry_owns_every_new_schema_change():
    """bootstrap 步骤里凡是纯 DDL 的，注册表里必须也有对应迁移。

    这条不是要求「现在立刻补齐」，而是把缺口列出来：只要数量不涨就算通过。
    基线 = 当前缺口数，只许降不许升。
    """
    from src.api import db_setup

    registered_fns = set()
    for m in db_setup._MIGRATIONS:
        fn = getattr(m, "fn", None)
        if fn is not None:
            registered_fns.add(getattr(fn, "__name__", ""))

    every, _ = _scan()
    ddl_like = [n for n in every
                if n.startswith(("_ensure_", "_migrate_", "_create_"))
                and n not in _NOT_MIGRATIONS]
    missing = [n for n in ddl_like if n not in registered_fns]

    BASELINE = 11   # 2026-12 实测：这些 bootstrap DDL 步骤没有对应的注册迁移
    assert len(missing) <= BASELINE, (
        f"没有对应注册迁移的 bootstrap DDL 步骤从 {BASELINE} 涨到 {len(missing)} 条。\n"
        "→ 在 `_run_all_migrations()` 里加 DDL 等于「只对新装环境生效」。\n"
        "→ 请改成注册迁移。当前缺口：\n  "
        + "\n  ".join(sorted(missing)))
