#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修复差分 / 判别力 / 根因路径回读（D1–D3）。

用法:
    check_differential.py [--base DIR] [--head DIR] [--cmd CMD]
                          [--base-sha SHA] [--head-sha SHA] [--timeout 600]
                          [--claim KW]... [--claim-path PATH]...
                          [--case FILE] [--package ZIP] [--selftest] [--json]

退出码:
    0  discriminative（base 失败、head 通过）/ claim 命中 / 包体自检通过
    3  non_discriminative（含判别力失败）/ 包体自检失败
    5  claim_unresolved（head 树命中 0）
    6  deferred（超时、无法执行、目录缺失）
    2  usage error

约束: 仅 Python 标准库；无网络；不做 git 操作（工作树由调用方准备）。
单次运行上限由 --timeout 控制（默认 600 秒）。
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile

EXIT_DISCRIMINATIVE = 0
EXIT_NON_DISCRIMINATIVE = 3
EXIT_CLAIM_UNRESOLVED = 5
EXIT_DEFERRED = 6
EXIT_USAGE = 2

TEXT_EXTS = {
    ".py", ".md", ".json", ".txt", ".yml", ".yaml", ".toml", ".cfg",
    ".ini", ".sh", ".js", ".ts", ".go", ".rb", ".java", ".c", ".h",
    ".rst", ".html", ".xml", ".csv",
}
SKIP_DIRS = {".git", "__pycache__", ".mypy_cache", ".pytest_cache", "node_modules"}


def emit(payload, as_json):
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return
    print("[check_differential] result=%s" % payload.get("result"))
    for key in ("base_sha", "head_sha", "cmd", "base_exit", "head_exit",
                "observation_equal", "observation_sha", "elapsed_ms"):
        if key in payload:
            print("  %s=%s" % (key, payload[key]))
    claim = payload.get("claim")
    if claim is not None:
        print("  claim_hits=%s" % claim.get("hits"))
        for ev in claim.get("evidence") or []:
            print("  claim_evidence=%s" % ev)
    for note in payload.get("notes") or []:
        print("  note=%s" % note)


def normalize(text):
    lines = [line.rstrip() for line in (text or "").splitlines()]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run_in_tree(dir_path, cmd, timeout):
    """返回 (exit_code, observation_text, elapsed_ms, deferred_reason)。"""
    if not dir_path or not os.path.isdir(dir_path):
        return None, "", 0, "目录不存在: %s" % dir_path
    if not cmd:
        return None, "", 0, "缺少 --cmd"
    import time
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, shell=True, cwd=dir_path, capture_output=True, text=True,
            timeout=timeout,
        )
        elapsed = int((time.monotonic() - started) * 1000)
        observation = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode in (126, 127):
            return proc.returncode, observation, elapsed, "命令无法执行(exit=%d)" % proc.returncode
        return proc.returncode, observation, elapsed, None
    except subprocess.TimeoutExpired:
        elapsed = int((time.monotonic() - started) * 1000)
        return None, "", elapsed, "超时(>%ss)" % timeout
    except OSError as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        return None, "", elapsed, "无法执行: %s" % exc


def iter_text_files(root):
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            ext = os.path.splitext(name)[1].lower()
            if ext not in TEXT_EXTS:
                continue
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root)
            yield full, rel


def claim_readback(head_dir, keywords, path_filters):
    """在 head 树上做关键词 + 路径命中回读，返回 claim 证据对象。"""
    hits = 0
    evidence = []
    scanned = 0
    keywords = [k for k in keywords if k]
    path_filters = [p for p in path_filters if p]
    for full, rel in iter_text_files(head_dir):
        if path_filters:
            rel_norm = rel.replace(os.sep, "/")
            if not any(f.replace(os.sep, "/") in rel_norm for f in path_filters):
                continue
        try:
            with open(full, encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError:
            continue
        scanned += 1
        if not keywords:
            hits += 1
            evidence.append("%s:1" % rel)
            continue
        for lineno, line in enumerate(content.splitlines(), 1):
            lowered = line.lower()
            for kw in keywords:
                if kw.lower() in lowered:
                    hits += 1
                    evidence.append("%s:%d" % (rel, lineno))
    return {
        "keywords": keywords,
        "paths": path_filters,
        "hits": hits,
        "scanned_files": scanned,
        "evidence": evidence[:50],
    }


def load_case(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def check_package(package_path):
    """C5 包体自检：zip 顶层目录 = proj-qa，含差分脚本且 SKILL.md 带 D1/D2 与差分步。"""
    result = {"result": "package_invalid", "package": package_path, "notes": []}
    if not os.path.isfile(package_path):
        result["notes"].append("包不存在: %s" % package_path)
        return result, EXIT_DEFERRED
    try:
        with zipfile.ZipFile(package_path) as zf:
            names = zf.namelist()
            has_script = any(
                n.endswith("scripts/check_differential.py") for n in names)
            skill_md = None
            for name in names:
                if name.endswith("SKILL.md"):
                    skill_md = zf.read(name).decode("utf-8", "replace")
                    break
    except (OSError, zipfile.BadZipFile) as exc:
        result["notes"].append("无法读取 zip: %s" % exc)
        return result, EXIT_DEFERRED
    result["has_script"] = has_script
    result["has_version_018"] = bool(skill_md and "version: 0.1.8" in skill_md)
    result["has_d1"] = bool(skill_md and "D1" in skill_md)
    result["has_d2"] = bool(skill_md and "D2" in skill_md)
    result["has_differential_step"] = bool(skill_md and "差分" in skill_md)
    ok = all(result[k] for k in (
        "has_script", "has_version_018", "has_d1", "has_d2",
        "has_differential_step"))
    if ok:
        result["result"] = "package_ok"
        return result, EXIT_DISCRIMINATIVE
    result["notes"].append("包体缺少差分脚本 / 版本 0.1.8 / D1 / D2 / 差分步")
    return result, EXIT_NON_DISCRIMINATIVE


def portable_cmd(cmd):
    """fixture 里的 `python3 …` 按当前解释器执行。

    Windows 的 `python3` 常是应用商店占位程序（执行返回 9009），
    所以这里不探测 PATH，直接用 sys.executable，保证自测在任何主机可跑。
    """
    if not isinstance(cmd, str) or not cmd.startswith("python3"):
        return cmd
    return re.sub(r"^python3\b", lambda m: sys.executable, cmd)


def run_fixture(fixture_path):
    """自测：按 fixture 的 dirs 构造临时树并执行差分/回读。"""
    case = load_case(fixture_path)
    with tempfile.TemporaryDirectory(prefix="diff-fixture-") as tmp:
        dirs = {}
        for side in ("base", "head"):
            spec = (case.get("dirs") or {}).get(side) or {}
            tree = os.path.join(tmp, side)
            os.makedirs(tree, exist_ok=True)
            for rel, content in (spec.get("files") or {}).items():
                full = os.path.join(tree, rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as fh:
                    fh.write(content)
            dirs[side] = tree
        return evaluate(
            base_dir=dirs["base"],
            head_dir=dirs["head"],
            cmd=portable_cmd(case.get("cmd")),
            timeout=case.get("timeout", 60),
            keywords=case.get("claim") or [],
            path_filters=case.get("claim_path") or [],
            base_sha=case.get("base_sha", ""),
            head_sha=case.get("head_sha", ""),
            expect=case.get("expect"),
        )


def evaluate(base_dir, head_dir, cmd, timeout, keywords, path_filters,
             base_sha, head_sha, expect=None):
    payload = {
        "schema": "differential/v1",
        "base_sha": base_sha or "",
        "head_sha": head_sha or "",
        "cmd": cmd or "",
        "result": "deferred",
    }
    deferred_reason = None
    if cmd and head_dir:
        base_exit, base_obs, base_ms, base_def = run_in_tree(base_dir, cmd, timeout) if base_dir else (None, "", 0, "缺少 --base")
        head_exit, head_obs, head_ms, head_def = run_in_tree(head_dir, cmd, timeout)
        base_norm = normalize(base_obs)
        head_norm = normalize(head_obs)
        payload.update({
            "base_exit": base_exit,
            "head_exit": head_exit,
            "observation_equal": base_norm == head_norm,
            "observation_sha": sha256_text(head_norm),
            "base_observation_sha": sha256_text(base_norm),
            "elapsed_ms": (base_ms or 0) + (head_ms or 0),
        })
        if base_def or head_def:
            deferred_reason = base_def or head_def
        elif base_exit is not None and head_exit is not None:
            if base_exit != 0 and head_exit == 0:
                payload["result"] = "discriminative"
            else:
                payload["result"] = "non_discriminative"
    elif cmd and not head_dir:
        deferred_reason = "缺少 --head"

    claim = None
    if keywords or path_filters:
        if not head_dir or not os.path.isdir(head_dir):
            deferred_reason = deferred_reason or "claim 回读需要 --head 目录"
        else:
            claim = claim_readback(head_dir, keywords, path_filters)
            payload["claim"] = claim

    if deferred_reason:
        payload["result"] = "deferred"
        payload.setdefault("notes", []).append(deferred_reason)
        code = EXIT_DEFERRED
    elif claim is not None and claim["hits"] == 0:
        payload["result"] = "claim_unresolved"
        code = EXIT_CLAIM_UNRESOLVED
    elif claim is not None and not cmd:
        payload["result"] = "claim_resolved"
        code = EXIT_DISCRIMINATIVE
    elif payload.get("result") == "discriminative":
        code = EXIT_DISCRIMINATIVE
    elif payload.get("result") == "non_discriminative":
        code = EXIT_NON_DISCRIMINATIVE
    else:
        payload["result"] = "deferred"
        payload.setdefault("notes", []).append("缺少可执行模式")
        code = EXIT_DEFERRED

    if expect:
        payload["expect"] = expect
        expected_exit = expect.get("exit")
        if expected_exit is not None:
            payload["expect_match"] = (code == expected_exit)
            if code != expected_exit:
                payload.setdefault("notes", []).append(
                    "实际退出 %d 与 fixture 期望 %d 不一致" % (code, expected_exit))
    return payload, code


def main(argv=None):
    parser = argparse.ArgumentParser(description="修复差分 / 判别力 / 根因路径回读")
    parser.add_argument("--base", default="", help="base 工作树目录")
    parser.add_argument("--head", default="", help="head 工作树目录")
    parser.add_argument("--cmd", default="", help="在 base/head 各跑一次的仓内 checker 命令")
    parser.add_argument("--base-sha", default="", help="base sha（回显用，不做 git 操作）")
    parser.add_argument("--head-sha", default="", help="head sha（回显用，不做 git 操作）")
    parser.add_argument("--timeout", type=int, default=600, help="单次运行超时秒数")
    parser.add_argument("--claim", action="append", default=[], help="修复声称关键词，可重复")
    parser.add_argument("--claim-path", action="append", default=[], help="路径过滤片段，可重复")
    parser.add_argument("--case", default="", help="case fixture JSON")
    parser.add_argument("--package", default="", help="技能包 zip 自检")
    parser.add_argument("--selftest", action="store_true", help="跑内置三态 fixtures")
    parser.add_argument("--json", action="store_true", help="输出机读 JSON")
    args = parser.parse_args(argv)

    if args.package:
        result, code = check_package(args.package)
        emit(result, args.json)
        return code

    if args.selftest:
        fixture_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "tests",
            "fixtures", "diff")
        names = ("discriminative", "non_discriminative", "claim_unresolved")
        failures = 0
        for name in names:
            path = os.path.join(fixture_dir, name + ".json")
            payload, code = run_fixture(path)
            emit(payload, args.json)
            if not payload.get("expect_match", True):
                failures += 1
        return EXIT_DISCRIMINATIVE if failures == 0 else EXIT_NON_DISCRIMINATIVE

    case = {}
    if args.case:
        try:
            case = load_case(args.case)
        except (OSError, ValueError) as exc:
            print("[check_differential] usage error: 无法读取 case: %s" % exc)
            return EXIT_USAGE

    cmd = args.cmd or case.get("cmd", "")
    keywords = list(args.claim) or list(case.get("claim") or [])
    path_filters = list(args.claim_path) or list(case.get("claim_path") or [])
    base_sha = args.base_sha or case.get("base_sha", "")
    head_sha = args.head_sha or case.get("head_sha", "")
    timeout = args.timeout if args.timeout != 600 else case.get("timeout", 600)

    if not any((args.base, args.head, cmd, keywords, path_filters)):
        print("[check_differential] usage error: 至少需要 --base/--head/--cmd/--claim/--case 之一")
        return EXIT_USAGE

    payload, code = evaluate(
        base_dir=args.base,
        head_dir=args.head,
        cmd=cmd,
        timeout=timeout,
        keywords=keywords,
        path_filters=path_filters,
        base_sha=base_sha,
        head_sha=head_sha,
        expect=case.get("expect"),
    )
    emit(payload, args.json)
    return code


if __name__ == "__main__":
    sys.exit(main())