import json
import os
from pathlib import Path

_CACHE: dict | None = None

SCHEMA_REL = os.path.join("contracts", "plugin.schema.json")

PLATFORM_ENGINES = ["opencode", "codearts", "hermes", "codex", "dsh", "hwcloud"]
MCP_ENGINES = ["codex"]


def _repo_root_candidates():
    here = Path(__file__).resolve()
    yield here.parents[4]
    yield here.parents[2]
    cwd = Path.cwd()
    yield cwd
    yield cwd.parent


def load_plugin_schema() -> dict:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    for root in _repo_root_candidates():
        path = root / SCHEMA_REL
        if path.is_file():
            with open(path, encoding="utf-8") as f:
                _CACHE = json.load(f)
            return _CACHE
    raise FileNotFoundError(
        f"plugin.schema.json 未找到（查找路径: {SCHEMA_REL}，基点依次为模块目录上两级/当前工作目录及其上级）"
    )
