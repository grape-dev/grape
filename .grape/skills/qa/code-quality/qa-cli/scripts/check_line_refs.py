#!/usr/bin/env python3

import argparse
import base64
import json
import os
import re
import subprocess
import sys

EXIT_OK = 0
EXIT_DEFECT = 1
EXIT_ERROR = 2


SNIPPET_MAX = 60

LINE_TEXT_MAX = 100


RE_COLON = re.compile(
    r"(?<![\w/.\-])"
    r"(?:(?P<qual>[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+):)?"
    r"(?P<path>(?:[A-Za-z0-9_.\-]+/)*[A-Za-z0-9_.\-]+)"
    r":L(?P<start>\d+)(?:-L?(?P<end>\d+))?"
    r"(?![\w])"
)

RE_SPACE = re.compile(
    r"(?<![\w/.\-])"
    r"(?:(?P<qual>[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+):)?"
    r"(?P<path>(?:[A-Za-z0-9_.\-]+/)*[A-Za-z0-9_.\-]+)"
    r" L(?P<start>\d+)(?:-L?(?P<end>\d+))?"
    r"(?![\w])"
)

RE_LINK = re.compile(
    r"\]\(\s*(?P<path>[^)\s]+?)"
    r"#L(?P<start>\d+)(?:-L?(?P<end>\d+))?"
    r"\s*\)"
)

RE_AT_REF = re.compile(
    r"(?<![\w/.\-])"
    r"(?:(?P<qual>[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+):)?"
    r"(?P<path>(?:[A-Za-z0-9_.\-]+/)*[A-Za-z0-9_.\-]+)"
    r"@(?P<ref>[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)*)"
    r"#L(?P<start>\d+)(?:-L?(?P<end>\d+))?"
    r"(?![\w])"
)

RE_BARE = re.compile(r"(?<![\w.:/\-])L(?P<num>\d+)(?![\w])")


RE_IGNORE_FENCE = re.compile(
    r"^[ \t]*(?P<fence>`{3,}|~{3,})[^\n]*line-refs-ignore[^\n]*\n[\s\S]*?^[ \t]*(?P=fence)[ \t]*$",
    re.MULTILINE,
)

DEFAULT_REPO_ROOT = "."


class EnvError(Exception):
    pass


def count_lines(text):
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def split_lines(text):
    if not text:
        return []
    return text.split("\n")


def is_path_like(path):
    if not path or path in (".", ".."):
        return False
    if path.startswith(("http://", "https://")):
        return False
    if "/" in path:
        return True
    return "." in path and not path.startswith(".")


def is_external_url(path):
    return path.startswith(("http://", "https://", "ftp://", "git@"))


def normalize_path(path):
    p = path.strip().strip("`'\"")
    p = p.rstrip(".,;:)")
    return p


def mask_ignored_blocks(markdown_text):
    return RE_IGNORE_FENCE.sub("", markdown_text)


def snippet(text):
    t = " ".join(text.split())
    return t if len(t) <= SNIPPET_MAX else t[: SNIPPET_MAX - 1] + "…"


class SourceResolver:

    def __init__(self, repo_root, repo=None, ref=None, grape_bin="grape"):
        self.repo_root = repo_root
        self.repo = repo
        self.ref = ref
        self.grape_bin = grape_bin
        self._cache = {}
        self.remote = bool(repo and ref)

    def _owner_repo(self):
        owner, _, name = self.repo.partition("/")
        if not owner or not name:
            raise EnvError("--repo 需形如 owner/repo，实际为: %s" % self.repo)
        return owner, name

    def _read_remote(self, rel_path, ref=None):
        target_ref = ref or self.ref
        owner, name = self._owner_repo()
        cmd = [
            self.grape_bin,
            "git-repo",
            "contents",
            "--owner",
            owner,
            "--repo",
            name,
            "--path",
            rel_path,
            "--ref",
            target_ref,
            "--json-out",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except FileNotFoundError:
            raise EnvError("未找到 grape CLI（$PATH 中不可用），无法按 --ref 读取被引文件")
        except subprocess.TimeoutExpired:
            raise EnvError("读取 %s@%s 超时（grape git-repo contents）" % (rel_path, target_ref))
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            low = err.lower()
            if "404" in low or "not_found" in low or "not found" in low or "no such file" in low:
                return None
            raise EnvError(
                "读取 %s@%s 失败（grape git-repo contents 退出码 %d）：%s"
                % (rel_path, target_ref, proc.returncode, err.splitlines()[0] if err else "无输出")
            )
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            raise EnvError("grape git-repo contents 返回非 JSON：%s" % proc.stdout[:200])
        if not isinstance(payload, dict) or "content" not in payload:
            return None
        if payload.get("encoding") == "base64":
            return base64.b64decode(payload["content"]).decode("utf-8", "replace")
        return payload.get("content") or ""

    def _read_local(self, rel_path):
        base = os.path.abspath(self.repo_root)
        target = os.path.abspath(os.path.join(base, rel_path))
        try:
            if os.path.commonpath([base, target]) != base:
                return "ESCAPE"
        except ValueError:
            return "ESCAPE"
        if not os.path.isfile(target):
            return None
        with open(target, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()

    def read(self, rel_path, ref=None):
        key = ((ref or self.ref) if self.remote else None, rel_path)
        if key in self._cache:
            return self._cache[key]
        if self.remote:
            text = self._read_remote(rel_path, ref)
        else:
            text = self._read_local(rel_path)
        self._cache[key] = text
        return text

    def resolve_path(self, path, md_dir):
        if not path or not (path.startswith("./") or path.startswith("../")):
            return path, False
        base = os.path.abspath(self.repo_root)
        if os.path.isabs(md_dir or ""):
            joined = os.path.abspath(os.path.join(md_dir, path))
            try:
                if os.path.commonpath([base, joined]) != base:
                    return None, True
            except ValueError:
                return None, True
            return os.path.relpath(joined, base).replace(os.sep, "/"), False
        joined = os.path.normpath(os.path.join(md_dir or ".", path)).replace(os.sep, "/")
        if joined.startswith(".."):
            return None, True
        return joined, False

    def describe_source(self):
        if self.remote:
            return "ref=%s (grape git-repo contents --json-out)" % self.ref
        return "repo-root=%s (本地工作区)" % os.path.abspath(self.repo_root)


def extract_refs(markdown_text, md_path=""):
    md_dir = os.path.dirname(md_path) if md_path else ""
    found = []

    def collect(regex, kind):
        for match in regex.finditer(markdown_text):
            path = normalize_path(match.group("path"))
            if not is_path_like(path):
                continue
            groups = match.groupdict()
            end_raw = groups.get("end")
            found.append(
                {
                    "kind": kind,
                    "raw": match.group(0),
                    "path": path,
                    "qual": groups.get("qual"),
                    "ref": groups.get("ref"),
                    "start": int(groups["start"]),
                    "end": int(end_raw) if end_raw else None,
                    "md_dir": md_dir,
                    "span": match.span(),
                }
            )

    collect(RE_COLON, "colon")
    collect(RE_SPACE, "space")
    collect(RE_AT_REF, "at-ref")

    for match in RE_LINK.finditer(markdown_text):
        raw_path = match.group("path").strip()
        end_raw = match.group("end")

        if not is_path_like(raw_path) and not is_external_url(raw_path):
            continue
        found.append(
            {
                "kind": "link",
                "raw": match.group(0),
                "path": raw_path,
                "qual": None,
                "ref": None,
                "start": int(match.group("start")),
                "end": int(end_raw) if end_raw else None,
                "md_dir": md_dir,
                "span": match.span(),
            }
        )


    found.sort(key=lambda item: (item["span"][0], item["span"][1]))
    refs = []
    occupied = []
    for item in found:
        s0, e0 = item["span"]
        if any(s0 >= a and e0 <= b for a, b in occupied):
            continue
        refs.append(item)
        occupied.append((s0, e0))

    bare = []
    for match in RE_BARE.finditer(markdown_text):
        s0, e0 = match.span()
        if any(s0 >= a and e0 <= b for a, b in occupied):
            continue
        bare.append(
            {
                "kind": "bare",
                "raw": match.group(0),
                "path": "",
                "qual": None,
                "start": int(match.group("num")),
                "end": None,
                "md_dir": md_dir,
                "span": (s0, e0),
            }
        )
    return refs, bare


def evaluate(refs, resolver, our_repo, require_ref=False):
    rows = []
    counters = {"Critical": 0, "Required": 0, "Downgrade": 0, "Info": 0, "Unbound": 0}

    def add(row, level):
        counters[level] += 1
        rows.append(row)

    for ref in refs:
        qual = ref.get("qual")
        ref_name = ref.get("ref") or ""

        if qual and qual != our_repo:
            add(
                {
                    "raw": ref["raw"], "path": ref["path"], "line": ref["start"],
                    "total": "-", "level": "Downgrade",
                    "note": "跨仓引用 %s（不在本仓范围，不计缺陷）" % qual,
                },
                "Downgrade",
            )
            continue

        if is_external_url(ref["path"]) or "://" in ref["path"]:
            add(
                {
                    "raw": ref["raw"], "path": ref["path"], "line": ref["start"],
                    "total": "-", "level": "Downgrade",
                    "note": "外部链接（仓库外，不计缺陷）",
                },
                "Downgrade",
            )
            continue

        path = ref["path"]
        if path:
            path, escaped = resolver.resolve_path(path, ref.get("md_dir", ""))
            if escaped:
                add(
                    {
                        "raw": ref["raw"], "path": ref["path"], "line": ref["start"],
                        "total": "-", "level": "Downgrade",
                        "note": "引用落在仓库外（相对路径越出仓根，不计缺陷）",
                    },
                    "Downgrade",
                )
                continue
        if not path:
            add(
                {
                    "raw": ref["raw"], "path": "(无路径)", "line": ref["start"],
                    "total": "-", "level": "Unbound",
                    "note": "裸行号，无被引文件，仅计数",
                },
                "Unbound",
            )
            continue



        candidates = [path]
        if (
            ref.get("kind") == "link"
            and not path.startswith(("./", "../"))
            and not os.path.isabs(path)
        ):
            alt, alt_escaped = resolver.resolve_path("./" + path, ref.get("md_dir", ""))
            if alt and not alt_escaped and alt not in candidates:
                candidates.append(alt)

        content = None
        for candidate in candidates:
            content = resolver.read(candidate, ref_name or None)
            if content is not None:
                path = candidate
                break
        if content == "ESCAPE":
            add(
                {
                    "raw": ref["raw"], "path": path, "line": ref["start"],
                    "total": "-", "level": "Downgrade",
                    "note": "目标路径在仓库外（外部/跨仓，不计缺陷）",
                },
                "Downgrade",
            )
            continue
        display_path = "%s@%s" % (path, ref_name) if ref_name else path
        approx_note = ""
        if ref_name and not resolver.remote:
            approx_note = "（@%s：本地模式按工作区内容近似校验）" % ref_name
        if content is None:
            add(
                {
                    "raw": ref["raw"], "path": display_path, "line": ref["start"],
                    "total": "-", "level": "Required",
                    "note": "悬空引用：目标文件在 %s 不存在%s"
                    % (ref_name or resolver.ref or resolver.repo_root, approx_note),
                },
                "Required",
            )
            continue
        if require_ref and not ref_name:
            add(
                {
                    "raw": ref["raw"], "path": display_path, "line": ref["start"],
                    "total": "-", "level": "Required",
                    "note": "缺 @ref：行号引用必须写作 path@ref#L{n}（硬规）",
                },
                "Required",
            )
            continue

        source_lines = split_lines(content)
        total = count_lines(content)
        check_numbers = [ref["start"]]
        if ref["end"] is not None:
            check_numbers.append(ref["end"])

        bad = [n for n in check_numbers if n <= 0 or n > total]
        if bad and max(bad) > total:
            add(
                {
                    "raw": ref["raw"], "path": display_path,
                    "line": "/".join(str(n) for n in check_numbers),
                    "total": total, "level": "Critical",
                    "note": "越界：%d > 文件实际 %d 行%s" % (max(bad), total, approx_note),
                },
                "Critical",
            )
            continue
        if bad:
            add(
                {
                    "raw": ref["raw"], "path": display_path,
                    "line": "/".join(str(n) for n in check_numbers),
                    "total": total, "level": "Critical",
                    "note": "行号 <= 0（引用非法）%s" % approx_note,
                },
                "Critical",
            )
            continue

        text = source_lines[ref["start"] - 1] if ref["start"] - 1 < len(source_lines) else ""
        text = " ".join(text.strip().split())
        shown = text if len(text) <= LINE_TEXT_MAX else text[: LINE_TEXT_MAX - 1] + "…"
        add(
            {
                "raw": ref["raw"], "path": display_path, "line": str(ref["start"]),
                "total": total, "level": "Info",
                "note": "待核语义 → %s%s" % (shown or "(空行)", approx_note),
            },
            "Info",
        )

    return rows, counters


def escape_cell(text):
    return str(text).replace("|", "\\|")


def render(rows, counters, ref_count, bare_count, source_desc):
    lines = []
    lines.append("### 文档行号引用校验")
    lines.append('行数基准: content.count("\\n") + 无尾换行补 1（禁用 `--raw | wc -l`，#4182 口径）')
    lines.append("被引文件来源: %s" % source_desc)
    lines.append("")
    lines.append("| 引用原文 | 被引路径 | 行号 | 实际行数 | 等级 | 说明 |")
    lines.append("|---|---|---|---|---|---|")
    for row in rows:
        lines.append(
            "| `%s` | %s | %s | %s | %s | %s |"
            % (
                escape_cell(snippet(row["raw"])),
                escape_cell(row["path"] or "-"),
                escape_cell(row["line"]),
                escape_cell(row["total"]),
                escape_cell(row["level"]),
                escape_cell(row["note"]),
            )
        )
    lines.append("")
    lines.append(
        "汇总: 引用 %d 条（另未绑定裸行号 %d 条，仅计数） / Critical %d / Required %d / 降级 %d / 待人工核语义 %d"
        % (
            ref_count,
            bare_count,
            counters["Critical"],
            counters["Required"],
            counters["Downgrade"],
            counters["Info"],
        )
    )
    defects = counters["Critical"] + counters["Required"]
    if defects == 0:
        lines.append("结论: ✅ 全部通过（%d 条引用）" % ref_count)
    else:
        lines.append(
            "结论: ❌ 需修改（Critical %d 条、Required %d 条，须修正后重扫）"
            % (counters["Critical"], counters["Required"])
        )
    return "\n".join(lines)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="校验 Markdown 中的行号引用是否越界/悬空（qa-cli 内置，Issue #4183）",
        epilog="退出码: 0 全部通过 / 1 存在 Critical·Required / 2 输入或环境错误",
    )
    parser.add_argument(
        "--md",
        action="append",
        default=[],
        metavar="FILE.md",
        help="本次改动的 Markdown 文件（可重复；纯文档 PR 传入全部变更文档）",
    )
    parser.add_argument(
        "--repo-root",
        default=DEFAULT_REPO_ROOT,
        help="本地仓库根（本地模式读取被引文件；默认当前目录）",
    )
    parser.add_argument("--repo", default=None, help="owner/repo（远程模式，与 --ref 同用）")
    parser.add_argument("--ref", default=None, help="目标 ref（PR head.sha / 分支；远程模式）")
    parser.add_argument("--grape-bin", default="grape", help="grape CLI 可执行文件（默认 grape）")
    parser.add_argument(
        "--require-ref",
        action="store_true",
        help="强制行号引用带 @ref（缺 ref 的带路径引用判 Required；用于行号引用硬规）",
    )
    return parser.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    if not args.md:
        print("错误: 未提供 --md 目标 Markdown 文件", file=sys.stderr)
        print("示例: python3 check_line_refs.py --repo-root . --md skills/qa/.../x.md", file=sys.stderr)
        return EXIT_ERROR

    if args.ref and not args.repo:
        print("错误: 传入 --ref 时必须同时给出 --repo owner/repo（远程模式）", file=sys.stderr)
        return EXIT_ERROR
    if args.repo and not args.ref:
        print("错误: 传入 --repo 时必须同时给出 --ref（远程模式）", file=sys.stderr)
        return EXIT_ERROR

    resolver = SourceResolver(args.repo_root, args.repo, args.ref, args.grape_bin)

    all_rows = []
    counters = {"Critical": 0, "Required": 0, "Downgrade": 0, "Info": 0, "Unbound": 0}
    ref_count = 0
    bare_count = 0
    try:
        for md_path in args.md:
            if not os.path.isfile(md_path):
                print("错误: --md 文件不存在: %s" % md_path, file=sys.stderr)
                return EXIT_ERROR
            try:
                with open(md_path, "r", encoding="utf-8", errors="replace") as fh:
                    markdown = fh.read()
            except OSError as exc:
                print("错误: 读取 %s 失败: %s" % (md_path, exc), file=sys.stderr)
                return EXIT_ERROR
            refs, bare = extract_refs(mask_ignored_blocks(markdown), md_path)
            ref_count += len(refs)
            bare_count += len(bare)
            rows, sub = evaluate(refs, resolver, args.repo or "", args.require_ref)
            for key in counters:
                counters[key] += sub[key]
            all_rows.extend(rows)
    except EnvError as exc:
        print("环境错误: %s" % exc, file=sys.stderr)
        return EXIT_ERROR

    print(render(all_rows, counters, ref_count, bare_count, resolver.describe_source()))
    return EXIT_DEFECT if (counters["Critical"] + counters["Required"]) > 0 else EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))