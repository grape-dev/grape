"""Agent child-process environment policy for Issue #4454."""

from __future__ import annotations

import json
import os

from src.kernel.scene_custom_env import (
    CUSTOM_ENV_ALLOW_KEY,
    is_reserved_name,
    is_secret_name,
    is_upper_name,
)

__all__ = [
    "ENGINE_ENV_KEYS",
    "PROXY_ENV_KEYS",
    "RUNTIME_CONTRACT_ENV_KEYS",
    "SAFE_TOKEN_ENV_KEYS",
    "SENSITIVE_KEY_SUFFIXES",
    "STDIN_UTF8_ENV",
    "SYSTEM_ENV_KEYS",
    "TASK_CONTRACT_ENV_KEYS",
    "TASK_CONTRACT_PREFIXES",
    "apply_stdin_utf8",
    "build_agent_env",
    "is_platform_token_env",
]

# 提示词走 stdin 时，父进程固定按 UTF-8 字节写入
# （``executor._run_once_stream`` 里的 ``ctx.prompt.encode("utf-8")``），但子进程的
# ``sys.stdin`` 编码由**它自己的** locale 决定。只要一边 UTF-8、另一边跟 locale 走，
# 非 ASCII 提示词就必然在某个平台上坏掉：Windows 的管道 stdio 是 ANSI 代码页
# （西欧 cp1252 / 简中 cp936），UTF-8 字节会被按 cp1252 逐字节解码，实测
# 「- 第一行结论」变成「- 第䄀€行脂」——不抛异常，直接是坏文本，模型收到的是乱码。
#
# 这两个变量对非 Python 子进程（node / bun 默认就是 UTF-8）无副作用。
STDIN_UTF8_ENV = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

SENSITIVE_KEY_SUFFIXES = (
    "_SECRET",
    "_KEY",
    "_PASSWORD",
    "_TOKEN",
    "_CREDENTIALS",
)

RUNTIME_CONTRACT_ENV_KEYS = (
    "DEVOPS_EVENT_TYPE",
    "ACCOUNT",
    "GRAPE_ISSUE_ID",
    "GRAPE_WORK_BRANCH",
    "REPO_FULL_NAME",
    "REPO_OWNER",
    "REPO_NAME",
)

TASK_CONTRACT_ENV_KEYS = RUNTIME_CONTRACT_ENV_KEYS + (
    "ISSUE_NUMBER",
    "PR_NUMBER",
    "PR_NUMBER_PARSE_FAILED",
    "PR_NUMBER_MISSING",
    "PR_NUMBER_MISSING_REASON",
    "ORG_ISSUE_NUMBER",
    "ORG_ID",
    "GRAPE_ORG_ID",
    "DISPATCH_ID",
    "AGENT_NAME",
    "GRAPE_SCENE_ID",
    "TARGET_SCENE",
    "TARGET_SCENE_ID",
    "GRAPE_LINKED_REPOS",
    "GRAPE_LINKED_WORKTREES",
    "GRAPE_SCENE_REPO_BINDINGS",
    "GRAPE_SCENE_REPO_BINDING_MISMATCH",
    "GRAPE_TASK_RW_DIRS",
    "GRAPE_GIT_DIR",
    "GRAPE_GIT_DIR_MODE",
    "GRAPE_GIT_WRITABLE",
    "GRAPE_GIT_READONLY",
    "GRAPE_GIT_READONLY_REASON",
    "GRAPE_GIT_READONLY_REASON_CODE",
    "GRAPE_GIT_STASH_DISABLED",
    "GRAPE_GIT_STASH_DISABLED_REASON",
    "GRAPE_GIT_STASH_REF",
    "GRAPE_GIT_STASH_SCOPE",
    "GRAPE_GIT_PRESET_RELOCATE_ERROR",
    "GRAPE_GIT_PRESET_RELOCATE_FAILED",
    "GRAPE_GIT_WORKSPACE_CONFLICT",
    "GRAPE_GIT_WORKSPACE_CONFLICT_REASON",
    "GRAPE_GIT_WORKSPACE_ERROR_CODE",
    "GRAPE_GIT_WORKSPACE_MISSING",
    "GRAPE_GIT_WORKSPACE_MISSING_REASON",
    "GRAPE_WORKSPACE_STRICT",
    "GRAPE_SERVER_URL",
    "GRAPE_VCS_BASE_URL",
    "GRAPE_ISSUE_BASE_URL",
    "GRAPE_A2A_BASE_URL",
    "GRAPE_GATEWAY_BASE_URL",
    "GRAPE_BASE_URL_SOURCES",
    "RUNTIME_SERVER_URL",
    "GRAPE_SESSION_TOKEN",
    "GRAPE_AUTH_FILE",
    "GRAPE_AUTH_READY",
    "GRAPE_CLI_MODE",
    "GRAPE_BOUND_SKILL",
    "GRAPE_ENGINE_NAME",
    "GRAPE_TASK_ID",
    "GRAPE_TASK_SESSION",
    "GRAPE_TASK_ENV_FILE",
    "GRAPE_TASK_CWD",
    "GRAPE_TASK_TIMEOUT",
    "GRAPE_TASK_LOG_DIR",
    "GRAPE_SESSION_TMPDIR_FALLBACK",
    "GRAPE_SESSION_TMPDIR_SCOPE",
    "GRAPE_SESSION_TMPDIR_WORKSPACE",
    "GRAPE_TASK_TMPDIR_ORIGINAL",
    "GRAPE_TASK_TMPDIR_MSYS",
    "GRAPE_SESSION_DIR_MSYS",
    "GRAPE_SESSION_TMP_KEY",
    "GRAPE_LINKED_REPO_TOKENS",
    "GRAPE_LLM_BROKER_ENABLED",
    "GRAPE_PYTHON",
    "GRAPE_PYTHON_UNAVAILABLE",
    "GRAPE_SANDBOX_MODE",
    "GRAPE_SKILL_ORIGIN",
    "GRAPE_SOUL_NODE",
    "GRAPE_SOUL_HASH",
    "GRAPE_DELIVERY_SHA",
    "GRAPE_TARGET_BASE_REF",
    "GRAPE_TARGET_BASE_SHA",
    "GRAPE_TARGET_BASE_SHA_ERROR",
    "GRAPE_TARGET_BASE_SHA_SOURCE",
    "GRAPE_PR_HEAD_ALIGNED",
    "GRAPE_PR_HEAD_HINT",
    "GRAPE_PR_HEAD_REF",
    "GRAPE_PR_HEAD_SHA",
    "GRAPE_REVIEW_HEAD_REF",
    "GRAPE_REVIEW_HEAD_SHA",
    "GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT",
    "GRAPE_REVIEW_HEAD_SHA_SOURCE",
    "GRAPE_BASELINE_CONFLICT",
    "GRAPE_BASELINE_PRIORITY",
    "GRAPE_BASELINE_REASON",
    "GRAPE_BASELINE_RESOLVED_REF",
    "GRAPE_BASELINE_SOURCE",
    "GRAPE_BASELINE_UNKNOWN",
    "GRAPE_BASELINE_VALUES",
    "GRAPE_WORK_BRANCH_SOURCE",
    "GRAPE_WORK_BRANCH_SOURCE_SCENE_ID",
    "GRAPE_WORK_BRANCH_DECLARED",
    "GRAPE_WORK_BRANCH_INJECTED",
    "GRAPE_WORK_BRANCH_BLOCKED",
    "GRAPE_WORK_BRANCH_MISSING",
    "GRAPE_WORK_BRANCH_EXEMPT",
    "GRAPE_WORK_BRANCH_PAYLOAD",
    "GRAPE_WORK_BRANCH_RESOLVE_FAILED",
    "WORK_BRANCH",
    "VCS_API_BASE",
    "VCS_NAME",
    "DEVOPS_SKILLS_DIR",
    "TASK_TMPDIR",
    "SESSION_DIR",
    "BOT_USERNAME",
    "BOT_EMAIL",
    "USER_ID",
    "CONVERSATION_ID",
    "GIT_COMMIT_USERNAME",
    "GIT_COMMIT_EMAIL",
    "RUNTIME_TASK_TIMEOUT",
    "RUNTIME_TIMEOUT_TIER",
    "RUNTIME_TOOL_SILENT_TIMEOUT",
    "RUNTIME_HEARTBEAT_INTERVAL",
    "RUNTIME_STALE_WINDOW",
    "RUNTIME_QA_NODE_ACTION",
    "AGENT_SILENT_WINDOW",
    "AGENT_SILENT_LIMIT",
    "AGENT_SILENT_EXTEND_CAP",
)

TASK_CONTRACT_PREFIXES = ("REPO_",)

SYSTEM_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "NO_COLOR",
    "TZ",
    "TMPDIR",
    "TMP",
    "TEMP",
    "HOSTNAME",
    "SHELL",
    "USER",
    "LOGNAME",
    "PWD",
    "PYTHONUNBUFFERED",
    "PYTHONIOENCODING",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONPATH",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "CURL_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "BUN_INSTALL",
    "VIRTUAL_ENV",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "XDG_STATE_HOME",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "SYSTEMDRIVE",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "COMPUTERNAME",
)

ENGINE_ENV_KEYS = (
    "BUN_RUNTIME_TRANSPILER_CACHE_PATH",
    "JSC_diskCachePath",
    "SCENARIO",
    "KERNEL_DATA_DIR",
    "KERNEL_CONFIG_DIR",
    "OPENCODE_CONFIG",
    "OPENCODE_CONFIG_FILE",
    "OPENCODE_MODE",
    "PLUGIN_ENV",
    "OPENCODE_CHANNEL",
    "OPENCODE_DISABLE_MODELS_FETCH",
    "OPENCODE_DISABLE_AUTOUPDATE",
    "OPENCODE_ALWAYS_NOTIFY_UPDATE",
    "NODE_TLS_REJECT_UNAUTHORIZED",
    "CUSTOM_PROVIDER_KEYS",
    "HERMES_HOME",
    "HERMES_YOLO_MODE",
    "HERMES_DISABLE_LAZY_INSTALLS",
    "HERMES_TOOL_PROGRESS_MODE",
    "HERMES_SILENT_TIMEOUT",
    "HERMES_INIT_TIMEOUT",
    "HERMES_INIT_RETRIES",
)

PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "GRPC_PROXY",
    "grpc_proxy",
    "BUN_HTTP_PROXY",
)

SAFE_TOKEN_ENV_KEYS = (
    "GRAPE_API_KEY",
    "GRAPE_SESSION_TOKEN",
    "GRAPE_PROXY_TOKEN",
    "GRAPE_SESSION_TMP_KEY",
    "GRAPE_LINKED_REPO_TOKENS",
    "REPO_KEY",
    "BOT_TOKEN",
    "HERMES_API_KEY",
    "HERMES_CUSTOM_OPENGW_CLOUDDEVELOPER_CLUB_API_KEY",
    "OPENCODE_API_KEY",
    "CODEARTS_API_KEY",
    "CODEARTS_SERVER_PASSWORD",
    "CODEARTS_CLI_AK",
    "CODEARTS_CLI_SK",
    "HUAWEICLOUD_SDK_AK",
    "HUAWEICLOUD_SDK_SK",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "DASHSCOPE_API_KEY",
    "ANTHROPIC_API_KEY",
    "DEEPSEEK_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "QWEN_API_KEY",
    "OPENROUTER_API_KEY",
)

_STATIC_ALLOWED_KEYS = frozenset(
    TASK_CONTRACT_ENV_KEYS
    + SYSTEM_ENV_KEYS
    + ENGINE_ENV_KEYS
    + PROXY_ENV_KEYS
    + SAFE_TOKEN_ENV_KEYS
)
_SAFE_TOKEN_KEYSET = frozenset(SAFE_TOKEN_ENV_KEYS + ("CUSTOM_PROVIDER_KEYS",))
_SENSITIVE_NAME_SUFFIXES = ("_CREDENTIAL", "_TOKENS", "_KEYS")


def is_platform_token_env(name: str) -> bool:
    normalized = str(name or "").upper()
    return normalized.startswith(("BOT_", "USER_")) and normalized.endswith("_TOKEN")


def _matches_static_whitelist(name: str) -> bool:
    if name in _STATIC_ALLOWED_KEYS:
        return True
    return any(name.startswith(prefix) for prefix in TASK_CONTRACT_PREFIXES)


def _custom_allow_names(proc_env: dict) -> dict:
    raw = proc_env.get(CUSTOM_ENV_ALLOW_KEY)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}
    if isinstance(parsed, dict):
        candidates = parsed.items()
    elif isinstance(parsed, list):
        candidates = ((name, None) for name in parsed)
    else:
        return {}
    names = {}
    for candidate, expected in candidates:
        name = str(candidate or "")
        if name and is_upper_name(name) and not is_reserved_name(name):
            names[name] = expected
    return names


def _is_platform_injected(name: str, value: str, host_env: dict) -> bool:
    if name not in host_env:
        return True
    return str(host_env[name]) != str(value)


def _suffix_exempt(name: str) -> bool:
    upper = name.upper()
    if upper in _SAFE_TOKEN_KEYSET:
        return True
    if is_platform_token_env(name):
        return True
    return upper.endswith("_API_KEY")


def _is_sensitive_name(name: str) -> bool:
    if is_secret_name(name):
        return True
    return str(name or "").upper().endswith(_SENSITIVE_NAME_SUFFIXES)


def build_agent_env(proc_env: dict | None, *, host_env: dict | None = None) -> dict:
    if not proc_env:
        return {}
    if host_env is None:
        host_env = os.environ
    custom_allowed = _custom_allow_names(proc_env)
    out: dict = {}
    for raw_name, value in proc_env.items():
        name = str(raw_name)
        if name == CUSTOM_ENV_ALLOW_KEY:
            continue
        if name in custom_allowed and _is_platform_injected(name, value, host_env):
            expected = custom_allowed[name]
            if expected is None or str(expected) == str(value):
                out[name] = value
                continue
        if not (_matches_static_whitelist(name)
                or _is_platform_injected(name, value, host_env)):
            continue
        if _is_sensitive_name(name) and not _suffix_exempt(name):
            continue
        out[name] = value
    return out


def _is_utf8_stdio_encoding(value: str) -> bool:
    """``PYTHONIOENCODING`` 的编码部分是不是 UTF-8（``utf-8`` / ``utf-8:surrogateescape``）。"""
    enc = str(value or "").split(":", 1)[0].strip().lower()
    return enc.replace("_", "").replace("-", "") == "utf8"


def apply_stdin_utf8(env: dict, *, prompt_via_stdin: bool) -> dict:
    """提示词走 stdin 时，把子进程的 stdio 编码显式钉成 UTF-8。

    父进程写的是 ``prompt.encode("utf-8")`` 的**字节**，子进程怎么解这段字节取决于
    它自己的 locale —— 这一对约定必须两边都写死，否则非 ASCII 提示词在 ANSI 代码页
    的平台上会被解成乱码（见 ``STDIN_UTF8_ENV`` 的注释里的实测结果）。乱码不会报错，
    只会让模型收到一段坏的指令，排查成本极高。

    冲突处理：显式指定的 **UTF-8** 变体（如 ``utf-8:surrogateescape``）保留调用方的
    选择；显式指定的非 UTF-8 编码（如继承来的 ``cp1252``）必须让位——这不是偏好，
    是会把提示词写坏的错误配置。
    """
    if not prompt_via_stdin:
        return env
    if not _is_utf8_stdio_encoding(env.get("PYTHONIOENCODING", "")):
        env["PYTHONIOENCODING"] = STDIN_UTF8_ENV["PYTHONIOENCODING"]
    env.setdefault("PYTHONUTF8", STDIN_UTF8_ENV["PYTHONUTF8"])
    return env
