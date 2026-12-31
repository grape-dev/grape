"""Issue #7221：QA 走查表按 ref 拉取 PR 源分支 commit，而非全量列表再过滤。

`git-repo commits` 不传 `--sha` 时返回仓库默认分支历史，PR 源分支的 commit 不在其中，
旧口径「全量拉取 + base..head 过滤」必然得到空结果并阻塞「PR 范围 commit」审查。
守卫断言承载口径的命令行、区间终点规则与只读兜底边界，不校验散文措辞顺序。
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RUNBOOK = ".grape/skills/qa/openspec-pr-reviewer/references/openspec-review-runbook.md"
CLI_REF = ".grape/skills/qa/openspec-pr-reviewer/references/grape-cli-reference.md"


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _commit_command_lines(text):
    return [line for line in text.splitlines()
            if re.match(r"\s*grape git-repo commits\b", line)]


def test_pr_commits_pulled_from_head_sha():
    """拉取起点必须是 pulls get 的 head.sha，默认分支全量列表拿不到源分支 commit。"""
    for rel in (RUNBOOK, CLI_REF):
        text = _read(rel)
        lines = _commit_command_lines(text)
        assert lines, f"{rel} 缺少 git-repo commits 拉取命令"
        assert all("--sha" in line for line in lines), (
            f"{rel} 的 commits 命令未传 --sha，会落到默认分支历史")

    runbook = _read(RUNBOOK)
    assert 'HEAD_SHA=' in runbook and 'BASE_SHA=' in runbook, (
        "走查表未从 pulls get 取 head.sha/base.sha，区间起点与终点无来源")
    assert '--sha "$HEAD_SHA"' in runbook


def test_old_full_list_filter_wording_gone():
    """旧口径（全量拉取后按 base..head 过滤）必须删除，避免自相矛盾的指引。"""
    runbook = _read(RUNBOOK)
    assert "base..head sha 过滤" not in runbook
    assert "commits --sha" in runbook and "已支持按 ref" in runbook, (
        "未写明 commits --sha 已支持按 ref 拉取")
    assert not re.search(r"^\s*grape git-repo pulls commits\b", runbook, re.M), (
        "仍把不存在的 pulls commits 当作可用命令")


def test_interval_end_and_readonly_fallback_documented():
    """区间终点按 base.sha 截断；base.sha 不在链上时保留只读 git log 兜底并写清边界。"""
    runbook = _read(RUNBOOK)
    assert "base.sha" in runbook and "parents" in runbook
    assert "git log" in runbook and "只读" in runbook, "只读兜底条款缺失"
    assert "per_page" in runbook


def test_continuation_skips_boundary_commit_and_reports_bottom():
    """--sha 是闭区间起点，续拉必须跳过重出的边界 commit，并给出「到底」停止信号。"""
    runbook = _read(RUNBOOK)
    assert "reached_base=" in runbook and "bottom=" in runbook and "next=" in runbook, (
        "分页续拉未输出 reached_base/bottom/next 状态行，续拉与停止无机器可读信号")
    assert "闭区间起点" in runbook and 'page[0]["sha"] == skip' in runbook, (
        "未写明 --sha 闭区间语义，也未跳过与续拉起点同 sha 的首条")
    assert re.search(r"not full or not page or not page\[-1\]\.get\(\"parents\"\)", runbook), (
        "「到底」判据未落到「去重前页长 < per_page」或「末条无 parents」")


def test_base_not_ancestor_case_lives_in_readonly_fallback_permission():
    """分枝后前进（base.sha 非 head 祖先）必须与缺字段/404 同列只读兜底许可集，不得两处互斥。"""
    runbook = _read(RUNBOOK)
    fallback = [line for line in runbook.splitlines() if "只读兜底边界（唯一许可集）" in line]
    assert len(fallback) == 1, "只读兜底许可集应只在一处声明"
    assert "非 head 祖先" in fallback[0], (
        "只读兜底许可集未包含「base.sha 非 head 祖先」，与区间终点兜底条款互斥")
    assert "404" in fallback[0] and "head.sha" in fallback[0]
    assert "merge" in fallback[0], (
        "含 merge 的区间（日期序不可按线性截断）未并入只读兜底许可集")


def test_per_page_literal_single_source_and_next_cleared_on_hit():
    """per_page 只从一个变量传入脚本；区间已闭合/转兜底时不得再打印下一页指针。"""
    runbook = _read(RUNBOOK)
    assert '--per_page "$PER_PAGE"' in runbook, "commits 命令未使用 PER_PAGE 变量"
    assert "full = len(page) >= per_page" in runbook, (
        "页满判据仍写死字面量，改 per_page 即失真")
    assert "not full or not page or not page[-1].get(\"parents\")" in runbook


def test_head_base_sha_parsers_accept_cli_envelope():
    """走查表前导 HEAD_SHA/BASE_SHA 解析必须兼容 0.4 --json-out envelope（head/base 在 data 下）。"""
    import json
    import subprocess
    import sys

    runbook = _read(RUNBOOK)
    block = runbook[runbook.index("PR_JSON="):runbook.index("grape git-repo pulls files")]
    parsers = {}
    for line in block.splitlines():
        for key in ("HEAD_SHA", "BASE_SHA"):
            if line.startswith(key + "="):
                match = re.search(r"python3 -c '([^']+)'", line)
                assert match, f"{key} 未用内联 python 解析: {line}"
                parsers[key] = match.group(1)
    assert set(parsers) == {"HEAD_SHA", "BASE_SHA"}, "走查表缺 HEAD_SHA/BASE_SHA 解析行"

    head = "1" * 40
    base = "2" * 40
    payload = {
        "data": {"number": 1, "head": {"sha": head}, "base": {"sha": base}},
        "_command": "git-repo pulls get",
        "_schema_version": "1",
    }
    for key, expected in (("HEAD_SHA", head), ("BASE_SHA", base)):
        run = subprocess.run([sys.executable, "-c", parsers[key]],
                             input=json.dumps(payload), capture_output=True, text=True)
        assert run.returncode == 0, f"{key}: {run.stderr}"
        assert run.stdout.strip() == expected, (key, run.stdout, expected)


def _extract_interval_script(text):
    """取走查表 Step 1 中 commits 管道的 python 片段（跳过同块前面的 pulls get 解析器）。"""
    start = text.index("python3 -c '", text.index("grape git-repo commits"))
    start += len("python3 -c '")
    end = text.index("\n' \"$BASE_SHA\"", start)
    return text[start:end]


def test_merge_interval_reports_all_commits_not_truncated_at_base():
    """1afabeb437 型 merge 区间：base 在日期序里先于 side-branch commit，必须报 5 条而非 1 条。"""
    import json
    import subprocess
    import sys
    import tempfile

    script = _extract_interval_script(_read(RUNBOOK))

    def git(cwd, *args, env=None):
        return subprocess.run(["git", *args], cwd=cwd, env=env,
                              check=True, capture_output=True, text=True).stdout.strip()

    with tempfile.TemporaryDirectory() as tmp:
        git(tmp, "init", "-q")
        git(tmp, "config", "user.email", "t@example.com")
        git(tmp, "config", "user.name", "t")
        git(tmp, "checkout", "-q", "-b", "main")

        def commit(msg, when, filename="f.txt"):
            env = os.environ.copy()
            env.update({"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when})
            with open(os.path.join(tmp, filename), "a", encoding="utf-8") as f:
                f.write(msg + "\n")
            git(tmp, "add", filename)
            git(tmp, "commit", "-q", "-m", msg, env=env)
            return git(tmp, "rev-parse", "HEAD")

        a = commit("root", "2026-12-11T14:00:00+08:00", "root.txt")
        git(tmp, "checkout", "-q", "-b", "side")
        side_leaves = [commit(f"side-{i}", f"2026-12-11T15:{i * 15:02d}:00+08:00", "side.txt")
                       for i in range(4)]
        # 固定为递增日期：15:00 / 15:15 / 15:30 / 15:45
        # side_leaves[3] 为 side 分支 tip，早于 main 上 base 的 17:00
        git(tmp, "checkout", "-q", "main")
        base = commit("base", "2026-12-11T17:00:00+08:00", "main.txt")
        env = os.environ.copy()
        env.update({"GIT_AUTHOR_DATE": "2026-12-11T18:00:00+08:00",
                    "GIT_COMMITTER_DATE": "2026-12-11T18:00:00+08:00"})
        git(tmp, "merge", "-q", "--no-ff", "side", "-m", "merge: sync side", env=env)
        head = git(tmp, "rev-parse", "HEAD")

        order = [head, base, side_leaves[3], side_leaves[2], side_leaves[1], side_leaves[0], a]
        items = []
        for sha in order:
            parents = git(tmp, "rev-list", "--parents", "-n", "1", sha).split()[1:]
            items.append({"sha": sha, "parents": [{"sha": p} for p in parents],
                          "commit": {"message": "msg " + sha[:7]}})
        payload = {"data": items, "_pagination": {"has_more": False}}

        run = subprocess.run(
            [sys.executable, "-c", script, base, "", head, "100"],
            cwd=tmp, input=json.dumps(payload), capture_output=True, text=True)
        assert run.returncode == 0, run.stderr
        lines = run.stdout.strip().splitlines()
        assert "merge=True" in lines[0], lines[0]
        assert "fallback=readonly_git" in lines[0], lines[0]
        assert "next=" in lines[0] and not lines[0].split("next=")[1], (
            f"转兜底后仍打印下一页指针: {lines[0]}")
        reported = {line.split()[0] for line in lines[1:]}
        expected = {s[:12] for s in [head, *side_leaves]}
        assert len(reported) == 5 and reported == expected, (
            f"merge 区间应报 5 条而非截断，实际 {sorted(reported)}")


def test_linear_page_envelope_and_closed_next():
    """线性区间命中 base 即闭合，next 必须为空（不再误导续拉）；兼容 0.4 envelope。"""
    import json
    import subprocess
    import sys

    script = _extract_interval_script(_read(RUNBOOK))
    head = "a" * 40
    base = "b" * 40
    page = {"data": [
        {"sha": head, "parents": [{"sha": base}],
         "commit": {"message": "fix(#7221): head\n"}},
        {"sha": base, "parents": [{"sha": "c" * 40}],
         "commit": {"message": "prev\n"}},
    ], "_pagination": {"has_more": True}}
    run = subprocess.run(
        [sys.executable, "-c", script, base, "", head, "100"],
        input=json.dumps(page), capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    lines = run.stdout.strip().splitlines()
    status = lines[0]
    assert "reached_base=True" in status and "merge=False" in status, status
    assert "next=" in status and not status.split("next=")[1], (
        f"区间闭合后仍打印 next=: {status}")
    assert lines[1].startswith("aaaaaaaaaaaa"), lines
