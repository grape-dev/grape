"""Issue #5263：worktree archive 跨 issue 整目录回收（TTL + 容量兜底）。

两级回收语义：

- per-issue 快照淘汰（`GRAPE_WORKTREE_ARCHIVE_KEEP`）不变——已有用例覆盖；
- 新增 issue 目录级回收：超 TTL（`GRAPE_WORKTREE_ARCHIVE_TTL_DAYS`，默认 7 天）
  整目录删除 + 容量兜底（archive 占 `shutil.disk_usage().total` 超比例，默认 5%）
  按 mtime 由旧到新整目录淘汰；
- 删除前三重活性校验（无 queued/dispatched/running 任务 / 未被 /proc/*/cwd 引用 /
  mtime 未被回写），任一不满足保守跳过；
- issue 目录名兼容 `pr_<num>_<uuid>`（PR 订阅伪 issue_id 形态）。
"""
import os

from src.domains.runtime.engine import worktree_guard as wg


def _write(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)


def _issue_dir(archive_root, issue):
    d = os.path.join(archive_root, str(issue))
    os.makedirs(d, exist_ok=True)
    return d


def _stamp_issue(archive_root, issue, mtime, size=4096, snap=True):
    """造一个带快照的 issue 目录并回写 mtime（目录 mtime = last-touch 口径）。"""
    d = _issue_dir(archive_root, issue)
    if snap:
        _write(os.path.join(d, "20261124T000000Z-00000001", "worktree.bundle"), size)
        _write(os.path.join(d, "coding-reset.json"), 64)
    os.utime(d, (mtime, mtime))
    return d


DAY = 86400.0


class TestTtlPrune:
    def test_ttl_default_7_days_boundary(self, tmp_path, monkeypatch):
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        # 6.9 天 → 保留；7.1 天 → 删除（默认 TTL=7）
        _stamp_issue(root, "11", now - 6.9 * DAY)
        _stamp_issue(root, "22", now - 7.1 * DAY)
        monkeypatch.delenv("GRAPE_WORKTREE_ARCHIVE_TTL_DAYS", raising=False)
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 1 and st["bytes"] > 0
        assert os.path.isdir(os.path.join(root, "11"))
        assert not os.path.exists(os.path.join(root, "22"))

    def test_ttl_env_overrides_default(self, tmp_path, monkeypatch):
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "33", now - 2.5 * DAY)
        monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_TTL_DAYS", "2")
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 1
        assert not os.path.exists(os.path.join(root, "33"))

    def test_ttl_env_invalid_falls_back_to_default(self, tmp_path, monkeypatch):
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "44", now - 6.5 * DAY)
        monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_TTL_DAYS", "abc")
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 0
        assert os.path.isdir(os.path.join(root, "44"))

    def test_ttl_zero_disables(self, tmp_path, monkeypatch):
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "55", now - 30 * DAY)
        monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_TTL_DAYS", "0")
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 0
        assert os.path.isdir(os.path.join(root, "55"))

    def test_pr_dir_name_supported(self, tmp_path, monkeypatch):
        """PR 订阅伪 issue_id 形态 pr_<num>_<uuid> 同样整目录回收。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        pr_dir = _stamp_issue(root, "pr_2125_c3c8f20b-4ecf-4fc1-b81e-81153c1518a3",
                              now - 9 * DAY)
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 1
        assert not os.path.exists(pr_dir)

    def test_active_issue_skipped(self, tmp_path, monkeypatch):
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "77", now - 9 * DAY)
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, {"77"}))

        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 0
        assert st["skipped_active"] == 1
        assert os.path.isdir(os.path.join(root, "77"))

    def test_active_probe_failure_deletes_nothing(self, tmp_path, monkeypatch):
        """活跃探测真故障（DB 不可用）→ fail-closed，本轮不删任何目录。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "88", now - 9 * DAY)
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (False, set()))

        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 0
        assert os.path.isdir(os.path.join(root, "88"))

    def test_proc_cwd_reference_skips(self, tmp_path, monkeypatch):
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "99", now - 9 * DAY)
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))
        monkeypatch.setattr(wg, "_archive_dir_in_use", lambda p: True)

        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 0
        assert os.path.isdir(os.path.join(root, "99"))

    def test_mtime_touched_during_window_skips(self, tmp_path, monkeypatch):
        """删除窗口内目录被回写（mtime 变新）→ 三重校验复核失败，跳过。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        old = now - 9 * DAY
        _stamp_issue(root, "1234", old)
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))
        # 第一次 getmtime（扫描阶段）读旧值后，把目录 mtime 回写为 now：
        # 模拟扫描与删除之间有新归档写入（reset record 落盘会刷新目录 mtime）。
        real_getmtime = os.path.getmtime
        calls = {"n": 0}

        def _getmtime(p, *a, **kw):
            m = real_getmtime(p, *a, **kw)
            if str(p).endswith("1234"):
                calls["n"] += 1
                if calls["n"] == 1:
                    return m          # 扫描阶段读旧值（已超 TTL）
                if calls["n"] == 2:
                    os.utime(p, (now, now))   # 删除前复核窗口回写 → mtime 变新
                    return now
            return m

        monkeypatch.setattr(os.path, "getmtime", _getmtime)
        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 0
        assert st["skipped_touched"] == 1
        assert os.path.isdir(os.path.join(root, "1234"))

    def test_ttl_exactly_7_days_kept(self, tmp_path, monkeypatch):
        """恰好 7.0 天边界：``now - mtime <= ttl`` 保留（「超 N 天」不含等号）。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "66", now - 7.0 * DAY)
        monkeypatch.delenv("GRAPE_WORKTREE_ARCHIVE_TTL_DAYS", raising=False)
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 0
        assert os.path.isdir(os.path.join(root, "66"))

    def test_dash_pr_prefix_not_touched(self, tmp_path, monkeypatch):
        """Spec 仅要求数字 issue 号与 ``pr_<num>_<uuid>``；``pr-`` 前缀不碰。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        dash = _stamp_issue(root, "pr-123", now - 30 * DAY)
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        st = wg._prune_expired_issue_archives(root, now=now)
        assert st["dirs"] == 0
        assert os.path.isdir(dash)

    def test_non_issue_entries_untouched(self, tmp_path, monkeypatch):
        """archive 根下的文件与非常规名目录（运维手工物）不碰。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "111", now - 9 * DAY)
        loose = os.path.join(root, "readme.txt")
        _write(loose, 10)
        os.utime(loose, (now - 30 * DAY, now - 30 * DAY))
        manual = os.path.join(root, "manual-notes")
        os.makedirs(manual)
        os.utime(manual, (now - 30 * DAY, now - 30 * DAY))
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        wg._prune_expired_issue_archives(root, now=now)
        assert os.path.isfile(loose)
        assert os.path.isdir(manual)

    def test_missing_root_returns_zero(self, tmp_path):
        st = wg._prune_expired_issue_archives(str(tmp_path / "nope"), now=1.0)
        assert st["dirs"] == 0 and st["bytes"] == 0


class TestCapacityEnforce:
    def test_over_ratio_evicts_oldest_until_below(self, tmp_path, monkeypatch):
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        # 3 个 issue 目录各 ~50KB，总 150KB；ratio=0.05、total=2MB → 阈值 100KB
        _stamp_issue(root, "101", now - 3 * DAY, size=50 * 1024)
        _stamp_issue(root, "202", now - 2 * DAY, size=50 * 1024)
        _stamp_issue(root, "303", now - 1 * DAY, size=50 * 1024)

        class _U:
            total = 2 * 1024 * 1024
            used = 0
            free = total
        monkeypatch.setattr(
            wg.shutil, "disk_usage", lambda p: _U())
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        st = wg._enforce_archive_capacity(root)
        assert st["dirs"] == 1                    # 只删最旧的 101 即回落到 100KB
        assert st["bytes"] > 0
        assert not os.path.exists(os.path.join(root, "101"))
        assert os.path.isdir(os.path.join(root, "202"))
        assert os.path.isdir(os.path.join(root, "303"))

    def test_under_ratio_noop(self, tmp_path, monkeypatch):
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "404", now - 3 * DAY, size=1024)

        class _U:
            total = 2 * 1024 * 1024
            used = 0
            free = total
        monkeypatch.setattr(wg.shutil, "disk_usage", lambda p: _U())
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        st = wg._enforce_archive_capacity(root)
        assert st["dirs"] == 0
        assert os.path.isdir(os.path.join(root, "404"))

    def test_active_skipped_but_eviction_continues(self, tmp_path, monkeypatch):
        """最旧目录活跃 → 跳过它继续淘汰次旧，直到回落。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "501", now - 3 * DAY, size=50 * 1024)
        _stamp_issue(root, "502", now - 2 * DAY, size=50 * 1024)
        _stamp_issue(root, "503", now - 1 * DAY, size=50 * 1024)

        class _U:
            total = 2 * 1024 * 1024
            used = 0
            free = total
        monkeypatch.setattr(wg.shutil, "disk_usage", lambda p: _U())
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, {"501"}))

        st = wg._enforce_archive_capacity(root)
        assert st["dirs"] == 1
        assert st["skipped_active"] == 1
        assert os.path.isdir(os.path.join(root, "501"))
        assert not os.path.exists(os.path.join(root, "502"))
        assert os.path.isdir(os.path.join(root, "503"))

    def test_ratio_env_override_and_zero_disables(self, tmp_path, monkeypatch):
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "601", now - 1 * DAY, size=10 * 1024)

        class _U:
            total = 100 * 1024
            used = 0
            free = total
        monkeypatch.setattr(wg.shutil, "disk_usage", lambda p: _U())
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))
        monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_CAPACITY_RATIO", "0")
        assert wg._enforce_archive_capacity(root)["dirs"] == 0
        assert os.path.isdir(os.path.join(root, "601"))

    def test_negative_ratio_disables(self, tmp_path, monkeypatch):
        """负比例同 <=0 关闭容量段（不得回落默认 0.05 反而开启回收）。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "602", now - 1 * DAY, size=10 * 1024)

        class _U:
            total = 100 * 1024
            used = 0
            free = total
        monkeypatch.setattr(wg.shutil, "disk_usage", lambda p: _U())
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))
        monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_CAPACITY_RATIO", "-0.1")
        assert wg._archive_capacity_ratio() <= 0
        assert wg._enforce_archive_capacity(root)["dirs"] == 0
        assert os.path.isdir(os.path.join(root, "602"))

    def test_capacity_aggregates_across_roots_same_fs(self, tmp_path, monkeypatch):
        """多仓共享盘：各 root 单独 <5%，合计超 5% 时按文件系统汇总口径触发淘汰。"""
        now = 2_000_000_000.0
        r1 = str(tmp_path / "r1" / ".grape" / "archive")
        r2 = str(tmp_path / "r2" / ".grape" / "archive")
        _stamp_issue(r1, "901", now - 3 * DAY, size=30 * 1024)
        _stamp_issue(r2, "902", now - 1 * DAY, size=30 * 1024)

        class _U:
            total = 1024 * 1024
            used = 0
            free = total
        monkeypatch.setattr(wg.shutil, "disk_usage", lambda p: _U())
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        # 单 root 各自 ~30KB < 5%×1MB=50KB → 单独不触发
        assert wg._enforce_archive_capacity(r1)["dirs"] == 0
        stats = wg.archive_recycle_roots([r1, r2], now=now)
        assert stats["cap_dirs"] == 1                 # 合计 60KB 超 50KB → 删最旧
        assert not os.path.exists(os.path.join(r1, "901"))
        assert os.path.isdir(os.path.join(r2, "902"))

    def test_probe_failure_noop(self, tmp_path, monkeypatch):
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "701", now - 9 * DAY, size=50 * 1024)

        class _U:
            total = 1024
            used = 0
            free = total
        monkeypatch.setattr(wg.shutil, "disk_usage", lambda p: _U())
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (False, set()))

        st = wg._enforce_archive_capacity(root)
        assert st["dirs"] == 0
        assert os.path.isdir(os.path.join(root, "701"))


class TestProcInUseFailClosed:
    def test_proc_absent_non_linux_returns_false(self, tmp_path, monkeypatch):
        """非 Linux（无 /proc）：无引用概念 → 不视为在用。"""
        d = tmp_path / "x"
        d.mkdir()
        real_isdir = os.path.isdir
        monkeypatch.setattr(
            wg.os.path, "isdir",
            lambda p: False if str(p) == "/proc" else real_isdir(p))
        assert wg._archive_dir_in_use(str(d)) is False

    def test_proc_listdir_error_treated_in_use(self, tmp_path, monkeypatch):
        """/proc 不可读/权限拒绝 → 保守按在用（不得 fail-open 误删）。"""
        d = tmp_path / "x"
        d.mkdir()

        def _deny(_p):
            raise PermissionError("denied")

        monkeypatch.setattr(wg.os, "listdir", _deny)
        assert wg._archive_dir_in_use(str(d)) is True

    def test_proc_cwd_permission_error_treated_in_use(self, tmp_path, monkeypatch):
        """单进程 cwd 读取权限拒绝 → 保守按在用（hidepid / 跨用户场景）。"""
        d = tmp_path / "x"
        d.mkdir()
        monkeypatch.setattr(
            wg.os, "listdir", lambda p: ["123"] if str(p) == "/proc" else [])

        def _deny(_p):
            raise PermissionError("denied")

        monkeypatch.setattr(wg.os, "readlink", _deny)
        assert wg._archive_dir_in_use(str(d)) is True

    def test_proc_exited_process_continues(self, tmp_path, monkeypatch):
        """进程已退出/僵尸（ProcessLookupError / FileNotFoundError）→ 无 cwd 可判。"""
        d = tmp_path / "x"
        d.mkdir()
        monkeypatch.setattr(
            wg.os, "listdir", lambda p: ["123"] if str(p) == "/proc" else [])

        def _gone(_p):
            raise ProcessLookupError()

        monkeypatch.setattr(wg.os, "readlink", _gone)
        assert wg._archive_dir_in_use(str(d)) is False

    def test_proc_cwd_reference_detected(self, tmp_path, monkeypatch):
        """正常路径：进程 cwd 位于目标目录之下 → 在用。"""
        d = tmp_path / "x"
        d.mkdir()
        monkeypatch.setattr(
            wg.os, "listdir", lambda p: ["123"] if str(p) == "/proc" else [])
        real_readlink = os.readlink
        monkeypatch.setattr(
            wg.os, "readlink",
            lambda p: str(d) if str(p) == "/proc/123/cwd" else real_readlink(p))
        assert wg._archive_dir_in_use(str(d)) is True


class TestRecycleOnce:
    def test_two_segment_stats(self, tmp_path, monkeypatch):
        """archive_recycle_once 返回 TTL 段与容量段两段独立计数。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "8001", now - 9 * DAY, size=2048)
        _stamp_issue(root, "8002", now - 1 * DAY, size=2048)

        class _U:
            total = 2 * 1024 * 1024
            used = 0
            free = total
        monkeypatch.setattr(wg.shutil, "disk_usage", lambda p: _U())
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))
        monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_TTL_DAYS", "7")

        stats = wg.archive_recycle_once(root, now=now)
        assert stats["ttl_dirs"] == 1 and stats["ttl_bytes"] > 0
        assert stats["cap_dirs"] == 0          # 删后未超比例
        assert stats["active_probe_ok"] is True
        assert not os.path.exists(os.path.join(root, "8001"))
        assert os.path.isdir(os.path.join(root, "8002"))

    def test_skip_counts_reported(self, tmp_path, monkeypatch):
        """跳过原因与探活结果真实回传（不再恒 0）。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "8101", now - 9 * DAY)     # active → skipped_active
        _stamp_issue(root, "8102", now - 9 * DAY)     # in use → skipped_in_use
        _stamp_issue(root, "8103", now - 9 * DAY)     # 可删

        class _U:
            total = 2 * 1024 * 1024
            used = 0
            free = total
        monkeypatch.setattr(wg.shutil, "disk_usage", lambda p: _U())
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, {"8101"}))
        monkeypatch.setattr(wg, "_archive_dir_in_use",
                            lambda p: str(p).endswith("8102"))

        stats = wg.archive_recycle_once(root, now=now)
        assert stats["ttl_dirs"] == 1
        assert stats["skipped_active"] == 1
        assert stats["skipped_in_use"] == 1
        assert stats["active_probe_ok"] is True
        assert os.path.isdir(os.path.join(root, "8101"))
        assert os.path.isdir(os.path.join(root, "8102"))
        assert not os.path.exists(os.path.join(root, "8103"))

    def test_probe_failure_reports_flag(self, tmp_path, monkeypatch):
        """探活真故障：active_probe_ok=False 且两段 0 删除。"""
        root = str(tmp_path / "archive")
        now = 2_000_000_000.0
        _stamp_issue(root, "8201", now - 9 * DAY)
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (False, set()))

        stats = wg.archive_recycle_once(root, now=now)
        assert stats["active_probe_ok"] is False
        assert stats["ttl_dirs"] == 0 and stats["cap_dirs"] == 0
        assert os.path.isdir(os.path.join(root, "8201"))


class TestSweeperWiring:
    def test_sweeper_returns_two_segment_counts(self, tmp_path, monkeypatch):
        """cleanup._prune_issue_archive_retention：per-issue 段与整目录段分别可断言。"""
        import time
        from src.domains.runtime.engine import cleanup

        now = time.time()          # 真实 now：per-issue 段删快照会把目录 mtime 刷到当前刻
        ws = str(tmp_path)
        root = os.path.join(ws, "gitcode", "o", "r", ".grape", "archive")
        # issue 1：3 份快照（per-issue 段会删 1 份），目录 fresh
        d1 = os.path.join(root, "1")
        for i in range(3):
            _write(os.path.join(d1, f"2026112{i}T000000Z-aaaa000{i}",
                                "worktree.bundle"), 100)
        # issue 9999：超 TTL，单份快照
        d2 = os.path.join(root, "9999")
        _write(os.path.join(d2, "20261120T000000Z-bbbb0001", "worktree.bundle"), 100)
        old = now - 9 * DAY
        os.utime(d2, (old, old))
        os.utime(d1, (now, now))

        monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_KEEP", "2")
        monkeypatch.setenv("GRAPE_WORKTREE_ARCHIVE_TTL_DAYS", "7")
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        res = cleanup._prune_issue_archive_retention(ws, now=now)
        assert res["per_issue_dirs"] == 1       # issue 1 的旧快照
        assert res["per_issue_bytes"] > 0       # 字节数真实回传（不再恒 0）
        assert res["issue_dirs"] == 1           # issue 9999 整目录
        assert res["issue_bytes"] > 0
        assert res["active_probe_ok"] is True
        assert res["skipped_active"] == 0
        assert os.path.isdir(d1)                # fresh 目录（mtime 被刷新）不整删
        assert not os.path.exists(d2)

    def test_multi_repo_shared_disk_capacity_aggregated(self, tmp_path, monkeypatch):
        """sweeper 多仓共享盘：容量段按文件系统汇总（不再逐 root 各自对照 total）。"""
        import time
        from src.domains.runtime.engine import cleanup

        now = time.time()
        ws = str(tmp_path)
        r1 = os.path.join(ws, "gitcode", "o", "r1", ".grape", "archive")
        r2 = os.path.join(ws, "gitcode", "o", "r2", ".grape", "archive")
        d1 = _stamp_issue(r1, "1", now - 3 * DAY, size=30 * 1024)
        d2 = _stamp_issue(r2, "2", now - 1 * DAY, size=30 * 1024)

        class _U:
            total = 1024 * 1024
            used = 0
            free = total
        monkeypatch.setattr(wg.shutil, "disk_usage", lambda p: _U())
        monkeypatch.setattr(wg, "_active_issue_keys", lambda: (True, set()))

        res = cleanup._prune_issue_archive_retention(ws, now=now)
        assert res["cap_dirs"] == 1             # 合计 60KB 超 50KB → 删最旧 r1
        assert not os.path.exists(d1)
        assert os.path.isdir(d2)