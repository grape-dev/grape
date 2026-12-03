"""Issue #5370：codearts per-task 数据目录 TTL 回收（残留兜底）。

per-task 目录（/var/cache/codearts-tasks/<task>/cli-data）正常由任务 dispose 删除；
kill/重启/超时路径不触发 → 残留累积，per-task 真正生效后还会写 opencode.db/日志/
checkpoint。这里固定三条安全边界：

1. TTL（默认 3 天，SWEEPER_CODEARTS_TASKS_TTL_DAYS 可覆盖）内不删；
2. queued/dispatched/running 的任务目录（活跃任务）即使超 TTL 也不删；
3. 活跃任务探测真故障 → 本轮只统计不删除（fail-closed，宁漏删不误删）。

并固定残留指标快照（grape_codearts_tasks_residual_dirs / _bytes 的数据源）。
"""
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.domains.runtime.engine import cleanup


def _make_task_dir(base: Path, name: str, age_days: float = 0) -> Path:
    d = base / name / "cli-data" / "storage" / "permission"
    d.mkdir(parents=True, exist_ok=True)
    (d / "global.json").write_text("{}", encoding="utf-8")
    if age_days:
        ts = time.time() - age_days * 86400
        top = base / name
        for root, _dirs, files in os.walk(top):
            for f in files:
                os.utime(os.path.join(root, f), (ts, ts))
        os.utime(top, (ts, ts))
    return base / name


class TestTtlSweep:
    def test_expired_dir_removed_fresh_dir_kept(self, tmp_path):
        old = _make_task_dir(tmp_path, "t-old", age_days=4)
        fresh = _make_task_dir(tmp_path, "t-fresh", age_days=0.1)
        cleaned = cleanup._sweep_codearts_task_dirs(roots=[tmp_path], probe=(True, set()))
        assert cleaned == 1
        assert not old.exists(), "超过 TTL（默认 3 天）的残留目录必须回收"
        assert fresh.exists(), "TTL 内的目录不得删除"

    def test_ttl_env_override(self, tmp_path, monkeypatch):
        d = _make_task_dir(tmp_path, "t-2d", age_days=2)
        monkeypatch.setenv("SWEEPER_CODEARTS_TASKS_TTL_DAYS", "1")
        assert cleanup._sweep_codearts_task_dirs(roots=[tmp_path], probe=(True, set())) == 1
        assert not d.exists()

    def test_default_ttl_is_three_days(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SWEEPER_CODEARTS_TASKS_TTL_DAYS", raising=False)
        d = _make_task_dir(tmp_path, "t-2d", age_days=2)
        assert cleanup._sweep_codearts_task_dirs(roots=[tmp_path], probe=(True, set())) == 0
        assert d.exists(), "默认 TTL 3 天：2 天前的目录应保留"

    def test_missing_base_dir_is_noop(self, tmp_path):
        assert cleanup._sweep_codearts_task_dirs(roots=[tmp_path / "absent"],
                                                 probe=(True, set())) == 0


class TestActiveTaskExemption:
    def test_active_task_dir_survives_ttl(self, tmp_path):
        active = _make_task_dir(tmp_path, "t-running", age_days=10)
        cleaned = cleanup._sweep_codearts_task_dirs(
            roots=[tmp_path], probe=(True, {"t-running"}))
        assert cleaned == 0
        assert active.exists(), "queued/running 任务目录即使超 TTL 也不得回收"

    def test_probe_failure_is_fail_closed(self, tmp_path):
        old = _make_task_dir(tmp_path, "t-old", age_days=10)
        cleaned = cleanup._sweep_codearts_task_dirs(roots=[tmp_path], probe=(False, set()))
        assert cleaned == 0, "活跃任务探测真故障时不得删除（查不到 ≠ 没有活跃任务）"
        assert old.exists()


class TestSafetyBoundaries:
    def test_symlink_not_followed_nor_removed(self, tmp_path):
        target = _make_task_dir(tmp_path / "outside", "t-target", age_days=10)
        base = tmp_path / "base"
        base.mkdir()
        link = base / "t-link"
        link.symlink_to(target, target_is_directory=True)
        os.utime(link, (time.time() - 10 * 86400, time.time() - 10 * 86400))
        assert cleanup._sweep_codearts_task_dirs(roots=[base], probe=(True, set())) == 0
        assert link.is_symlink(), "符号链接不删除"
        assert target.exists(), "符号链接目标不得被跟随删除"

    def test_plain_file_not_removed(self, tmp_path):
        f = tmp_path / "stray.txt"
        f.write_text("x", encoding="utf-8")
        os.utime(f, (time.time() - 10 * 86400, time.time() - 10 * 86400))
        assert cleanup._sweep_codearts_task_dirs(roots=[tmp_path], probe=(True, set())) == 0
        assert f.exists()


class TestResidualMetrics:
    def test_snapshot_counts_dirs_and_bytes(self, tmp_path):
        _make_task_dir(tmp_path, "t-a")
        _make_task_dir(tmp_path, "t-b", age_days=10)
        cleanup._sweep_codearts_task_dirs(roots=[tmp_path], probe=(True, set()))
        snap = cleanup.codearts_tasks_metrics_snapshot()
        assert snap["codearts_tasks_residual_dirs"] == 1, "回收后只剩 1 个残留目录"
        assert snap["codearts_tasks_residual_bytes"] > 0

    def test_active_task_dir_not_counted_as_residual(self, tmp_path):
        """PR #2856 QA Optional：活跃任务目录不计入 residual 残留指标。"""
        _make_task_dir(tmp_path, "t-active", age_days=10)
        _make_task_dir(tmp_path, "t-residual", age_days=10)
        cleaned = cleanup._sweep_codearts_task_dirs(
            roots=[tmp_path], probe=(True, {"t-active"}))
        assert cleaned == 1, "非活跃且超 TTL 的目录照常回收"
        snap = cleanup.codearts_tasks_metrics_snapshot()
        assert snap["codearts_tasks_residual_dirs"] == 0, \
            "活跃目录（正常在场）不得计入 residual；唯一非活跃目录已被回收"

    def test_probe_failure_dirs_still_counted_as_residual(self, tmp_path):
        """PR #2856 QA Optional：探测故障时无法区分活跃与否，保持计入（fail-closed）。"""
        _make_task_dir(tmp_path, "t-maybe-active", age_days=10)
        cleaned = cleanup._sweep_codearts_task_dirs(roots=[tmp_path], probe=(False, set()))
        assert cleaned == 0, "fail-closed：探测故障只统计不删除"
        snap = cleanup.codearts_tasks_metrics_snapshot()
        assert snap["codearts_tasks_residual_dirs"] == 1

    def test_metrics_names_match_alert_contract(self):
        src = (ROOT / "deploy" / "alerts.yml").read_text(encoding="utf-8")
        # 第 4 轮复审 F1：告警必须走心跳派生的节点序列（worker 进程内 gauge 不可达）
        assert "grape_node_codearts_tasks_residual_dirs" in src
        assert "grape_node_codearts_tasks_residual_bytes" in src
        # 节点系列由 insight 模块注册（读心跳落库列），worker 侧只留进程内快照
        insight_src = (ROOT / "src" / "domains" / "insight" / "observability"
                       / "codearts_tasks.py").read_text(encoding="utf-8")
        assert "grape_node_codearts_tasks_residual_dirs" in insight_src
        assert "grape_node_codearts_tasks_residual_bytes" in insight_src
        cleanup_src = (ROOT / "src" / "domains" / "runtime" / "engine" / "cleanup.py").read_text(
            encoding="utf-8")
        # worker 侧快照仍是数据源；不再有进程内 prometheus Gauge（worker 无 prometheus_client）
        assert "codearts_tasks_metrics_snapshot" in cleanup_src


class TestSweepWiring:
    def test_disk_retention_runs_codearts_sweep(self, monkeypatch):
        """持锁/未持锁两条分支都经 sweep_disk_retention_once → 每轮每节点都跑。"""
        calls = []
        monkeypatch.setattr(cleanup, "_prune_bundle_retention", lambda: (0, 0))
        monkeypatch.setattr(cleanup, "_prune_build_cache_retention", lambda: (0, 0))
        monkeypatch.setattr(cleanup, "_mark_local_disk_pressure", lambda state: 0)
        monkeypatch.setattr(cleanup, "_sweep_codearts_task_dirs",
                            lambda: (calls.append(1) or 2))
        out = cleanup.sweep_disk_retention_once()
        assert calls, "sweep_disk_retention_once 必须调用 codearts 目录回收"
        assert out["cleaned"] >= 2

    def test_codearts_sweep_failure_does_not_mark_disk_pressure(self, monkeypatch):
        """第三方目录清理失败不得把节点摘流（cleanup_failed）。"""
        monkeypatch.setattr(cleanup, "_prune_bundle_retention", lambda: (0, 0))
        monkeypatch.setattr(cleanup, "_prune_build_cache_retention", lambda: (0, 0))
        marked = []
        monkeypatch.setattr(cleanup, "_mark_local_disk_pressure",
                            lambda state: (marked.append(state) or 0))

        def _boom():
            raise OSError("permission denied")
        monkeypatch.setattr(cleanup, "_sweep_codearts_task_dirs", _boom)
        out = cleanup.sweep_disk_retention_once()
        assert out["state"] == "", "codearts 目录清理失败不得置 cleanup_failed"
        assert marked == [""]
