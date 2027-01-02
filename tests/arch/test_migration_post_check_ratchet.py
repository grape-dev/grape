"""迁移 post_check 覆盖率的棘轮。

撞号（同一个版本号被两条迁移占用）**不一定**致命，取决于迁移有没有 `post_check`。
`src/api/db_setup.py` 里有两条完全不同的路径：

    if getattr(m, "post_check", None) is None:
        log.error("迁移版本号撞号（同号不同名，非普通 checksum 漂移）… 会被判「已执行」
                  而永久跳过、其 DDL 不会执行。")
        continue                                   # ← 真·静默跳过，没人兜底

    try:
        m.post_check()                             # ← 有后置校验时
    except Exception:
        _reconcile.append(m)                       # ← 目标未到位 → 重跑幂等迁移并重新盖章
    else:
        log.warning("…目标已到位，按已执行处理")

所以「撞号会不会丢 DDL」的真正判据是 `post_check` 有没有写，不是版本号本身。
现有 4 条撞号迁移（202612170003 ×2、202612180001 ×2）都带 post_check，因此落到
reconcile 分支；线上库 `grape_t_pr_review_dedupe_keys` 与
`grape_t_obs_runtime_credential_tombstones` 两张表都在位，可以佐证。

但 329 条迁移里有 149 条没有 post_check（45%），这批一旦撞号就是真静默。这个用例
把 149 当上限：新增迁移应当自带 post_check，数量上涨即红。
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

# 2026-12 现状。清理（给老迁移补 post_check）时可以调低，但不得调高：
# 每调高一次，就等于又允许一条迁移在撞号时静默丢弃自己的 DDL。
BASELINE = 149


def _registry():
    import src.api.db_setup as db_setup

    return list(db_setup._MIGRATIONS)


def test_no_new_migration_without_post_check():
    registry = _registry()
    assert registry, "迁移注册表为空，检查 src/api/db_setup.py 的 _MIGRATIONS"

    missing = [m for m in registry if getattr(m, "post_check", None) is None]
    if len(missing) <= BASELINE:
        return

    newest = sorted(missing, key=lambda m: m.version, reverse=True)[:8]
    head = ("无 post_check 的迁移从 %d 涨到 %d 条（+%d）。\n"
            % (BASELINE, len(missing), len(missing) - BASELINE))
    raise AssertionError(
        head
        + "→ post_check 是撞号时唯一的兜底：db_setup 在「库内盖章名 ≠ 本次注册名」时会调它，"
        "失败就把该迁移纳入 _reconcile 重跑；没有 post_check 的迁移在那条路径上只会\n"
        "  log.error(...) 然后 continue —— 版本表认为它「已执行」，它的 DDL 永远不跑。\n"
        "→ 新增迁移请提供 post_check（校验目标表/列/索引是否真的到位，缺了就 raise）。\n"
        "最近几个没有 post_check 的迁移：\n  "
        + "\n  ".join(f"{m.version} {m.name}" for m in newest))


def test_ratchet_baseline_covers_a_meaningful_share():
    """基线不能因为「注册表缩小」而虚高成摆设。

    如果哪天注册表只剩几条迁移，149 这个上限就永远绿、等于没有门禁。
    """
    registry = _registry()
    missing = [m for m in registry if getattr(m, "post_check", None) is None]
    assert len(missing) <= BASELINE, "由上一个用例负责报错，这里只防基线失去意义"
    assert BASELINE <= len(registry), (
        f"基线 {BASELINE} 大于注册表条数 {len(registry)}：这个上限已经永远满足，"
        "等于没有门禁，请按实际缺口调低")
