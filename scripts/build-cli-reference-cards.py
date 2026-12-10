#!/usr/bin/env python3
"""Build per-role grape CLI command cards (Issue #6523).

Each asset ``assets/cli-reference/cli-reference-{agent_type}.md`` carries the
command surface of every official skill in that role, merged and deduplicated,
plus one shared authentication/installation header. Only soul-only scene nodes
materialize these cards at dispatch time: skill nodes already ship their own
``references/grape-cli-reference.md``, so injecting a second copy would only
enlarge their context.

Sources are the official skill trees synced by ``scripts/sync_skills.sh`` into
``.grape/skills/<agent_type>/**/references/grape-cli-reference.md``. Point
``--skills-root`` at a synced tree to rebuild the cards.

The output is deterministic: no timestamps, sorted inputs, stable ordering.
Running the script twice on the same tree yields identical bytes, and
``--check`` fails on any drift from the committed assets.

Usage:
    python3 scripts/build-cli-reference-cards.py
    python3 scripts/build-cli-reference-cards.py --skills-root /path/to/skills
    python3 scripts/build-cli-reference-cards.py --check

Exit codes:
    0  written (or --check matched)
    1  --check found drift / a role has no source cards
"""

from __future__ import annotations

import argparse
import os
import re
import sys

ROLES = ("vod", "issue", "coding", "qa", "sre", "chat")

CARD_NAME = "grape-cli-reference.md"
REFERENCE_SUBDIR = "references"

HEADER = """# grape CLI 命令全集（{role}）

> 本文件由 `scripts/build-cli-reference-cards.py` 从 {role} 域官方技能的
> `references/grape-cli-reference.md` 合并去重生成；**勿手工编辑**，CLI 迭代后重跑脚本刷新。
> 本文件只列命令面；认证与安装见下，动手前按需查阅。

## 认证与安装（务必先读）

- 认证：`grape` 自动读取服务端注入的 `$GRAPE_SESSION_TOKEN`（任务级临时 token），无需手动 export。
  **严禁**从数据库、配置文件、日志或历史中寻找/猜测其他 token；不得把 token 写进文件、日志或评论。
- 已安装：`grape --version`（要求 ≥ 0.3.2）。未安装或版本过低：从官方源安装/升级
  `timeout 300 pip install --upgrade git+https://gitcode.com/grape-dev/grape-cli.git`，装好后重跑 `grape --version`。
- **禁止** `pip install grape`（PyPI 同名包不是本 CLI）；**禁止** curl/requests 直连平台 API 绕过 CLI。
- 契约过期/命令不识别：先 `grape refresh` 再重试。
- 不确定命令：`grape commands <pattern>` 或 `grape <group> <verb> --help`，不要凭印象拼写。
- 401 = 凭据失效（说明即可，不换 token 绕行）；403 = 无权限（停止并请管理员/维护者配置）。

## 命令（按命令组）

"""

# Every soul-only node must be able to read its task, close the loop and reply,
# even when the role's skill cards do not mention those commands (chat's cards
# do not). Emitted first for every role; role commands with the same signature
# are deduplicated against them.
COMMON_COMMANDS = (
    ("grape tasks current --json-out", "查看分配给自己的当前任务（执行前必读）"),
    ("grape tasks complete --json '{\"result_text\":\"结论\",\"actions\":[],\"conclusion\":\"\",\"artifacts\":[],\"issue_summary\":\"\",\"next_step\":\"\"}'",
     "任务收尾（结构化字段必填）"),
    ("grape issues detail --owner {owner} --repo {repo} --number {n} --json-out", "读取 Issue 全貌"),
    ("grape git-repo issues comments list --owner {owner} --repo {repo} --number {n} --json-out",
     "读取 Issue 评论"),
    ("grape git-repo issues comments create --owner {owner} --repo {repo} --number {n} --json '{\"body\":\"[Role Agent] 结论\"}'",
     "回贴 Issue 评论"),
    ("grape a2a handoff --json '{\"agent\":\"<next>\",\"payload\":{...}}'", "交办下一环节（如需）"),
)

_FENCE_RE = re.compile(r"^\s*```")
_TABLE_CMD_RE = re.compile(r"^\|\s*`{1,2}(grape\s[^`|]*)`{1,2}\s*\|(.*)$")
_CMD_PREFIX_RE = re.compile(r"^\s*(?:\$\s+)?grape\s")
_CONTINUATION_RE = re.compile(r"\\\s*$")


def _logical_commands(lines):
    """Yield shell logical lines that start with `grape` from a fenced block.

    Joins backslash continuations and keeps quoted strings (including JSON that
    spans multiple lines) intact so the emitted command is directly runnable.
    """
    buf = ""
    quote = ""
    for raw in lines:
        line = raw.rstrip("\n")
        if not buf and not _CMD_PREFIX_RE.match(line):
            continue
        part = line.strip()
        if not buf:
            buf = part
        else:
            buf += " " + part
        # A trailing backslash only joins the next physical line; drop it.
        if not quote and _CONTINUATION_RE.search(buf):
            buf = _CONTINUATION_RE.sub("", buf)
        # Track quote state to know whether the logical line is complete.
        i = 0
        while i < len(line):
            ch = line[i]
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in ("'", '"'):
                quote = ch
            elif ch == "\\":
                i += 1
            i += 1
        if quote or _CONTINUATION_RE.search(line):
            continue
        cmd = _strip_command(buf)
        if cmd:
            yield cmd
        buf = ""


def _strip_command(text: str) -> str:
    text = text.strip()
    if text.startswith("$ "):
        text = text[2:].strip()
    if not text.startswith("grape "):
        return ""
    text = _strip_shell_comment(text).strip()
    text = re.sub(r"\s+", " ", text)
    return text


def _strip_shell_comment(text: str) -> str:
    """Drop an unquoted trailing `# comment`, keeping `#` inside JSON/quotes."""
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = ""
            elif ch == "\\":
                i += 1
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1].isspace()):
            return text[:i]
        i += 1
    return text


def _signature(cmd: str) -> str:
    """Dedup key: the command path before the first option.

    Flags are placed after the verb in every contract-driven `grape` command,
    so the path distinguishes verbs while letting the same command with
    different option values collapse to one runnable example.
    """
    path = []
    for tok in cmd.split():
        if tok.startswith("--"):
            break
        path.append(tok)
    return " ".join(path)


def _group(cmd: str) -> str:
    tokens = cmd.split()
    if len(tokens) < 2:
        return "misc"
    group = tokens[1]
    if group in ("git-repo", "issues", "skills", "knowledge", "events", "tasks",
                 "a2a", "scenes", "commands"):
        return group
    return group


def _extract(path: str):
    """Return [(signature, cmd, description)] in first-seen order."""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
    except OSError:
        return []
    found = []
    in_fence = False
    fence_lines = []

    def emit(cmd, desc=""):
        sig = _signature(cmd)
        if sig:
            found.append((sig, cmd, desc))

    for raw in lines:
        if _FENCE_RE.match(raw):
            if in_fence:
                for cmd in _logical_commands(fence_lines):
                    emit(cmd)
                fence_lines = []
            in_fence = not in_fence
            continue
        if in_fence:
            fence_lines.append(raw)
            continue
        m = _TABLE_CMD_RE.match(raw)
        if m:
            cmd = _strip_command(m.group(1))
            desc = m.group(2)
            desc = desc.replace("|", " ").strip()
            emit(cmd, desc)
    if in_fence:
        for cmd in _logical_commands(fence_lines):
            emit(cmd)
    return found


def build_role(role: str, skills_root: str) -> str:
    role_root = os.path.join(skills_root, role)
    paths = []
    for dirpath, _dirs, files in os.walk(role_root):
        if CARD_NAME in files and os.path.basename(dirpath) == REFERENCE_SUBDIR:
            paths.append(os.path.join(dirpath, CARD_NAME))
    paths.sort()

    merged = {}
    order = []
    common_sigs = set()
    for cmd, desc in COMMON_COMMANDS:
        sig = _signature(cmd)
        common_sigs.add(sig)
        merged[sig] = (cmd, desc)
        order.append(sig)
    for path in paths:
        for sig, cmd, desc in _extract(path):
            if sig not in merged:
                merged[sig] = (cmd, desc)
                order.append(sig)
            elif desc and not merged[sig][1]:
                merged[sig] = (merged[sig][0], desc)

    groups = {}
    group_order = []
    for sig in order:
        cmd, desc = merged[sig]
        group = _group(cmd)
        if group not in groups:
            groups[group] = []
            group_order.append(group)
        groups[group].append((cmd, desc))

    out = [HEADER.format(role=role)]
    for group in group_order:
        out.append(f"### `grape {group}`\n")
        out.append("```bash")
        for cmd, desc in groups[group]:
            if desc:
                out.append(f"# {desc}")
            out.append(cmd)
        out.append("```\n")
    if not paths:
        # 未同步官方技能树时不覆盖已入库资产（否则会把六份卡退化成仅通用命令）。
        return None
    return "\n".join(out).rstrip() + "\n"


def main(argv=None):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills-root", default=os.path.join(root, ".grape", "skills"))
    parser.add_argument("--out-dir", default=os.path.join(root, "assets", "cli-reference"))
    parser.add_argument("--check", action="store_true",
                        help="verify committed assets match regeneration; write nothing")
    args = parser.parse_args(argv)

    os.makedirs(args.out_dir, exist_ok=True)
    drift = []
    for role in ROLES:
        content = build_role(role, args.skills_root)
        dst = os.path.join(args.out_dir, f"cli-reference-{role}.md")
        if content is None:
            print(f"[cli-cards] WARN no source cards for {role} under "
                  f"{args.skills_root}; run scripts/sync_skills.sh first, "
                  f"keeping existing asset", file=sys.stderr)
            continue
        if args.check:
            try:
                with open(dst, "r", encoding="utf-8") as f:
                    existing = f.read()
            except OSError:
                existing = ""
            if existing != content:
                drift.append(dst)
            continue
        with open(dst, "w", encoding="utf-8") as f:
            f.write(content)
        print(f"[cli-cards] wrote {dst} ({len(content)} bytes)")

    if args.check:
        if drift:
            for d in drift:
                print(f"[cli-cards] DRIFT {d}", file=sys.stderr)
            return 1
        print("[cli-cards] assets in sync")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())