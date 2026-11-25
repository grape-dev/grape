#!/usr/bin/env python3
"""测试证据单一来源 CLI（Issue #4419）。

Coding 与 QA 共用同一份证据 JSON：先 collect 生成记录，再分别 render PR / QA 统计段，
用 check 对比两处记录并在不一致时给出提示。

用法：
    # 1) 从 discovery 输出与基线清单生成证据（无基线时省略 --baseline）
    python3 scripts/test_evidence.py collect \
        --discovery /tmp/discovery.txt --baseline /tmp/baseline.txt \
        --commit "$(git rev-parse HEAD)" --log "https://.../run.log" \
        --category "checkout 回归=checkout" --category "订单 / CLI=order|cli" \
        --out /tmp/test-evidence.json

    # 2) 渲染（PR 描述 / QA 报告共用同一记录）
    python3 scripts/test_evidence.py render --evidence /tmp/test-evidence.json --audience pr

    # 3) 对比两处证据（不一致时退出码 1 并打印差异）
    python3 scripts/test_evidence.py check --pr /tmp/pr.json --qa /tmp/qa.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.domains.runtime.engine.test_evidence import (  # noqa: E402
    build_evidence,
    check_consistency,
    record_from_dict,
    record_to_dict,
    render_summary,
)


def _read(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _write(path: str, text: str) -> None:
    if path == "-" or not path:
        print(text)
        return
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text if text.endswith("\n") else text + "\n")


def _parse_categories(values) -> list[dict]:
    out = []
    for raw in values or []:
        if "=" not in raw:
            raise SystemExit(f"--category 需要 NAME=PATTERN 形式，收到: {raw}")
        name, pattern = raw.split("=", 1)
        if not name.strip() or not pattern.strip():
            raise SystemExit(f"--category 名称/正则不能为空: {raw}")
        out.append({"name": name.strip(), "pattern": pattern.strip()})
    return out


def _cmd_collect(args) -> int:
    discovered = _read(args.discovery)
    baseline = _read(args.baseline) if args.baseline else None
    record = build_evidence(
        discovered,
        baseline=baseline,
        commit_sha=args.commit,
        execution_log=args.log,
        source=args.source,
        category_rules=_parse_categories(args.category),
    )
    _write(args.out, json.dumps(record_to_dict(record), ensure_ascii=False, indent=2))
    return 0


def _cmd_render(args) -> int:
    record = record_from_dict(json.loads(_read(args.evidence)))
    counterpart = None
    if args.counterpart:
        counterpart = record_from_dict(json.loads(_read(args.counterpart)))
    print(render_summary(record, audience=args.audience, counterpart=counterpart))
    return 0


def _cmd_check(args) -> int:
    pr = record_from_dict(json.loads(_read(args.pr)))
    qa = record_from_dict(json.loads(_read(args.qa)))
    result = check_consistency(pr, qa)
    if result["consistent"]:
        print("一致：PR 与 QA 证据来自同一记录")
        return 0
    print("不一致：PR 与 QA 证据存在差异")
    for item in result["differences"]:
        print(f"- {item}")
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="测试证据单一来源（Issue #4419）")
    sub = parser.add_subparsers(dest="command", required=True)

    collect = sub.add_parser("collect", help="从 discovery 与基线生成证据 JSON")
    collect.add_argument("--discovery", required=True, help="discovery 输出文件，- 表示 stdin")
    collect.add_argument("--baseline", default="", help="基线测试清单文件（缺省 = 无法确认）")
    collect.add_argument("--commit", default="", help="提交 SHA")
    collect.add_argument("--log", default="", help="执行日志引用/链接")
    collect.add_argument("--source", default="auto",
                         choices=["auto", "unittest", "pytest", "manifest"])
    collect.add_argument("--category", action="append", default=[],
                         help="类别规则 NAME=REGEX，可重复")
    collect.add_argument("--out", default="-", help="输出文件，- 表示 stdout")
    collect.set_defaults(func=_cmd_collect)

    render = sub.add_parser("render", help="从证据 JSON 渲染统计段")
    render.add_argument("--evidence", required=True, help="证据 JSON 文件")
    render.add_argument("--audience", default="pr", choices=["pr", "qa"])
    render.add_argument("--counterpart", default="", help="对比的另一份证据 JSON（可选）")
    render.set_defaults(func=_cmd_render)

    check = sub.add_parser("check", help="校验 PR / QA 证据是否一致")
    check.add_argument("--pr", required=True)
    check.add_argument("--qa", required=True)
    check.set_defaults(func=_cmd_check)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())