"""Gitee OAuth scope 必须覆盖仓库托管所需权限。"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "configs" / "oauth-providers.json"

REQUIRED = {"user_info", "projects", "pull_requests", "issues", "notes", "hooks"}


def test_gitee_scope_covers_hosting():
    data = json.loads(CONFIG.read_text(encoding="utf-8"))
    scope = data["gitee"]["scope"]
    granted = {s for s in scope.split() if s}
    assert REQUIRED <= granted, f"Gitee scope 缺: {sorted(REQUIRED - granted)}"