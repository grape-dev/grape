"""Issue #536 S5：危险 DDL CI 卡点（scripts/check-destructive-ddl.py）单测。

验证行级判定规则：新增 DROP/RENAME/MODIFY COLUMN 必须在 _destructive_ddl(...)
调用行或 cleanup 声明块内，否则 FAIL。
"""
import importlib.util
import os
import subprocess
import sys

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPT = os.path.join(_REPO, "scripts", "check-destructive-ddl.py")

spec = importlib.util.spec_from_file_location("check_destructive_ddl", _SCRIPT)
assert spec is not None and spec.loader is not None
cdd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cdd)


class TestLineClassification:
    def test_bare_drop_column_is_destructive(self):
        assert cdd._DESTRUCTIVE_RE.search('c.execute("ALTER TABLE t DROP COLUMN c")')

    def test_bare_rename_column_is_destructive(self):
        assert cdd._DESTRUCTIVE_RE.search("ALTER TABLE t RENAME COLUMN a TO b")

    def test_bare_modify_column_is_destructive(self):
        assert cdd._DESTRUCTIVE_RE.search("ALTER TABLE t MODIFY COLUMN c INT")

    def test_add_column_is_not_destructive(self):
        assert not cdd._DESTRUCTIVE_RE.search("ALTER TABLE t ADD COLUMN c INT")

    def test_collected_call_line_passes(self):
        line = '_destructive_ddl(c, "ALTER TABLE t DROP COLUMN c", kind_hint="cleanup")'
        assert cdd._COLLECTED_RE.search(line)

    def test_cleanup_decl_line_passes(self):
        assert cdd._CLEANUP_DECL_RE.search(
            'register_migration("202611010001", "x", "cleanup", fn)')


class TestMainVerdict:
    def test_current_diff_passes(self, capsys):
        """对本仓库真实基线（默认分支）diff 的判定必须 PASS——覆盖多行调用/docstring/探测行。"""
        base, _ = cdd._detect_base()
        assert base, "仓库默认分支不可解析"
        rc = cdd.main(["check-destructive-ddl", "--base", base])
        out = capsys.readouterr().out
        assert rc == 0
        assert "PASS" in out or "WARN" in out

    def test_violation_lines_reported(self, monkeypatch, capsys):
        monkeypatch.setattr(cdd, "_added_lines",
                            lambda base: ([("src/api/db_setup.py",
                                            'c.execute("ALTER TABLE t DROP COLUMN c")')], None))
        rc = cdd.main(["check-destructive-ddl", "fake-base"])
        assert rc == 1
        assert "FAIL" in capsys.readouterr().out

    def test_collected_violation_lines_pass(self, monkeypatch, capsys):
        monkeypatch.setattr(cdd, "_added_lines", lambda base: ([
            ("src/api/db_setup.py", '_destructive_ddl(c, "ALTER TABLE t DROP COLUMN c", kind_hint="cleanup")'),
            ("src/api/db_setup.py", 'c.execute("ALTER TABLE t ADD COLUMN c INT")'),
        ], None))
        rc = cdd.main(["check-destructive-ddl", "fake-base"])
        assert rc == 0
        assert "PASS" in capsys.readouterr().out


class TestClassifierFalsePositives:
    """状态机分类器：真实仓库 diff 里出现过的三类非违规形态。"""

    def test_multiline_collected_call_passes(self):
        added = [
            "try:",
            "    c = db.cursor()",
            "    _destructive_ddl(",
            '        c, "ALTER TABLE grape_accounts MODIFY COLUMN email VARCHAR(255) DEFAULT NULL",',
            '        kind_hint="cleanup")',
        ]
        assert cdd._classify_added_lines(added) == []

    def test_docstring_mention_passes(self):
        added = [
            "def _destructive_ddl(c, ddl: str, *, kind_hint: str = \"cleanup\"):",
            '    """危险 DDL（DROP/RENAME/MODIFY COLUMN）唯一入口（Issue #536 D4-2）。',
            "",
            "    收口说明。",
            '    """',
        ]
        assert cdd._classify_added_lines(added) == []

    def test_membership_check_line_passes(self):
        added = [
            '                if "DROP COLUMN" in sql or "RENAME COLUMN" in sql or "MODIFY COLUMN" in sql:',
        ]
        assert cdd._classify_added_lines(added) == []

    def test_comment_line_passes(self):
        added = [
            "    # Issue #536：MODIFY COLUMN 属破坏性 DDL，统一走收口。",
        ]
        assert cdd._classify_added_lines(added) == []

    def test_real_violation_still_flagged(self):
        added = [
            '    c.execute("ALTER TABLE t DROP COLUMN c")',
        ]
        assert cdd._classify_added_lines(added) == [
            'c.execute("ALTER TABLE t DROP COLUMN c")']

    def test_uncollected_multiline_ddl_flagged(self):
        added = [
            "    c.execute(",
            '        "ALTER TABLE t RENAME COLUMN a TO b")',
        ]
        assert len(cdd._classify_added_lines(added)) == 1
class TestBaseResolution:
    """QA-Impt / #6575：base 解析优先级 + 不可解析时 fail-closed（退出码 2）。"""

    def test_detect_base_env_override(self, monkeypatch):
        """CI 目标分支优先于仓库默认分支；工位工作分支不得充当基线。"""
        monkeypatch.delenv("GRAPE_PR_DIFF", raising=False)
        monkeypatch.setenv("GRAPE_WORK_BRANCH", "weekly-09")
        monkeypatch.setenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "dev-branch")
        base, source = cdd._detect_base()
        assert base == "dev-branch"
        assert source == "pr_metadata"
        monkeypatch.delenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME")
        base, _ = cdd._detect_base()
        assert base != "weekly-09"

    def test_pr_base_wins_over_work_branch(self, monkeypatch):
        """#6575：PR base（GRAPE_PR_DIFF）优先于工位工作分支。"""
        monkeypatch.setenv("GRAPE_WORK_BRANCH", "arch-optimization-chenyan")
        monkeypatch.setenv("GRAPE_PR_DIFF", "9f3c2ab1d4e5f60718293a4b5c6d7e8f90a1b2c3")
        base, source = cdd._detect_base()
        assert base == "9f3c2ab1d4e5f60718293a4b5c6d7e8f90a1b2c3"
        assert source == "pr_metadata"

    def test_base_flag_wins_over_pr_base(self, monkeypatch):
        """显式 --base（及旧位置参数写法）优先于 PR base，来源标为 cli。"""
        monkeypatch.setenv("GRAPE_PR_DIFF", "pr-base-sha")
        assert cdd._resolve_base(["check-destructive-ddl", "--base", "origin/dev"]) == ("origin/dev", "cli")
        assert cdd._resolve_base(["check-destructive-ddl", "--base=origin/dev"]) == ("origin/dev", "cli")
        assert cdd._resolve_base(["check-destructive-ddl", "weekly-09"]) == ("weekly-09", "cli")

    def test_base_source_override(self):
        """--base-source 标注来源，供调用方声明 pr_metadata/default_branch。"""
        assert cdd._resolve_base(["x", "--base", "origin/dev", "--base-source", "pr_metadata"]) == (
            "origin/dev", "pr_metadata")

    def test_option_value_is_not_positional_base(self, monkeypatch):
        """选项值不得被当作位置 base：`--base-source pr_metadata` 无 --base 时应走探测。"""
        monkeypatch.delenv("GRAPE_PR_DIFF", raising=False)
        monkeypatch.delenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", raising=False)
        monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
        base, _source = cdd._resolve_base(["x", "--base-source", "pr_metadata"])
        assert base != "pr_metadata"

    def test_missing_option_value_exits_2(self):
        """--base / --base-source 缺值或空值 → 退出码 2，不回退默认分支静默放行。"""
        for extra in (["--base"], ["--base", ""], ["--base-source"]):
            proc = subprocess.run([sys.executable, _SCRIPT, *extra],
                                  capture_output=True, text=True)
            assert proc.returncode == 2, (extra, proc.stdout, proc.stderr)
            assert "default_branch" not in proc.stdout

    def test_reports_base_and_commit_count(self, monkeypatch, capsys):
        """回显实际使用的 base、来源与 diff 变更集提交数，便于复核审查范围。"""
        monkeypatch.setattr(cdd, "_added_lines", lambda base: ([], None))
        base, _ = cdd._detect_base()
        base = base or "HEAD"
        rc = cdd.main(["check-destructive-ddl", "--base", base])
        out = capsys.readouterr().out
        assert rc == 0
        assert f"base={base}" in out and "提交数=" in out and "来源" in out

    def test_unresolvable_base_fails_closed(self, capsys):
        """base 不可解析（origin 与本地均不存在）→ FAIL（退出码 2），不做 fail-open。"""
        rc = cdd.main(["check-destructive-ddl", "no-such-base-xyz-536"])
        out = capsys.readouterr().out
        assert rc == 2
        assert "FAIL" in out and "base" in out

    def test_explicit_base_wins_over_env(self, monkeypatch, capsys):
        """显式命令行 base 优先于环境变量（CI 显式传目标分支）。"""
        monkeypatch.setenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "some-other-branch")
        rc = cdd.main(["check-destructive-ddl", "no-such-base-xyz-536"])
        out = capsys.readouterr().out
        assert rc == 2
        assert "no-such-base-xyz-536" in out


class TestTableLevelDdl:
    """G-1：表级破坏性 DDL 与列级同等对待（否则重建迁移可回退成裸 DDL 而 CI 全绿）。"""

    def test_bare_drop_table_is_destructive(self):
        assert cdd._classify_added_lines(['c.execute("DROP TABLE user_credentials")'])

    def test_bare_rename_table_is_destructive(self):
        assert cdd._classify_added_lines(['c.execute("RENAME TABLE a TO b, c TO a")'])

    def test_alter_table_rename_to_is_destructive(self):
        assert cdd._classify_added_lines(
            ['c.execute("ALTER TABLE user_credentials__uqkind RENAME TO user_credentials")'])

    def test_truncate_table_is_destructive(self):
        assert cdd._classify_added_lines(['c.execute("TRUNCATE TABLE user_credentials")'])

    def test_collected_table_ddl_passes(self):
        assert cdd._classify_added_lines(
            ['_destructive_ddl(c, "DROP TABLE user_credentials__uqkind", kind_hint="cleanup")']) == []

    def test_table_ddl_membership_check_passes(self):
        assert cdd._classify_added_lines(['                if "DROP TABLE" in sql:']) == []


class TestPrBaseChangeset:
    """#6575 AC4：工作分支 ≠ PR base 时，DDL 增量只覆盖 PR 变更集。

    构造：fork 点之后，base 分支引入存量危险 DDL，工作分支停在 fork 附近，PR 分支
    基于 base 只新增无害行。以 PR base 为基线只看到 PR 变更集（PASS）；以工作分支
    为基线则 merge-base 退回 fork 点、把 base 侧存量 DDL 判成本次新增（FAIL）。
    """

    @staticmethod
    def _git(repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def _commit(self, repo, content, msg):
        path = repo / "src" / "api" / "db_setup.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        self._git(repo, "add", "-A")
        self._git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
                  "commit", "-q", "-m", msg)
        return self._git(repo, "rev-parse", "HEAD")

    def _setup(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        self._git(repo, "checkout", "-q", "-b", "work")
        fork = self._commit(repo, "def f():\n    pass\n", "fork")
        for i in range(3):
            self._commit(repo, f"def f():\n    pass\n    # work {i}\n", f"work {i}")
        work_sha = self._git(repo, "rev-parse", "HEAD")
        self._git(repo, "checkout", "-q", "-b", "dev", fork)
        dev = self._commit(
            repo,
            'def f():\n    c = None\n    c.execute("ALTER TABLE t DROP COLUMN legacy")\n',
            "dev legacy ddl")
        self._git(repo, "checkout", "-q", "-b", "pr", dev)
        self._commit(
            repo,
            'def f():\n    c = None\n    c.execute("ALTER TABLE t DROP COLUMN legacy")\n'
            '    c.execute("ALTER TABLE t ADD COLUMN ok INT")\n',
            "pr harmless")
        return repo, dev, work_sha

    def test_pr_base_limits_diff_to_changeset(self, tmp_path, monkeypatch, capsys):
        repo, dev_sha, _work_sha = self._setup(tmp_path)
        monkeypatch.setattr(cdd, "REPO_ROOT", str(repo))
        monkeypatch.setattr(cdd, "TARGET_FILES", ["src/api/db_setup.py"])

        added, err = cdd._added_lines(dev_sha)
        assert err is None
        text = "\n".join(t[2] for t in added if t[1] >= 0)
        assert "ADD COLUMN ok" in text
        assert "DROP COLUMN legacy" not in text

        rc = cdd.main(["check-destructive-ddl", "--base", dev_sha])
        out = capsys.readouterr().out
        assert rc == 0
        assert "提交数=" in out and "来源" in out

    def test_work_branch_base_would_see_legacy_ddl(self, tmp_path, monkeypatch):
        """反证：以工作分支为基线会把 base 侧存量 DDL 纳进范围。"""
        repo, _dev_sha, work_sha = self._setup(tmp_path)
        monkeypatch.setattr(cdd, "REPO_ROOT", str(repo))
        monkeypatch.setattr(cdd, "TARGET_FILES", ["src/api/db_setup.py"])
        added, err = cdd._added_lines(work_sha)
        assert err is None
        assert any("DROP COLUMN legacy" in (t[2] or "")
                   for t in added if t[1] >= 0)
