#!/usr/bin/env python3

import argparse
import json
import re
import sys

GATE_MARKER_RE = re.compile(r"<!--\s*spec-gate:report\s*-->")
GATE_FIRSTLINE_RE = re.compile(
    r"^\[[^\]]+\]\s*(?:规范门验收结论|规范门禁|质量门禁报告|质量门禁|门禁报告)"
)
CONCL_LINE_RE = re.compile(r"判定|结论|verdict", re.I)


VERDICT_LABELS = (
    ("不通过", re.compile(r"不通过(?![项率数])")),
    ("可合入", re.compile(r"可合入")),
    ("BLOCKED", re.compile(r"(?<![A-Za-z])BLOCKED(?![A-Za-z])")),
    ("REJECT", re.compile(r"(?<![A-Za-z])REJECT(?![A-Za-z])")),
    ("PASS", re.compile(r"(?<![A-Za-z])PASS(?![A-Za-z])")),
    ("通过", re.compile(r"通过(?![项率数])")),
)

VERDICT_FALLBACK_ORDER = ("不通过", "BLOCKED", "REJECT", "可合入", "PASS", "通过")


HEAD_RE = re.compile(
    r"(?:被审\s*\*{0,2}\s*head\*{0,2}|(?<![\w-])head)"
    r"\s*\*{0,2}\s*[:=：]?\s*\*{0,2}\s*`?([0-9a-f]{7,40})",
    re.I,
)


class EnvelopeError(ValueError):
    pass


def _items(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("comments", "data", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                for inner in ("comments", "items", "data"):
                    nested = value.get(inner)
                    if isinstance(nested, list):
                        return nested
        if not payload:
            return []
        raise EnvelopeError("unrecognized comments envelope")
    raise EnvelopeError("comments payload must be list or object")


def _is_gate_comment(body):
    if GATE_MARKER_RE.search(body):
        return True
    first = ""
    for line in body.splitlines():
        if line.strip():
            first = line.strip()
            break
    return bool(GATE_FIRSTLINE_RE.search(first))


def _line_verdict(line):
    best = None
    for word, pattern in VERDICT_LABELS:
        match = pattern.search(line)
        if not match:
            continue
        candidate = (match.start(), -len(word), word)
        if best is None or candidate < best:
            best = candidate
    return best[2] if best else ""


def _verdict(body):
    for line in body.splitlines():
        if not CONCL_LINE_RE.search(line):
            continue
        word = _line_verdict(line)
        if word:
            return word
    found = set()
    for line in body.splitlines():
        word = _line_verdict(line)
        if word:
            found.add(word)
    for word in VERDICT_FALLBACK_ORDER:
        if word in found:
            return word
    return ""


def evaluate(payload, head):
    hits, stale = [], []
    for comment in sorted(_items(payload), key=lambda c: str(c.get("created_at") or "")):
        body = str(comment.get("body") or "")
        if "[Issue Agent]" in body or not _is_gate_comment(body):
            continue
        shas = HEAD_RE.findall(body)
        if not shas:
            continue
        verdict = _verdict(body)
        if not verdict:
            continue
        record = (str(comment.get("id")), verdict)
        if any(head.startswith(sha) for sha in shas):
            hits.append(record)
        else:
            stale.append(record)
    if hits:
        return "gate-comment(%s,%s)" % hits[-1]
    if stale:
        return "gate-comment-stale(%s)" % stale[-1][0]
    return ""


def main(argv=None):
    parser = argparse.ArgumentParser(description="qa-cli gate-comment evidence parser")
    parser.add_argument("--head", required=True, help="当前 PR head.sha")
    parser.add_argument("--comments", required=True, help="pulls comments list --json-out 落盘文件")
    args = parser.parse_args(argv)
    try:
        with open(args.comments, encoding="utf-8") as handle:
            payload = json.load(handle)
        result = evaluate(payload, args.head)
    except OSError as exc:
        print(f"gate-comment-error: cannot read {args.comments}: {exc}", file=sys.stderr)
        print("gate-comment-error")
        return 2
    except json.JSONDecodeError as exc:
        print(f"gate-comment-error: invalid json in {args.comments}: {exc}", file=sys.stderr)
        print("gate-comment-error")
        return 2
    except EnvelopeError as exc:
        print(f"gate-comment-error: bad comments envelope in {args.comments}: {exc}", file=sys.stderr)
        print("gate-comment-error")
        return 2
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())