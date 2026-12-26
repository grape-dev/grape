import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.help_docs_sync import (
    KNOWN_LOCAL_CLI_COMMANDS,
    cli_local_command_to_operation_id,
    load_contract_ops,
    _load_app_schema,
)

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
_HELP_DIR = os.path.join(_REPO_ROOT, "help", "api")


def test_local_cli_commands_declared_non_empty():
    assert KNOWN_LOCAL_CLI_COMMANDS, "KNOWN_LOCAL_CLI_COMMANDS 不得为空"
    assert len(set(KNOWN_LOCAL_CLI_COMMANDS)) == len(KNOWN_LOCAL_CLI_COMMANDS)


def test_local_cli_commands_not_in_contract():
    operation_ids = {op_id for op_id in load_contract_ops().values() if op_id}
    leaked = sorted(
        f"`grape {cmd}` (operation_id: {cli_local_command_to_operation_id(cmd)})"
        for cmd in KNOWN_LOCAL_CLI_COMMANDS
        if cli_local_command_to_operation_id(cmd) in operation_ids
    )
    assert not leaked, "本地命令混入契约: " + ", ".join(leaked)


def test_known_local_cli_commands_single_source():
    import re as _re

    scan_roots = ("src", "tests", "scripts")
    defining = sorted(
        os.path.relpath(py, _REPO_ROOT).replace(os.sep, "/")
        for root in scan_roots
        for dirpath, _, files in os.walk(os.path.join(_REPO_ROOT, root))
        if "__pycache__" not in dirpath
        for fn in files if fn.endswith(".py")
        for py in [os.path.join(dirpath, fn)]
        if _re.search(r"^\s*KNOWN_LOCAL_CLI_COMMANDS\s*[:=]", open(py, encoding="utf-8").read(),
                      _re.MULTILINE)
    )
    assert defining == ["src/kernel/help_docs_sync.py"], (
        "KNOWN_LOCAL_CLI_COMMANDS 只允许在 src/kernel/help_docs_sync.py 定义一处"
        "（src/tests/scripts 全仓扫描），实际定义于: "
        + ", ".join(defining))


def test_openapi_info_publishes_local_cli_commands():
    schema = _load_app_schema()
    published = schema.get("info", {}).get("x-grape-local-cli-commands")
    assert published == list(KNOWN_LOCAL_CLI_COMMANDS), (
        f"/openapi.json info 字段与常量漂移: 发布={published!r}, "
        f"常量={list(KNOWN_LOCAL_CLI_COMMANDS)!r}")


def _readme_local_cli_enumeration(readme: str) -> list[str]:
    import re as _re

    commands: list[str] = []
    for line in readme.splitlines():
        if "**CLI 命令映射**" not in line:
            continue
        for seg in _re.findall(r"派生列示本地命令（(.*?)行尾带", line):
            commands += _re.findall(r"`grape ([a-z][a-z0-9 _-]*?)`", seg)
    return commands


def test_readme_declares_local_cli_commands_boundary():
    for readme_path in (os.path.join(_HELP_DIR, "README.md"),
                        os.path.join(_REPO_ROOT, "docs", "openapi", "README.md")):
        with open(readme_path, encoding="utf-8") as f:
            readme = f.read()
        missing = [cmd for cmd in KNOWN_LOCAL_CLI_COMMANDS if f"`grape {cmd}`" not in readme]
        assert not missing, (
            f"{readme_path} 本地命令声明与常量不一致，缺: "
            + ", ".join(f"`grape {c}`" for c in missing))
        listed = _readme_local_cli_enumeration(readme)
        assert listed, (
            f"{readme_path} 「CLI 命令映射」缺「派生列示本地命令（…行尾带 [local]）」"
            "本地命令声明段，反向断言无从比对（口径标记漂移）")
        stale = sorted({cmd for cmd in listed if cmd not in KNOWN_LOCAL_CLI_COMMANDS})
        assert not stale, (
            f"{readme_path} 「CLI 命令映射」列出了 KNOWN_LOCAL_CLI_COMMANDS 之外的"
            "本地命令（陈旧清单未随常量收敛）: "
            + ", ".join(f"`grape {c}`" for c in stale))
        assert "x-grape-local-cli-commands" in readme, \
            f"{readme_path} 缺「本地命令经契约 info 字段派生列示」口径"
