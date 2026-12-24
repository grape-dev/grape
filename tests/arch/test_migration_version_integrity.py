import json
import pathlib
import re
import sys
from collections import Counter

REPO = pathlib.Path(__file__).resolve().parents[2]
BASELINE = pathlib.Path(__file__).with_name("migration_versions_baseline.json")
VERSION_RE = re.compile(r"^\d{12}$")


def _registry() -> list[tuple[str, str]]:
    sys.path.insert(0, str(REPO))
    import src.api.db_setup as db_setup

    return [(m.version, m.name) for m in db_setup._MIGRATIONS]


def test_migration_versions_unique_and_well_formed():
    pairs = _registry()
    assert pairs, "迁移注册表为空，检查 db_setup._MIGRATIONS"

    bad_format = [v for v, _ in pairs if not VERSION_RE.match(v)]
    assert not bad_format, f"版本号格式必须为 12 位数字：{bad_format}"

    blank = [v for v, n in pairs if not (n or "").strip()]
    assert not blank, f"迁移名不得为空：{blank}"

    dups = {v: c for v, c in Counter(v for v, _ in pairs).items() if c > 1}
    assert not dups, (
        f"迁移版本号重复（同一版本号注册了多条迁移）：{dups}\n"
        "→ 两条并行线占用了同一段号。改号时只改**尚未发布**的那条，"
        "已发布的必须保持原号（否则各环境库里已盖章的行会把它判成已执行）。"
    )


def test_released_migration_versions_are_stable():
    pairs = _registry()
    current = {v: n for v, n in pairs}

    assert BASELINE.exists(), (
        f"缺少基线快照 {BASELINE}；首次引入请执行 "
        "`python3 scripts/gen-migration-baseline.py --write` 并提交"
    )
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    released = baseline.get("versions") or {}
    max_released = baseline.get("max_version") or max(released)

    renamed = {v: (released[v], current[v]) for v in released
               if v in current and current[v] != released[v]}
    assert not renamed, (
        "已发布迁移被改名/改号（跨线占号撞车的典型形态）：\n"
        + "\n".join(f"  {v}: 基线={old!r} 现在={new!r}" for v, (old, new) in renamed.items())
        + "\n→ 库里按版本号判'已执行'，改名后对应 DDL 永远不会再跑。"
        "新迁移请用更大的号（>= 20261115xxxx 之类的新段）。"
    )

    vanished = sorted(v for v in released if v not in current)
    assert not vanished, (
        f"已发布迁移从注册表消失（删迁移是不可逆的，各环境已盖章）：{vanished}"
    )

    too_old = sorted(v for v in current if v not in released and v <= max_released)
    assert not too_old, (
        f"新增迁移使用了不大于已发布最大号 {max_released} 的版本号：{too_old}\n"
        "→ 与历史区间重叠，后续合并极易撞号；请改用更大的新号段。"
    )
