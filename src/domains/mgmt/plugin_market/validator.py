from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass, field
from urllib.parse import urlparse

from src.domains.mgmt.plugin_market.schema import load_plugin_schema
from src.kernel.endpoint_guard import PinnedHTTPSConnection, default_ssl_context

CHECK_SCHEMA = "schema"
SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"
PLUGIN_VALIDATOR_UNAVAILABLE = "PLUGIN_VALIDATOR_UNAVAILABLE"


class SchemaDependencyUnavailable(RuntimeError):

    error_code = PLUGIN_VALIDATOR_UNAVAILABLE

    def __init__(self, package: str, reason: str):
        self.package = package
        self.reason = reason
        super().__init__(f"插件校验依赖缺失: {package}（{reason}）")

    def as_detail(self) -> dict:
        return {
            "error_code": self.error_code,
            "missing_package": self.package,
            "message": f"插件校验依赖缺失，暂时无法完成校验：{self.package}",
            "hint": f"在 mgmt 运行时环境安装 {self.package} 后重试",
        }


@dataclass
class ValidationError:

    check: str
    code: str
    path: str
    reason: str
    hint: str
    severity: str = SEVERITY_ERROR

    def as_dict(self) -> dict:
        return {
            "check": self.check,
            "code": self.code,
            "path": self.path,
            "reason": self.reason,
            "hint": self.hint,
            "severity": self.severity,
        }


def _friendly_path(json_path: str) -> str:
    if not json_path or json_path == "$":
        return "(root)"
    p = json_path
    if p.startswith("$"):
        p = p[1:]
    if p.startswith("."):
        p = p[1:]
    return p or "(root)"


_HINTS = (
    ("is a required property", "补充该必填字段"),
    ("is not one of", "取值需为 schema 枚举内的合法值"),
    ("is not one of the allowed values", "取值需为 schema 枚举内的合法值"),
    ("was expected", "取值需满足 schema 约束（const）"),
    ("should not be valid under", "该取值与当前 transport 的约束冲突，请按 schema 调整"),
    ("does not match", "格式不满足 schema pattern 要求"),
    ("Additional properties are not allowed", "移除该未知字段（清单 schema 禁止未声明字段）"),
    ("is not of type", "修正字段类型"),
    ("is not valid under any of the given schemas", "该字段未满足任一分支约束，详见 contracts/plugin.schema.json"),
    ("is too short", "数组/字符串长度不满足要求"),
    ("is too long", "数组/字符串长度超出上限"),
    ("is not unique", "数组元素必须唯一"),
)


def _hint_for(message: str) -> str:
    for key, hint in _HINTS:
        if key in message:
            return hint
    return "对照 contracts/plugin.schema.json 修正该字段"


def _raw_schema_errors(manifest: dict) -> list[ValidationError]:
    import re

    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:
        raise SchemaDependencyUnavailable("jsonschema", f"{type(exc).__name__}: {exc}") from exc

    schema = load_plugin_schema()
    validator = Draft202012Validator(schema)
    out: list[ValidationError] = []
    for err in sorted(validator.iter_errors(manifest), key=lambda e: (list(e.absolute_path), e.message)):
        base = _friendly_path(err.json_path)
        if err.validator == "required":
            for prop in re.findall(r"'([^']+)' is a required property", err.message):
                path = prop if base == "(root)" else f"{base}.{prop}"
                out.append(ValidationError(
                    check=CHECK_SCHEMA, code="schema.required", path=path,
                    reason=err.message, hint=_hint_for(err.message),
                ))
            continue
        if err.validator == "additionalProperties":
            for prop in re.findall(r"\('([^']+)' was unexpected\)", err.message) or \
                    re.findall(r"\('([^']+)'", err.message):
                path = prop if base == "(root)" else f"{base}.{prop}"
                out.append(ValidationError(
                    check=CHECK_SCHEMA, code="schema.additionalProperties", path=path,
                    reason=err.message, hint=_hint_for(err.message),
                ))
            continue
        out.append(
            ValidationError(
                check=CHECK_SCHEMA,
                code=f"schema.{err.validator}",
                path=base,
                reason=err.message,
                hint=_hint_for(err.message),
            )
        )
    return out


def _duplicate_adapter_id_errors(adapters: list) -> list[ValidationError]:
    out: list[ValidationError] = []
    seen_ids: set[str] = set()
    for i, ad in enumerate(adapters):
        aid = ad.get("id", "")
        if aid in seen_ids:
            out.append(ValidationError(
                check=CHECK_SCHEMA, code="schema.semantic",
                path=f"adapters[{i}].id",
                reason=f"adapter id 重复: {aid}",
                hint="每个 adapter 的 id 必须唯一，command.adapters 通过它引用实现",
            ))
        seen_ids.add(aid)
    return out


def _command_reference_errors(commands: list, adapter_ids: set[str]) -> list[ValidationError]:
    out: list[ValidationError] = []
    seen_cmds: set[str] = set()
    for i, cmd in enumerate(commands):
        cname = cmd.get("name", "")
        if cname in seen_cmds:
            out.append(ValidationError(
                check=CHECK_SCHEMA, code="schema.semantic",
                path=f"commands[{i}].name",
                reason=f"command 名重复: {cname}",
                hint="command 是统一命令面，重名会破坏命令路由",
            ))
        seen_cmds.add(cname)
        for j, ref in enumerate(cmd.get("adapters") or []):
            if ref not in adapter_ids:
                out.append(ValidationError(
                    check=CHECK_SCHEMA, code="schema.semantic",
                    path=f"commands[{i}].adapters[{j}]",
                    reason=f"引用了不存在的 adapter: {ref}",
                    hint=f"可用的 adapter id: {', '.join(sorted(adapter_ids)) or '（无）'}",
                ))
        for j, ref in enumerate(cmd.get("channels") or []):
            if ref not in adapter_ids:
                out.append(ValidationError(
                    check=CHECK_SCHEMA, code="schema.semantic",
                    path=f"commands[{i}].channels[{j}]",
                    reason=f"引用了不存在的 adapter: {ref}",
                    hint=f"可用的 adapter id: {', '.join(sorted(adapter_ids)) or '（无）'}",
                ))
    return out


def _credential_reference_errors(adapters: list, credentials: dict) -> list[ValidationError]:
    out: list[ValidationError] = []
    for i, ad in enumerate(adapters):
        cred = (ad.get("auth") or {}).get("credential")
        if cred and cred not in credentials:
            out.append(ValidationError(
                check=CHECK_SCHEMA, code="schema.semantic",
                path=f"adapters[{i}].auth.credential",
                reason=f"auth.credential 引用了未声明的凭据: {cred}",
                hint=f"请在顶层 credentials 中声明 {cred}（required/inject/scope/expiry）",
            ))
    return out


def _network_whitelist_warnings(adapters: list, permissions: dict) -> list[ValidationError]:
    out: list[ValidationError] = []
    network = permissions.get("network") or []
    for i, ad in enumerate(adapters):
        url = ad.get("url")
        if not url:
            continue
        host = url.split("://", 1)[-1].split("/")[0].split(":")[0].lower()
        if not network:
            out.append(ValidationError(
                check=CHECK_SCHEMA, code="schema.semantic", severity=SEVERITY_WARNING,
                path=f"adapters[{i}].url",
                reason=f"声明了远端端点但未声明 permissions.network 出网域名白名单: {host}",
                hint="建议在 permissions.network 声明该域名，便于上架评审与后续 L1/L2 强制",
            ))
        elif not _host_allowed(host, network):
            out.append(ValidationError(
                check=CHECK_SCHEMA, code="schema.semantic", severity=SEVERITY_WARNING,
                path=f"adapters[{i}].url",
                reason=f"出网域名白名单未覆盖: {host}",
                hint=f"将 {host} 加入 permissions.network（或使用 *.通配）",
            ))
    return out


def _semantic_errors(manifest: dict) -> list[ValidationError]:
    adapters = manifest.get("adapters") or []
    commands = manifest.get("commands") or []
    adapter_ids = {a.get("id", "") for a in adapters}
    return [
        *(_duplicate_adapter_id_errors(adapters)),
        *(_command_reference_errors(commands, adapter_ids)),
        *(_credential_reference_errors(adapters, manifest.get("credentials") or {})),
        *(_network_whitelist_warnings(adapters, manifest.get("permissions") or {})),
    ]


def _host_allowed(host: str, whitelist: list[str]) -> bool:
    for entry in whitelist:
        entry = entry.lower()
        if entry.startswith("*."):
            if host == entry[2:] or host.endswith("." + entry[2:]):
                return True
        elif host == entry:
            return True
    return False


def check_schema(manifest: dict) -> list[ValidationError]:
    if not isinstance(manifest, dict):
        return [ValidationError(
            check=CHECK_SCHEMA, code="schema.type", path="(root)",
            reason=f"manifest 必须是 JSON 对象，实际为 {type(manifest).__name__}",
            hint="plugin.json 顶层必须是对象",
        )]
    return _raw_schema_errors(manifest) + _semantic_errors(manifest)


CHECK_BINARY = "binary"

BINARY_SUFFIXES = (
    ".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".obj", ".a", ".lib",
    ".pyc", ".pyo", ".class", ".jar", ".wasm", ".node",
    ".deb", ".rpm", ".msi", ".apk", ".dmg", ".app", ".framework",
    ".7z", ".zip", ".tar", ".gz", ".bz2", ".xz", ".rar",
)

BINARY_MAGICS = (
    b"\x7fELF",
    b"MZ",
    b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\x00\x00\x01\x00",
)


def _is_binary_file(path: str) -> str | None:
    lower = path.lower()
    for suffix in BINARY_SUFFIXES:
        if lower.endswith(suffix):
            return f"二进制产物后缀 {suffix}"
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except OSError:
        return None
    for magic in BINARY_MAGICS:
        if head.startswith(magic):
            return f"命中二进制 magic bytes {magic!r}"
    return None


def _scan_binaries(plugin_dir: str) -> list[ValidationError]:
    out: list[ValidationError] = []
    base = os.path.abspath(plugin_dir)
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for name in sorted(files):
            rel = os.path.relpath(os.path.join(root, name), base).replace(os.sep, "/")
            why = _is_binary_file(os.path.join(root, name))
            if why:
                out.append(ValidationError(
                    check=CHECK_BINARY, code="binary.file", path=rel,
                    reason=f"检测到二进制产物: {rel}（{why}）",
                    hint="插件包仅允许文本产物（脚本/manifest/skills）；请移除二进制文件并在安装期由用户环境提供可执行依赖",
                ))
    return out


def _check_command_paths(manifest: dict) -> list[ValidationError]:
    out: list[ValidationError] = []
    adapters = manifest.get("adapters") or []
    exec_list = (manifest.get("permissions") or {}).get("exec") or []
    for i, ad in enumerate(adapters):
        transport = ad.get("transport")
        command = ad.get("command")
        if not command:
            continue
        if "/" in command or "\\" in command or ".." in command:
            out.append(ValidationError(
                check=CHECK_BINARY, code="binary.command_path",
                path=f"adapters[{i}].command",
                reason=f"command 含路径分隔符/穿越: {command}",
                hint="command 只允许可执行文件名（如 demo-weather），不允许路径",
            ))
            continue
        if transport in ("cli", "mcp-stdio"):
            if not exec_list:
                out.append(ValidationError(
                    check=CHECK_BINARY, code="binary.exec_whitelist_missing",
                    path=f"adapters[{i}].command",
                    reason=f"permissions.exec 白名单未声明，无法核验命令: {command}",
                    hint="在 permissions.exec 中声明该命令（探测/执行前均须先过白名单核验）",
                ))
            elif command not in exec_list:
                out.append(ValidationError(
                    check=CHECK_BINARY, code="binary.exec_whitelist",
                    path=f"adapters[{i}].command",
                    reason=f"adapter command 未落入 permissions.exec 白名单: {command}",
                    hint=f"将 {command} 加入 permissions.exec，或从白名单语义上覆盖它",
                ))
    return out


def _check_bundled_skill_paths(manifest: dict) -> list[ValidationError]:
    out: list[ValidationError] = []
    for i, skill in enumerate(manifest.get("bundled_skills") or []):
        path = (skill or {}).get("path", "") if isinstance(skill, dict) else ""
        normalized = path.replace("\\", "/")
        unsafe = (
            not path
            or path[0] in "/\\"
            or (len(path) >= 2 and path[1] == ":")
            or "\\" in path
            or ".." in normalized.split("/")
        )
        if unsafe:
            out.append(ValidationError(
                check=CHECK_BINARY, code="binary.skill_path",
                path=f"bundled_skills[{i}].path",
                reason=f"bundled_skills.path 含绝对路径或路径穿越: {path}",
                hint="path 必须是插件包内相对路径（禁止 .. 段、绝对路径、盘符与反斜杠）",
            ))
    return out


_SCRIPT_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _check_script_paths(manifest: dict) -> list[ValidationError]:
    out: list[ValidationError] = []
    for i, ad in enumerate(manifest.get("adapters") or []):
        path = (ad or {}).get("script", "") if isinstance(ad, dict) else ""
        if (ad or {}).get("transport") != "script" and not path:
            continue
        unsafe = (
            not isinstance(path, str)
            or not path
            or path[0] in "/\\"
            or (len(path) >= 2 and path[1] == ":")
            or "\\" in path
            or not all(
                _SCRIPT_SEGMENT_RE.fullmatch(p) for p in path.split("/")
            )
        )
        if unsafe:
            out.append(ValidationError(
                check=CHECK_BINARY, code="binary.script_path",
                path=f"adapters[{i}].script",
                reason=f"script 路径含绝对路径或路径穿越: {path}",
                hint="script 必须是插件包内相对路径（禁止 .. 段、绝对路径、盘符与反斜杠）",
            ))
    return out


def check_binaries(plugin_dir: str, manifest: dict) -> list[ValidationError]:
    errors: list[ValidationError] = []
    if plugin_dir and os.path.isdir(plugin_dir):
        errors.extend(_scan_binaries(plugin_dir))
    errors.extend(_check_command_paths(manifest))
    errors.extend(_check_bundled_skill_paths(manifest))
    errors.extend(_check_script_paths(manifest))
    return errors



CHECK_PROBE = "probe"
PROBE_OK = "ok"
PROBE_AUTH_REQUIRED = "auth_required"
PROBE_INVALID = "invalid"

# 服务端可执行命令白名单（受信配置）。manifest 的 permissions.exec 只能在其中收缩，
# 不得扩张；未列入者探测前即拒绝，绝不进入子进程。缺省空 = 不探测任何命令（fail-closed），
# 部署侧通过环境变量显式放开受信命令。
SERVER_EXEC_WHITELIST_ENV = "PLUGIN_MARKET_PROBE_EXEC_WHITELIST"
PROBE_ARGS_MAX_ITEMS_ENV = "PLUGIN_MARKET_PROBE_ARGS_MAX_ITEMS"
PROBE_ARG_MAX_CHARS_ENV = "PLUGIN_MARKET_PROBE_ARG_MAX_CHARS"


def server_exec_whitelist() -> frozenset[str]:
    raw = os.environ.get(SERVER_EXEC_WHITELIST_ENV, "")
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def _probe_positive_int_env(name: str) -> int | None:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须为正整数") from exc
    if value <= 0:
        raise ValueError(f"{name} 必须为正整数")
    return value


# 探测 args 结构化白名单：仅受信字符集，无空白/引号/shell 元字符。
# 解释器代码执行原语另判：argv 直连 exec 时这些 flag 会改变被执行的程序，
# 长短名变体（--eval=…）与模块执行（-m）按前缀/精确名拒绝，'=' 载荷不得穿透。
_PROBE_ARG_RE = re.compile(r"[A-Za-z0-9_.:/=@+,-]+")
_PROBE_DENIED_ARG_TOKENS = frozenset({"-c", "-e", "-m"})
_PROBE_DENIED_ARG_PREFIXES = ("--eval", "--exec", "--command", "--script", "--module",
                              "-eval", "-exec", "-command", "-script")


def _arg_is_code_exec(arg: str) -> bool:
    """token 是否为解释器代码执行原语（精确短名或长名前缀，含 = 载荷变体）。"""
    return (arg in _PROBE_DENIED_ARG_TOKENS
            or any(arg.startswith(prefix) for prefix in _PROBE_DENIED_ARG_PREFIXES))


def _probe_args_unsafe_reason(args) -> str | None:
    """args 结构化核验；返回拒绝原因，合法返回 None。"""
    if args is None:
        return None
    if not isinstance(args, list):
        return "args 必须为字符串数组"
    try:
        max_items = _probe_positive_int_env(PROBE_ARGS_MAX_ITEMS_ENV)
        max_chars = _probe_positive_int_env(PROBE_ARG_MAX_CHARS_ENV)
    except ValueError as exc:
        return f"args 上限配置非法: {exc}"
    if max_items is not None and len(args) > max_items:
        return "args 条目过多"
    for arg in args:
        if not isinstance(arg, str):
            return "args 含非字符串条目"
        if max_chars is not None and len(arg) > max_chars:
            return f"args 条目过长（>{max_chars} 字符）"
        if not _PROBE_ARG_RE.fullmatch(arg):
            return f"args 含自由字符串/非法字符: {arg!r}"
        if _arg_is_code_exec(arg):
            return f"args 含代码执行原语: {arg!r}"
    return None


@dataclass
class ProbeResult:

    status: str
    evidence: str = ""
    reason: str = ""
    hint: str = ""


def classify_probe_status(http_status: int) -> str:
    if http_status in (401, 403):
        return PROBE_AUTH_REQUIRED
    if http_status == 404:
        return PROBE_INVALID
    if 200 <= http_status < 300 or http_status == 405:
        return PROBE_OK
    return PROBE_INVALID


_PRIVATE_NETS = (
    ipaddress.ip_network("0.0.0.0/8"), ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"), ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"), ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _addr_is_private(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(addr in net for net in _PRIVATE_NETS)


# 探测子进程沙箱：bubblewrap 进程级隔离——清空继承环境（仅保留 PATH）、
# 独立网络命名空间（无出站）、独立 PID 命名空间（不可见/不可信号宿主进程）、
# 系统目录只读、/tmp 为随进程消亡的 tmpfs。
# 不复用 bwrap 任务沙箱构造器：那个为长驻引擎构建（引擎安装前缀、DB 路径、
# 持久 HOME、网络桥接），探测只需要一次 `--help` 的剥环境禁网最小沙箱；
# cubesandbox 后端是依赖 provider 配置的云端 MicroVM，mgmt 同步路由不可用。
# 沙箱不可用或启动失败即拒绝探测，绝不回退为直接执行。
_PROBE_BWRAP_CANDIDATES = (
    "bwrap", "/usr/bin/bwrap", "/usr/local/bin/bwrap", "/opt/bubblewrap/bin/bwrap",
)
_PROBE_SANDBOX_RO_BINDS = ("/bin", "/usr", "/lib", "/lib64")


def _find_probe_sandbox() -> str | None:
    for candidate in _PROBE_BWRAP_CANDIDATES:
        if os.path.basename(candidate) == candidate:
            found = shutil.which(candidate)
        else:
            found = candidate if os.path.isfile(candidate) and os.access(candidate, os.X_OK) else None
        if found:
            return found
    return None


def _under(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == root or path.startswith(root + os.sep) for root in roots)


def _probe_sandbox_argv(argv: list[str], cwd: str | None) -> list[str] | None:
    """构造沙箱 argv；沙箱不可用时返回 None（调用方 fail-closed）。"""
    sandbox = _find_probe_sandbox()
    if not sandbox or not argv:
        return None
    opts = [sandbox, "--die-with-parent", "--unshare-user", "--unshare-uts",
            "--unshare-pid", "--unshare-net",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for root in _PROBE_SANDBOX_RO_BINDS:
        if os.path.isdir(root):
            opts += ["--ro-bind", root, root]
    # 命令解析到系统目录之外的安装前缀时，单独只读挂载其目录（随包挂载根不被遮蔽）
    exe_dir = os.path.dirname(argv[0])
    if exe_dir and not _under(exe_dir, _PROBE_SANDBOX_RO_BINDS):
        opts += ["--ro-bind", exe_dir, exe_dir]
    if cwd and os.path.isdir(cwd):
        opts += ["--ro-bind", cwd, cwd, "--chdir", cwd]
    else:
        opts += ["--chdir", "/tmp"]
    opts += ["--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin", "--"]
    return opts + list(argv)


def _sandbox_launch_failed(returncode: int, stderr: str | None) -> bool:
    """bwrap 自身启动失败（区别于被探测命令的退出码）——stderr 以 bwrap: 开头。"""
    return returncode != 0 and (stderr or "").lstrip().startswith("bwrap:")


def _probe_sandbox_unavailable_result() -> ProbeResult:
    return ProbeResult(
        PROBE_INVALID, reason="探测沙箱不可用，已拒绝执行（不回退直接执行）",
        hint="在服务端部署 bubblewrap 沙箱后重试探测")


def _probe_sandbox_launch_failed_result() -> ProbeResult:
    return ProbeResult(
        PROBE_INVALID, reason="探测沙箱启动失败，已拒绝执行（不回退直接执行）",
        hint="检查 bubblewrap 沙箱安装与权限")


def _probe_spawn_error_result(exc: OSError) -> ProbeResult:
    if isinstance(exc, FileNotFoundError):
        return _probe_sandbox_unavailable_result()
    return ProbeResult(
        PROBE_INVALID, reason=f"探测沙箱执行失败: {exc}",
        hint="确认沙箱对服务端运行用户可用；沙箱不可用时探测 fail-closed")


def _prepare_probe_argv(command: str, args: list | None, cwd: str | None, *,
                        missing_hint: str,
                        extra_args: tuple[str, ...] = ()) -> tuple[list[str] | None, ProbeResult | None]:
    exe = shutil.which(command)
    if not exe:
        return None, ProbeResult(
            PROBE_INVALID, reason=f"命令不存在: {command}", hint=missing_hint)
    sandbox_argv = _probe_sandbox_argv([exe, *(args or []), *extra_args], cwd)
    if sandbox_argv is None:
        return None, _probe_sandbox_unavailable_result()
    return sandbox_argv, None


def probe_cli(command: str, args: list | None = None, cwd: str | None = None,
              timeout: float = 10.0) -> ProbeResult:
    """cli 方法名探测：`command --help`，在剥离环境/禁网的沙箱内执行。

    命令能在超时内响应 --help → ok；进程能启动但超时无响应/不存在/不可执行 → invalid
    （挂死进程不能证明命令有效，与 http 探测白名单式严格判定一致）。
    沙箱不可用即 invalid，不降级为直接执行。
    """
    sandbox_argv, unavailable = _prepare_probe_argv(
        command, args, cwd,
        missing_hint="确认 CLI 已安装或已在 PATH 中（免凭据探测以 --help 方法名探测）",
        extra_args=("--help",))
    if unavailable is not None:
        return unavailable
    try:
        proc = subprocess.run(sandbox_argv, capture_output=True, text=True,
                              timeout=timeout, env={})
    except subprocess.TimeoutExpired:
        return ProbeResult(
            PROBE_INVALID, reason=f"--help 探测超时（{timeout}s 无响应）",
            hint="命令能启动但未在超时内响应 --help，不能证明命令有效；请检查命令是否挂起")
    except OSError as e:
        return _probe_spawn_error_result(e)
    if _sandbox_launch_failed(proc.returncode, proc.stderr):
        return _probe_sandbox_launch_failed_result()
    first = (proc.stdout or proc.stderr or "").strip().splitlines()
    return ProbeResult(PROBE_OK, evidence=f"exit={proc.returncode} {first[0][:120] if first else ''}")


def _looks_like_jsonrpc(text: str) -> bool:
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("{") and ('"jsonrpc"' in line or '"result"' in line or '"error"' in line):
            return True
    return False


def probe_mcp_stdio(command: str, args: list | None = None, cwd: str | None = None,
                    timeout: float = 10.0) -> ProbeResult:
    """mcp-stdio 方法名探测：stdin 发送 `tools/list` JSON-RPC。

    有 JSON-RPC 响应 → ok；启动失败/异常退出无响应/超时无响应 → invalid
    （常驻但未响应 tools/list 不能证明命令可用，与 exit=0 无响应同口径）。
    与 cli 探测同口径在剥离环境/禁网的沙箱内执行，沙箱不可用即 fail-closed。
    """
    sandbox_argv, unavailable = _prepare_probe_argv(
        command, args, cwd,
        missing_hint="确认 MCP server 命令已安装或已在 PATH 中")
    if unavailable is not None:
        return unavailable
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    try:
        proc = subprocess.Popen(sandbox_argv, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env={})
    except OSError as e:
        return _probe_spawn_error_result(e)
    try:
        out, err = proc.communicate(req + "\n", timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return ProbeResult(
            PROBE_INVALID, reason=f"tools/list 探测超时（{timeout}s 无 JSON-RPC 响应）",
            hint="确认 MCP server 能在超时内响应 tools/list（挂起/无响应视为命令无效）")
    if _sandbox_launch_failed(proc.returncode, err):
        return _probe_sandbox_launch_failed_result()
    if _looks_like_jsonrpc(out):
        return ProbeResult(PROBE_OK, evidence="tools/list JSON-RPC 响应")
    tail = (err or out or "").strip().replace("\n", " ")[:200]
    return ProbeResult(
        PROBE_INVALID, reason=f"无 JSON-RPC 响应: exit={proc.returncode} {tail}",
        hint="确认 MCP server 能启动并响应 tools/list（连接失败/无响应/非 JSON-RPC 输出视为命令无效）")


@dataclass
class RemoteTarget:

    url: str
    scheme: str
    host: str
    port: int
    netloc: str
    pinned_ip: str
    request_path: str


_ProbeTarget = RemoteTarget


class TargetRejected(Exception):

    def __init__(self, code: str, reason: str, hint: str):
        self.error = ValidationError(CHECK_PROBE, code, "source", reason, hint)
        super().__init__(reason)


def resolve_remote_target(url: str, allow_private: bool = False) -> RemoteTarget:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise TargetRejected("probe.url_scheme", f"不支持的 URL scheme: {parsed.scheme}",
                             "仅支持 http/https 端点探测")
    host = parsed.hostname
    if not host:
        raise TargetRejected("probe.missing_host", f"URL 缺少主机名: {url}",
                             "检查 adapter.url 是否完整")
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise TargetRejected("probe.resolve", f"主机解析失败: {host} ({e})",
                             "确认端点主机名可解析且可达") from None
    if not infos:
        raise TargetRejected("probe.resolve", f"主机解析失败: {host}",
                             "确认端点主机名可解析且可达")
    if not allow_private:
        for info in infos:
            try:
                addr = ipaddress.ip_address(info[4][0].split("%", 1)[0])
            except ValueError:
                continue
            if _addr_is_private(addr):
                raise TargetRejected("probe.private_address", f"禁止探测内网/环回地址: {host}",
                                     "服务端校验器默认不探测内网/环回地址")
    pinned_ip = infos[0][4][0].split("%", 1)[0]
    request_path = parsed.path or "/"
    if parsed.query:
        request_path += "?" + parsed.query
    return RemoteTarget(url=url, scheme=scheme, host=host, port=port, netloc=parsed.netloc,
                        pinned_ip=pinned_ip, request_path=request_path)


def _resolve_probe_target(url: str, allow_private: bool) -> RemoteTarget | ProbeResult:
    try:
        return resolve_remote_target(url, allow_private)
    except TargetRejected as e:
        return ProbeResult(PROBE_INVALID, reason=e.error.reason, hint=e.error.hint)


probe_ssl_context = default_ssl_context


def _probe_request_once(target: _ProbeTarget, method: str,
                        timeout: float) -> tuple[int | None, str]:
    try:
        if target.scheme == "https":
            conn = PinnedHTTPSConnection(
                target.pinned_ip, target.host, port=target.port, timeout=timeout,
                context=probe_ssl_context())
        else:
            conn = http.client.HTTPConnection(target.pinned_ip, port=target.port, timeout=timeout)
        try:
            conn.request(method, target.request_path, headers={
                "Host": target.netloc,
                "Connection": "close",
                "User-Agent": "grape-plugin-l0-probe",
            })
            resp = conn.getresponse()
            status = resp.status
            resp.read()
        finally:
            conn.close()
        return status, ""
    except (OSError, http.client.HTTPException, ValueError) as e:
        return None, str(e)


def _probe_verdict(target: _ProbeTarget, statuses: list[tuple[str, int]],
                   last_error: str) -> ProbeResult:
    if not statuses:
        return ProbeResult(PROBE_INVALID, reason=f"连接失败: {last_error}",
                           hint="确认端点可达（连接失败/404 视为命令无效）")
    evidence = ", ".join(f"HTTP {s} ({m} {target.url})" for m, s in statuses)
    verdicts = [classify_probe_status(s) for _, s in statuses]
    if PROBE_AUTH_REQUIRED in verdicts:
        return ProbeResult(PROBE_AUTH_REQUIRED, evidence=evidence,
                           reason=f"端点存在但需凭据（{evidence}）",
                           hint="401 分层：视为命令存在，上架后需在凭据库补齐凭据")
    if PROBE_OK in verdicts:
        return ProbeResult(PROBE_OK, evidence=evidence)
    if any(300 <= s < 400 for _, s in statuses):
        return ProbeResult(PROBE_INVALID, evidence=evidence,
                           reason=f"端点返回重定向，探测不跟随（3xx 视为命令无效）: {evidence}",
                           hint="端点应直接可达；重定向目标不做私网复核，请配置直达地址")
    return ProbeResult(PROBE_INVALID, evidence=evidence,
                       reason=f"端点未通过方法名探测（{evidence}）",
                       hint="确认 url 与命令路由已实现（404/4xx/5xx/重定向视为命令无效）")


def probe_http(url: str, timeout: float = 10.0, allow_private: bool = False) -> ProbeResult:
    resolved = _resolve_probe_target(url, allow_private)
    if isinstance(resolved, ProbeResult):
        return resolved
    statuses: list[tuple[str, int]] = []
    last_error = ""
    for method in ("OPTIONS", "HEAD"):
        status, err = _probe_request_once(resolved, method, timeout)
        if status is None:
            last_error = err
        else:
            statuses.append((method, status))
    return _probe_verdict(resolved, statuses, last_error)


def _make_default_prober(allow_private: bool = False, timeout: float = 10.0):
    url_cache: dict[str, ProbeResult] = {}

    def _prober(command: dict, adapter: dict) -> ProbeResult:
        transport = adapter.get("transport")
        if transport == "cli":
            return probe_cli(adapter.get("command", ""), adapter.get("args"), timeout=timeout)
        if transport == "mcp-stdio":
            return probe_mcp_stdio(adapter.get("command", ""), adapter.get("args"), timeout=timeout)
        url = adapter.get("url")
        if transport in ("http", "mcp-remote", "script") and url:
            if url not in url_cache:
                url_cache[url] = probe_http(url, timeout=timeout, allow_private=allow_private)
            return url_cache[url]
        return ProbeResult(PROBE_INVALID, reason=f"transport={transport} 缺少 command/url，无法探测",
                           hint="按 transport 补充 command（cli/mcp-stdio）或 url（mcp-remote/http）")

    return _prober


def check_commands(manifest: dict, prober=None, allow_private: bool = False,
                   timeout: float = 10.0) -> list[ValidationError]:
    """③ 命令有效性免凭据探测：对每个 command × adapter 组合做方法名探测。

    prober 可注入（上架前自检/测试用 stub）；缺省用默认探测器。
    安全门禁：cli/mcp-stdio 的 command 会被探测器以子进程真实执行，
    permissions.exec 白名单未声明或未覆盖该 command、command 未列入服务端白名单、
    args 未通过结构化核验时均拒绝探测（不调用探测器）。
    401 分层：401/403 → 命令存在仅缺凭据 → 视为通过（warning 提示补凭据）；
    连接失败/404 → 命令无效 → 拒绝（error）。
    """
    if prober is None:
        prober = _make_default_prober(allow_private=allow_private, timeout=timeout)
    adapters = {a.get("id"): a for a in (manifest.get("adapters") or [])}
    exec_list = (manifest.get("permissions") or {}).get("exec") or []
    server_exec = server_exec_whitelist()
    out: list[ValidationError] = []
    for i, cmd in enumerate(manifest.get("commands") or []):
        for j, ref in enumerate(cmd.get("adapters") or []):
            ad = adapters.get(ref)
            if not ad:
                continue
            path = f"commands[{i}].adapters[{j}]"
            transport = ad.get("transport")
            command = ad.get("command")
            if transport in ("cli", "mcp-stdio") and (not exec_list or command not in exec_list):
                out.append(ValidationError(
                    CHECK_PROBE, "probe.exec_whitelist", path,
                    reason=("命令探测已拒绝执行：permissions.exec 白名单未声明"
                            if not exec_list else
                            f"命令探测已拒绝执行：command 未落入 permissions.exec 白名单: {command}"),
                    hint="免凭据探测会以子进程真实执行 command；仅在 permissions.exec 声明白名单后探测",
                ))
                continue
            if transport in ("cli", "mcp-stdio") and command not in server_exec:
                out.append(ValidationError(
                    CHECK_PROBE, "probe.exec_not_allowed", path,
                    reason=f"命令探测已拒绝执行：command 未列入服务端可执行白名单: {command}",
                    hint="permissions.exec 只能收缩服务端白名单；部署侧将受信命令加入服务端白名单后探测",
                ))
                continue
            args_reason = _probe_args_unsafe_reason(ad.get("args"))
            if transport in ("cli", "mcp-stdio") and args_reason:
                out.append(ValidationError(
                    CHECK_PROBE, "probe.args_invalid", path,
                    reason=f"命令探测已拒绝执行：{args_reason}",
                    hint="探测 args 只允许结构化白名单（受信字符集、拒 shell 执行原语）",
                ))
                continue
            result = prober(cmd, ad)
            if result.status == PROBE_OK:
                continue
            if result.status == PROBE_AUTH_REQUIRED:
                cred = (ad.get("auth") or {}).get("credential", "对应凭据")
                out.append(ValidationError(
                    CHECK_PROBE, "probe.auth_required", path,
                    reason=result.reason or f"命令存在但需凭据（{result.evidence}）",
                    hint=result.hint or f"401 分层：视为命令存在，上架后需配置凭据 {cred}",
                    severity=SEVERITY_WARNING,
                ))
            else:
                out.append(ValidationError(
                    CHECK_PROBE, "probe.invalid", path,
                    reason=result.reason or f"命令探测失败（{result.evidence}）",
                    hint=result.hint or "连接失败/404 视为命令无效：确认命令已实现且免凭据可达",
                ))
    return out



def _split_errors_warnings(
        findings: list[ValidationError]) -> tuple[list[ValidationError], list[ValidationError]]:
    errors = [f for f in findings if f.severity == SEVERITY_ERROR]
    warnings = [f for f in findings if f.severity != SEVERITY_ERROR]
    return errors, warnings


def _report_dict(errors: list[ValidationError],
                 warnings: list[ValidationError]) -> dict:
    return {
        "valid": not errors,
        "errors": [e.as_dict() for e in errors],
        "warnings": [w.as_dict() for w in warnings],
    }


@dataclass
class ValidationReport:

    valid: bool
    errors: list[ValidationError] = field(default_factory=list)
    warnings: list[ValidationError] = field(default_factory=list)
    manifest: dict | None = None

    def to_dict(self) -> dict:
        return _report_dict(self.errors, self.warnings)


def _load_manifest(plugin_dir: str) -> tuple[dict | None, ValidationError | None]:
    path = os.path.join(plugin_dir, "plugin.json")
    if not os.path.isfile(path):
        return None, ValidationError(
            CHECK_SCHEMA, "schema.missing_manifest", "(root)",
            reason=f"插件包缺少 plugin.json（查找路径: {path}）",
            hint="在插件包根目录放置 plugin.json（清单标准见 contracts/plugin.schema.json）",
        )
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return None, ValidationError(
            CHECK_SCHEMA, "schema.malformed_manifest", "(root)",
            reason=f"plugin.json 不是合法 JSON: {e}",
            hint="修正 JSON 语法后重试",
        )


def _make_skip_prober():

    def _prober(command: dict, adapter: dict) -> ProbeResult:
        return ProbeResult(PROBE_OK, evidence="探测未启用（仅静态校验）")

    return _prober


def validate(plugin_dir: str, prober=None, allow_private: bool = False,
             timeout: float = 10.0) -> ValidationReport:
    manifest, err = _load_manifest(plugin_dir)
    if err is not None:
        return ValidationReport(valid=False, errors=[err])
    findings = check_schema(manifest)
    findings += check_binaries(plugin_dir, manifest)
    findings += check_commands(manifest, prober=prober, allow_private=allow_private, timeout=timeout)
    errors, warnings = _split_errors_warnings(findings)
    return ValidationReport(valid=not errors, errors=errors, warnings=warnings, manifest=manifest)


def validate_for_publish(plugin_dir: str, probe: bool = False,
                         allow_private: bool = False, timeout: float = 10.0) -> dict:
    prober = None if probe else _make_skip_prober()
    report = validate(plugin_dir, prober=prober, allow_private=allow_private, timeout=timeout)
    return report.to_dict()


def validate_manifest(manifest: dict, probe: bool = False,
                      allow_private: bool = False, timeout: float = 10.0) -> dict:
    findings = check_schema(manifest)
    if probe:
        findings += check_commands(manifest, allow_private=allow_private, timeout=timeout)
    errors, warnings = _split_errors_warnings(findings)
    return _report_dict(errors, warnings)
