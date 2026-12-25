#!/usr/bin/env python3
"""article-qa CLI：文章归档 + QA 段 done（只建 PR，不合入）。

Issue #13445：
  - `done --stage qa` 只执行 `pulls list` / `pulls create`，删除自动 `pulls merge`；
  - `git_archive` 在源与目标为同一文件（realpath/同 inode）时幂等跳过，
    修复 `.grape/article` 作 workdir 时的 shutil.SameFileError。

用法：
    python3 article_qa_cli.py archive --workdir .grape/article --repo-root .
    python3 article_qa_cli.py done --stage qa --workdir .grape/article \
      --repo-root . --branch feat/article-x --base weekly-11-zhn \
      --title "docs(article): x" --dry-run --json-out

退出码：0 成功；1 业务失败；2 输入/环境错误。
"""

from __future__ import annotations

import argparse
import filecmp
import json
import os
import shutil
import subprocess
import sys

EXIT_OK = 0
EXIT_BUSINESS = 1
EXIT_ENV = 2

DEFAULT_ARCHIVE_DIR = os.path.join(".grape", "article")


class Diagnostics:
    """进程内诊断缓冲：异常回退分支必须留痕，禁止静默吞掉异常。

    每次命中回退路径都写入一条结构化记录，并随 ArchiveResult 返回，
    同时由 CLI 输出到 stderr，保证「异常被捕获」这件事本身可断言、可观测。
    """

    def __init__(self):
        self._entries = []

    def record(self, event, exc=None, **fields):
        entry = {"event": event}
        if exc is not None:
            entry["exception"] = "%s: %s" % (type(exc).__name__, exc)
        entry.update(fields)
        self._entries.append(entry)
        return entry

    def snapshot(self, since=0):
        return [dict(entry) for entry in self._entries[since:]]

    def size(self):
        return len(self._entries)

    def clear(self):
        del self._entries[:]


DIAGNOSTICS = Diagnostics()


class ArchiveResult:
    def __init__(self, src, dst, action, copied=0, skipped=0, diagnostics=None):
        self.src = src
        self.dst = dst
        self.action = action
        self.copied = copied
        self.skipped = skipped
        self.diagnostics = list(diagnostics or [])

    def as_dict(self):
        return {
            "src": self.src,
            "dst": self.dst,
            "action": self.action,
            "copied": self.copied,
            "skipped": self.skipped,
            "diagnostics": [dict(entry) for entry in self.diagnostics],
        }


def _norm(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _same_file(src, dst):
    """源/目标是否指向同一文件或目录；realpath 或同 inode 任一命中即为真。"""
    try:
        if not (os.path.exists(src) and os.path.exists(dst)):
            return False
    except OSError as exc:
        # 存在性探针失败（权限/挂载等）：留痕后继续走 realpath/inode 兜底比较。
        DIAGNOSTICS.record("same_file.exists_probe_failed", exc,
                           src=src, dst=dst, fallback="realpath")
    try:
        if os.path.samefile(src, dst):
            return True
    except (OSError, ValueError) as exc:
        # 同 inode 探针不可用：留痕后由 realpath 比较兜底，语义不变。
        DIAGNOSTICS.record("same_file.samefile_probe_failed", exc,
                           src=src, dst=dst, fallback="realpath")
    return _norm(src) == _norm(dst)


def _same_content(src, dst):
    """目标已存在且内容一致时视为已归档，保证重复执行幂等。"""
    if not (os.path.isfile(src) and os.path.isfile(dst)):
        return False
    try:
        if os.path.getsize(src) != os.path.getsize(dst):
            return False
        return filecmp.cmp(src, dst, shallow=False)
    except OSError as exc:
        # 内容比对失败（读错误/竞态）：留痕并按「内容不一致」处理，走正常复制。
        DIAGNOSTICS.record("same_content.compare_failed", exc,
                           src=src, dst=dst, fallback="copy")
        return False


def _is_within(child, parent):
    child_n = _norm(child)
    parent_n = _norm(parent)
    try:
        return os.path.commonpath([child_n, parent_n]) == parent_n
    except ValueError as exc:
        # 混合盘符/相对路径等无法比较：留痕并保守判定「不在内部」。
        DIAGNOSTICS.record("is_within.commonpath_failed", exc,
                           child=child_n, parent=parent_n, fallback="not_within")
        return False


def git_archive(src, dst):
    """把 src 归档到 dst；同路径/同 inode 幂等跳过，返回 ArchiveResult。"""
    start = DIAGNOSTICS.size()

    src = os.path.abspath(src)
    dst = os.path.abspath(dst)

    def _result(action, copied=0, skipped=0):
        return ArchiveResult(src, dst, action, copied=copied, skipped=skipped,
                             diagnostics=DIAGNOSTICS.snapshot(start))

    if not os.path.exists(src):
        raise FileNotFoundError("archive source not found: %s" % src)

    if _same_file(src, dst):
        return _result("skipped", skipped=1)

    if os.path.isfile(src) or os.path.islink(src):
        if os.path.isdir(dst):
            raise IsADirectoryError("archive destination is a directory: %s" % dst)
        parent = os.path.dirname(dst)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.exists(dst) and (_same_file(src, dst) or _same_content(src, dst)):
            return _result("skipped", skipped=1)
        shutil.copy2(src, dst)
        return _result("copied", copied=1)

    if not os.path.isdir(src):
        raise ValueError("archive source is neither file nor directory: %s" % src)
    if os.path.exists(dst) and not os.path.isdir(dst):
        raise NotADirectoryError("archive destination is not a directory: %s" % dst)

    os.makedirs(dst, exist_ok=True)
    copied = 0
    skipped = 0
    dst_inside_src = _is_within(dst, src) and _norm(dst) != _norm(src)

    for root, dirs, files in os.walk(src):
        if dst_inside_src:
            dirs[:] = [d for d in dirs if _norm(os.path.join(root, d)) != _norm(dst)]
        rel = os.path.relpath(root, src)
        target_root = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(target_root, exist_ok=True)
        for name in files:
            s = os.path.join(root, name)
            d = os.path.join(target_root, name)
            if _same_file(s, d):
                skipped += 1
                continue
            if os.path.exists(d) and (_same_file(s, d) or _same_content(s, d)):
                skipped += 1
                continue
            shutil.copy2(s, d)
            copied += 1

    action = "skipped" if copied == 0 else "copied"
    return _result(action, copied=copied, skipped=skipped)


def _run_grape(args):
    proc = subprocess.run(["grape"] + args, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError("grape %s failed (rc=%d): %s" % (
            " ".join(args), proc.returncode, (proc.stderr or proc.stdout).strip()))
    return proc.stdout


def _parse_json_output(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line, strict=False)
            except json.JSONDecodeError:
                continue
    return None


def build_done_plan(repo_owner, repo_name, branch, base, title, issue_number=None, body=None):
    """返回 done --stage qa 的命令计划：只有列表与创建，绝无合并。"""
    payload = {
        "title": title,
        "head": branch,
        "base": base,
        "prune_source_branch": True,
    }
    if issue_number:
        payload["related_issue_nums"] = [int(issue_number)]
    if body:
        payload["body"] = body

    repo_args = ["--owner", repo_owner, "--repo", repo_name]
    return [
        ["git-repo", "pulls", "list"] + repo_args
        + ["--state", "open", "--per_page", "100", "--json-out"],
        ["git-repo", "pulls", "create"] + repo_args
        + ["--json", json.dumps(payload, ensure_ascii=False), "--json-out"],
    ]


def assert_stage_safe(stage, commands):
    if stage != "qa":
        return
    for cmd in commands:
        tokens = [str(x) for x in cmd]
        if "merge" in tokens:
            raise RuntimeError("done --stage qa 禁止合并自产 PR：%s" % " ".join(tokens))


def _open_pr_payload_from(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("pulls", "items", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def _open_pr_payload(list_output):
    return _open_pr_payload_from(_parse_json_output(list_output))


def _has_more(data):
    """判断列表结果是否还有下一页（has_more / _pagination / next）。"""
    if not isinstance(data, dict):
        return False
    if data.get("has_more") is True:
        return True
    pag = data.get("_pagination") or data.get("pagination")
    if isinstance(pag, dict):
        total = pag.get("total") or pag.get("total_count")
        per_page = pag.get("per_page")
        page = pag.get("page") or pag.get("current_page")
        if isinstance(total, int) and isinstance(per_page, int) and isinstance(page, int):
            return page * per_page < total
    return bool(data.get("next"))


def _list_all_open_prs(runner, base_cmd, max_pages=100):
    """按 has_more 翻页拉全量 open PR，避免 >per_page 时查重漏判。"""
    pulls = []
    page = 1
    while page <= max_pages:
        cmd = list(base_cmd)
        if page > 1:
            cmd += ["--page", str(page)]
        data = _parse_json_output(runner(cmd))
        pulls.extend(_open_pr_payload_from(data))
        if not _has_more(data):
            break
        page += 1
    return pulls


def _find_existing_pr(pulls, branch):
    for pr in pulls:
        if not isinstance(pr, dict):
            continue
        head = pr.get("head")
        head_ref = head.get("ref") if isinstance(head, dict) else pr.get("head_ref")
        if head_ref == branch:
            return pr
    return None


def run_done(stage, workdir, repo_root, archive_dir=None, branch=None, base=None,
             title=None, body=None, issue_number=None, dry_run=False,
             repo_owner=None, repo_name=None, runner=None):
    repo_root = os.path.abspath(repo_root)
    workdir_abs = workdir if os.path.isabs(workdir) else os.path.join(repo_root, workdir)
    archive_abs = archive_dir or os.path.join(repo_root, DEFAULT_ARCHIVE_DIR)
    if not os.path.isabs(archive_abs):
        archive_abs = os.path.join(repo_root, archive_abs)

    archive = git_archive(workdir_abs, archive_abs)

    full_name = os.environ.get("REPO_FULL_NAME", "")
    full_owner, _, full_repo = full_name.partition("/")
    repo_owner = repo_owner or os.environ.get("REPO_OWNER") or full_owner
    repo_name = repo_name or os.environ.get("REPO_NAME") or full_repo
    branch = branch or "feat/article-publish"
    base = base or os.environ.get("GRAPE_WORK_BRANCH") or "main"
    title = title or "docs(article): publish article"

    commands = build_done_plan(repo_owner, repo_name, branch, base, title,
                               issue_number=issue_number, body=body)
    assert_stage_safe(stage, commands)

    result = {
        "stage": stage,
        "archive": archive.as_dict(),
        "branch": branch,
        "base": base,
        "commands": commands,
        "dry_run": bool(dry_run),
        "pr_number": None,
        "action": "planned" if dry_run else None,
    }

    if dry_run:
        return result

    if not repo_owner or not repo_name:
        raise EnvironmentError("REPO_OWNER/REPO_NAME 缺失，无法创建 PR")

    runner = runner or _run_grape
    pulls = _list_all_open_prs(runner, commands[0])
    existing = _find_existing_pr(pulls, branch)
    if existing and existing.get("number"):
        result["pr_number"] = existing.get("number")
        result["action"] = "reused"
        return result

    create_out = runner(commands[1])
    created = _parse_json_output(create_out) or {}
    result["pr_number"] = created.get("number") or created.get("id")
    result["action"] = "created"
    return result


def _emit_diagnostics(entries):
    """把异常回退留痕输出到 stderr，保证运行时同样可观测。"""
    for entry in entries or []:
        event = entry.get("event", "diagnostic")
        exc = entry.get("exception")
        suffix = " (%s)" % exc if exc else ""
        print("warning: %s%s" % (event, suffix), file=sys.stderr)


def _print_result(result, json_out):
    _emit_diagnostics(result["archive"].get("diagnostics"))
    if json_out:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    archive = result["archive"]
    print("archive: action=%s src=%s dst=%s copied=%d skipped=%d" % (
        archive["action"], archive["src"], archive["dst"],
        archive["copied"], archive["skipped"]))
    if result.get("dry_run"):
        print("dry-run: %d command(s) planned" % len(result["commands"]))
        for cmd in result["commands"]:
            print("  grape " + " ".join(cmd))
    else:
        print("PR: %s (%s)" % (result.get("pr_number"), result.get("action")))
    print("next_step: a2a handoff to sre for merge gate")


def build_parser():
    parser = argparse.ArgumentParser(description="article-qa CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    archive = sub.add_parser("archive", help="archive article workdir")
    archive.add_argument("--workdir", required=True)
    archive.add_argument("--repo-root", default=".")
    archive.add_argument("--archive-dir", default=None)
    archive.add_argument("--json-out", action="store_true")

    done = sub.add_parser("done", help="QA stage: create PR only, never merge")
    done.add_argument("--stage", default="qa", choices=["qa"])
    done.add_argument("--workdir", required=True)
    done.add_argument("--repo-root", default=".")
    done.add_argument("--archive-dir", default=None)
    done.add_argument("--branch", default=None)
    done.add_argument("--base", default=None)
    done.add_argument("--title", default=None)
    done.add_argument("--body", default=None)
    done.add_argument("--issue-number", default=None)
    done.add_argument("--repo-owner", default=None)
    done.add_argument("--repo-name", default=None)
    done.add_argument("--dry-run", action="store_true")
    done.add_argument("--json-out", action="store_true")

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "archive":
            repo_root = os.path.abspath(args.repo_root)
            workdir_abs = args.workdir if os.path.isabs(args.workdir) else os.path.join(repo_root, args.workdir)
            archive_abs = args.archive_dir or os.path.join(repo_root, DEFAULT_ARCHIVE_DIR)
            if not os.path.isabs(archive_abs):
                archive_abs = os.path.join(repo_root, archive_abs)
            result = git_archive(workdir_abs, archive_abs)
            _emit_diagnostics(result.diagnostics)
            if args.json_out:
                print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
            else:
                print("archive: action=%s dst=%s copied=%d skipped=%d" % (
                    result.action, result.dst, result.copied, result.skipped))
            return EXIT_OK

        result = run_done(
            stage=args.stage,
            workdir=args.workdir,
            repo_root=args.repo_root,
            archive_dir=args.archive_dir,
            branch=args.branch,
            base=args.base,
            title=args.title,
            body=args.body,
            issue_number=args.issue_number,
            dry_run=args.dry_run,
            repo_owner=args.repo_owner,
            repo_name=args.repo_name,
        )
        _print_result(result, args.json_out)
        return EXIT_OK
    except EnvironmentError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return EXIT_ENV
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError, ValueError) as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return EXIT_ENV
    except (RuntimeError, OSError) as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return EXIT_BUSINESS


if __name__ == "__main__":
    sys.exit(main())