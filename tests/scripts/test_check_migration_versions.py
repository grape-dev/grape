from __future__ import annotations

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check_migration_versions.py"


def _load(monkeypatch, baseline=frozenset()):
    spec = importlib.util.spec_from_file_location("check_migration_versions", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "KNOWN_COLLISION_VERSIONS", frozenset(baseline))
    monkeypatch.setattr(mod, "ROOT", REPO)
    return mod


def _write(root, name, text):
    p = root / name
    p.write_text(text, encoding="utf-8")
    return p


def _run(mod, monkeypatch, target):
    monkeypatch.setattr("sys.argv", ["check_migration_versions.py", str(target)])
    return mod.main()


def test_unique_versions_pass(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write(src, "a.py", 'register_migration(version="209901010001", name="a", kind="safe")\n')
    _write(src, "b.py", 'M = {"version": "209901010002", "name": "b"}\n')
    mod = _load(monkeypatch)
    assert _run(mod, monkeypatch, src) == 0


def test_new_collision_fails(tmp_path, monkeypatch, capsys):
    """同一版本号两条迁移必须失败 —— 后注册的那条会被版本表判「已执行」而永久跳过。"""
    src = tmp_path / "src"
    src.mkdir()
    _write(src, "a.py", 'register_migration(version="209901010003", name="first", kind="safe")\n')
    # 迁移字典写法（register_migration(**M)）也要被扫到，否则各域 migrations/*.py 会漏网。
    _write(src, "b.py", 'M = {"version": "209901010003", "name": "second"}\n')
    mod = _load(monkeypatch)
    assert _run(mod, monkeypatch, src) == 1
    out = capsys.readouterr().out
    assert "209901010003" in out
    assert "first" in out and "second" in out, f"撞号报告必须点名双方：{out}"


def test_same_name_registered_twice_is_not_a_collision(tmp_path, monkeypatch):
    """同一个迁移在多处注册（同版本同 name）不算撞号，否则会给重构制造假红。"""
    src = tmp_path / "src"
    src.mkdir()
    _write(src, "a.py",
           'register_migration(version="209901010004", name="dup", kind="safe")\n'
           'M = {"version": "209901010004", "name": "dup"}\n')
    mod = _load(monkeypatch)
    assert _run(mod, monkeypatch, src) == 0


def test_baseline_exempts_known_collision(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write(src, "a.py", 'register_migration(version="209901010005", name="x", kind="safe")\n')
    _write(src, "b.py", 'M = {"version": "209901010005", "name": "y"}\n')
    mod = _load(monkeypatch, baseline={"209901010005"})
    # 基线只对仓库自身 src 生效；临时树一律视为无基线。
    assert _run(mod, monkeypatch, src) == 1


def test_stale_baseline_fails(tmp_path, monkeypatch, capsys):
    """撞号修好了却忘删基线 → 反向失败，避免基线变成长期免死金牌。"""
    src = tmp_path / "src"
    src.mkdir()
    _write(src, "a.py", 'register_migration(version="209901010006", name="only", kind="safe")\n')
    mod = _load(monkeypatch, baseline={"209901010007"})
    # 基线只在 target == "src" 时生效，所以把 ROOT 指到临时树再按默认 target 跑。
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["check_migration_versions.py"])
    assert mod.main() == 1
    out = capsys.readouterr().out
    assert "基线已过期" in out and "209901010007" in out, out


def test_baseline_only_applies_to_repo_src(tmp_path, monkeypatch):
    """临时树一律不套基线，否则任意临时目录都能借真实仓库的基线蒙混过关。"""
    src = tmp_path / "src"
    src.mkdir()
    _write(src, "a.py", 'register_migration(version="209901010008", name="x", kind="safe")\n')
    _write(src, "b.py", 'M = {"version": "209901010008", "name": "y"}\n')
    mod = _load(monkeypatch, baseline={"209901010008"})
    assert _run(mod, monkeypatch, src) == 1


def test_missing_root_fails(tmp_path, monkeypatch):
    mod = _load(monkeypatch)
    assert _run(mod, monkeypatch, tmp_path / "not-there") == 1
