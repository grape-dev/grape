#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.kernel.prompt_untrusted import (
    DEFAULT_COMMENT_MAX_CHARS,
    DEFAULT_ISSUE_TEXT_MAX_CHARS,
    injection_reasons,
    sanitize_untrusted_issue_text,
)
from src.domains.runtime.agents.policy.guard.prompt_injection import RuleBasedDetector
from src.domains.runtime.agents.policy.types import InputDecision

API = "https://gitcode.com/api/v5"

SCAN_HTTP_TIMEOUT_SECONDS = 60


def _get(url: str, token: str) -> list:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "PRIVATE-TOKEN": token,
        },
    )
    with urllib.request.urlopen(req, timeout=SCAN_HTTP_TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read())


def main() -> int:
    repo = sys.argv[1] if len(sys.argv) > 1 else "grape-dev/grape"
    token = os.environ.get("GITCODE_TOKEN", "")
    if not token:
        print("GITCODE_TOKEN is required", file=sys.stderr)
        return 2
    detector = RuleBasedDetector()
    hits = 0
    issues = 0
    comments = 0
    page = 1
    while True:
        url = f"{API}/repos/{repo}/issues?state=all&per_page=100&page={page}"
        batch = _get(url, token)
        if not batch:
            break
        for item in batch:
            issues += 1
            raw = f"{item.get('title') or ''}\n{item.get('body') or item.get('description') or ''}"
            text = sanitize_untrusted_issue_text(raw, DEFAULT_ISSUE_TEXT_MAX_CHARS)
            if injection_reasons(text) or detector.check(text).decision is InputDecision.DENY:
                hits += 1
                print(f"issue hit: {item.get('number')}")
        if len(batch) < 100:
            break
        page += 1
    page = 1
    while True:
        url = f"{API}/repos/{repo}/issues/comments?per_page=100&page={page}"
        batch = _get(url, token)
        if not batch:
            break
        for item in batch:
            comments += 1
            raw = str(item.get("body") or "")
            text = sanitize_untrusted_issue_text(raw, DEFAULT_COMMENT_MAX_CHARS)
            if injection_reasons(text) or detector.check(text).decision is InputDecision.DENY:
                hits += 1
                print(f"comment hit: {item.get('id')}")
        if len(batch) < 100:
            break
        page += 1
    print(json.dumps({"repo": repo, "issues": issues, "comments": comments, "hits": hits}))
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
