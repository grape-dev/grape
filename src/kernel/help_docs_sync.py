from __future__ import annotations

import os
import re
import sys
import tempfile

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HELP_DIR = os.path.join(_REPO_ROOT, "help", "api")

def cli_local_command_to_operation_id(command: str) -> str:
    return command.strip().replace(" ", "_")

KNOWN_LOCAL_CLI_COMMANDS: tuple[str, ...] = (
    "git",
    "refresh",
    "commands",
    "tasks wait",
)

DOC_EXEMPT_PREFIXES: tuple[str, ...] = ("/admin/",)

DOC_EXEMPT: frozenset[tuple[str, str]] = frozenset({
    ("post", "/api/events/{seq}/flow/reset"),
    ("get", "/api/agents/types"),
    ("get", "/api/skills/template"),
    ("post", "/api/repos/{}/{}/webhook/rebuild"),
    ("post", "/api/repos/{}/{}/webhook/secret"),
})


def is_exempt(method: str, path: str, *, _exempt: set | None = None) -> bool:
    if any(path.startswith(_pfx) for _pfx in DOC_EXEMPT_PREFIXES):
        return True
    if _exempt is None:
        _exempt = {(m_.lower(), _normalize(p)) for m_, p in DOC_EXEMPT}
    return (method.lower(), path) in _exempt

_METHOD_HEAD = re.compile(
    r"^#{2,4}\s+((?:GET|POST|PUT|PATCH|DELETE)(?:/(?:GET|POST|PUT|PATCH|DELETE))*)\s+((?:/api|/admin)/[^\s`]+)"
    r"(?:\s+[—\-–]?\s*(.*))?$"
)


def _normalize(path: str) -> str:
    path = path.split("?", 1)[0]
    return re.sub(r"\{[A-Za-z_][A-Za-z0-9_]*\}", "{}", path)


def _iter_help_files() -> list[tuple[str, str]]:
    files = []
    for fname in sorted(os.listdir(_HELP_DIR)):
        if fname.endswith(".md"):
            files.append((os.path.join(_HELP_DIR, fname), fname))
    return files


def load_doc_ops() -> set[tuple[str, str]]:
    ops = set()
    for path, _fname in _iter_help_files():
        text = open(path, encoding="utf-8").read()
        for line in text.splitlines():
            m = _METHOD_HEAD.match(line.strip())
            if not m:
                continue
            for method in m.group(1).split("/"):
                ops.add((method.lower(), _normalize(m.group(2))))
    return ops


def _load_app_schema():
    os.environ.setdefault(
        "DEVOPS_DB_PATH",
        os.path.join(tempfile.gettempdir(), "grape_openapi_helpcheck.db"),
    )
    os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
    sys.path.insert(0, _REPO_ROOT)
    from src.api.openapi import custom_openapi
    from src.api.main import app

    return custom_openapi(app)


def load_contract_ops() -> dict[tuple[str, str], str]:
    schema = _load_app_schema()
    return {
        (m.lower(), _normalize(p)): op.get("operationId", "")
        for p, ops_ in (schema.get("paths") or {}).items()
        for m, op in ops_.items()
    }


def compare():
    contract = load_contract_ops()
    docs = load_doc_ops()
    exempt = {(m_.lower(), _normalize(p)) for m_, p in DOC_EXEMPT}

    missing = sorted(
        (m, p, op_id)
        for (m, p), op_id in contract.items()
        if (m, p) not in docs and not is_exempt(m, p, _exempt=exempt)
    )
    extra = sorted(
        (m, p)
        for m, p in docs
        if (m, p) not in contract and not is_exempt(m, p, _exempt=exempt)
    )
    return missing, extra

_DOCS_OPENAPI_DIR = os.path.join(_REPO_ROOT, "docs", "openapi")

_DOC_SOURCES = (("help/api", _HELP_DIR), ("docs/openapi", _DOCS_OPENAPI_DIR))


def normalize_path(path: str) -> str:
    return _normalize(path)


def _iter_md_files(directory: str) -> list[str]:
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    return [os.path.join(directory, name) for name in names if name.endswith(".md")]


def load_doc_blocks() -> dict[tuple[str, str], dict[str, str]]:
    blocks: dict[tuple[str, str], dict[str, str]] = {}
    heading_re = re.compile(r"^#{2,4}\s+")
    for source, directory in _DOC_SOURCES:
        for path in _iter_md_files(directory):
            text = open(path, encoding="utf-8").read()
            fname = f"{source}/{os.path.basename(path)}"
            current: list[tuple[str, str]] = []
            body_lines: list[str] = []

            def _flush() -> None:
                for method, p in current:
                    blocks.setdefault((method, p), {}).setdefault(
                        fname, "\n".join(body_lines))

            for line in text.splitlines():
                m = _METHOD_HEAD.match(line.strip())
                if m:
                    _flush()
                    current = [(method.lower(), _normalize(m.group(2)))
                               for method in m.group(1).split("/")]
                    body_lines = []
                    continue
                if heading_re.match(line.strip()):
                    _flush()
                    current = []
                    body_lines = []
                    continue
                if current:
                    body_lines.append(line)
            _flush()
    return blocks
