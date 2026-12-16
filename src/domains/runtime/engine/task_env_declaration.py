"""仓库自声明的任务环境变量（Issue #6889）。

业务仓把 E2E/前端验收所需的非密变量写在自身签出目录的 ``.grape/task-env.json``：

    {"env": {"PRACTICEHUB_ENABLE_MOCK_AUTH": "1"}}

任务执行时这些声明合入会话 env，并经 ``GRAPE_CUSTOM_ENV_ALLOW`` 放行到 agent 进程，
使 agent 拉起的 webServer 子进程（``playwright`` 的 ``command`` 链）也能读到——没有这条
通道时，仓库只能改自身 ``playwright.config.ts`` 逐处硬编码，跨环境无法配置。

**来源决定规则**：声明文件是仓库里已提交的普通文件，与平台派发的凭据通道不同源，
因此只接受非密变量——凭据形状的键（``*_TOKEN``/``*_KEY``/``*_SECRET``/``*_PASSWORD``
等）在这里一律拒收，凭据只能走场景自定义字段的加密通道。同名键已由平台/任务给出时
保留平台值，声明只补缺。
"""
from __future__ import annotations

import json
import os

from src.kernel.config import log
from src.kernel.scene_custom_env import (
    CUSTOM_ENV_ALLOW_KEY,
    is_reserved_name,
    is_secret_name,
    is_upper_name,
)

# 声明文件相对仓库根的位置；与 ``.grape/skills``/``.grape/docs`` 同属仓库自带的 agent 资产。
DECLARATION_RELPATH = os.path.join(".grape", "task-env.json")
DECLARED_ENV_FIELD = "env"

# 声明面向上界：文件由仓库维护，异常数据不得把任务 env 撑爆（env 文件与 ACP 白名单
# 都按任务规模线性增长）。64 / 4096 为策略性初值，无来源：
# <undecided: 仓库声明 env 键数分布 P95 + 单值长度分布 P95 实测>。
MAX_DECLARED_VARS = 64
MAX_DECLARED_VALUE_CHARS = 4096
# 序列化总量上界: 单个 GRAPE_CUSTOM_ENV_ALLOW 值走内核单字符串上限
# (MAX_ARG_STRLEN 128 KiB) 之下留余量, 防满长声明让 agent 进程 spawn E2BIG。
MAX_DECLARED_SERIALIZE_CHARS = 96 * 1024

# 装载器/解释器/链接器/钩子类键：写入声明文件即可劫持 agent 进程与其所有子进程
# （``BASH_ENV`` 改所有 shell 的启动脚本、``LD_PRELOAD`` 注入本机代码、``NODE_OPTIONS``
# 给 node 预加载模块）。它们是执行环境控制面，不是业务变量，即使不带凭据形状也必须拒收。
HOSTILE_ENV_NAMES = frozenset({
    "BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "PS4", "IFS",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP",
    "NODE_OPTIONS", "NODE_PATH", "PERL5LIB", "PERL5OPT", "RUBYOPT",
    "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_SSH", "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH",
    # git 重定向面: 可把 agent 的提交操作改指到仓控路径之外(补漏项)
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    # 依赖源与 TLS 控制面: 改包管理器取包源 / 关证书校验
    "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOSTS",
    "NPM_CONFIG_REGISTRY", "NODE_TLS_REJECT_UNAUTHORIZED",
    "UV_INDEX_URL", "CARGO_NET_GIT_FETCH_WITH_CLI",
    # TLS 信任面（arch-gate F3 / CS3-08 补漏 2026-12-16）：改写 CA 信任根可让
    # agent 的出站 TLS 被中间人劫持（requests/node 的 CA 路径均在此面）。
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
})

# playwright webServer 启动超时（毫秒）：声明文件可用同名键配置，平台给默认值。
# 120000 是 playwright 自带默认，也是各仓现有 playwright.config.ts 的取值——未声明时
# 行为与引入本通道前完全一致；构建耗时 2.5–3 分钟的仓库声明更大值即可。
WEB_SERVER_TIMEOUT_KEY = "PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"
DEFAULT_WEB_SERVER_TIMEOUT_MS = 120_000
# 900_000 为上界策略性初值，无来源：<undecided: 已知仓构建耗时的上四分位实测>。
MAX_WEB_SERVER_TIMEOUT_MS = 900_000
# 平台级默认值（worker 部署配置），声明文件可按仓库覆写，但不超过上面的上界。
WEB_SERVER_TIMEOUT_SETTING = "GRAPE_PLAYWRIGHT_WEB_SERVER_TIMEOUT_MS"


def _positive_int(value, default: int) -> int:
    try:
        parsed = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def web_server_timeout_ms() -> int:
    """webServer 启动超时上界（毫秒）：部署配置缺省 120s，夹在 [1, 上界] 内。"""
    configured = _positive_int(os.environ.get(WEB_SERVER_TIMEOUT_SETTING, ""),
                               DEFAULT_WEB_SERVER_TIMEOUT_MS)
    return min(configured, MAX_WEB_SERVER_TIMEOUT_MS)


def declaration_rejection(name: str) -> str:
    """返回该变量名不可声明的理由码；可声明时返回空串（不打印值）。"""
    text = str(name or "").strip()
    if not text:
        return "empty_name"
    if not is_upper_name(text):
        return "name_not_upper"
    if is_reserved_name(text):
        return "platform_reserved"
    if text in HOSTILE_ENV_NAMES:
        return "hostile_runtime_control"
    if is_secret_name(text):
        return "credential_shaped"
    return ""


def coerce_declared_value(value) -> str | None:
    """声明值归一为环境变量字符串；不可用作 env 值的类型返回 None。

    bool 单独处理：Python 的 ``str(True)`` 是 ``"True"``，进 shell 判断时既不是 ``"1"``
    也不是 ``"true"``，会把业务开关读成假值。
    """
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    if not isinstance(value, str):
        return None
    if "\x00" in value or len(value) > MAX_DECLARED_VALUE_CHARS:
        return None
    return value


def parse_declared_env(text: str, *, source: str = "") -> dict:
    """解析声明文件内容，返回通过白名单校验的 ``{name: value}``（坏数据只跳过并留痕）。"""
    if not (text or "").strip():
        return {}
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        log.warning("task env declaration unparsable (%s): %s", source or "-", exc)
        return {}
    if not isinstance(payload, dict):
        log.warning("task env declaration must be a JSON object (%s), ignored",
                    source or "-")
        return {}
    declared = payload.get(DECLARED_ENV_FIELD)
    if declared is None:
        return {}
    if not isinstance(declared, dict):
        log.warning("task env declaration field %r must be an object (%s), ignored",
                    DECLARED_ENV_FIELD, source or "-")
        return {}
    accepted: dict = {}
    rejected: dict = {}
    for name, raw in declared.items():
        if len(accepted) >= MAX_DECLARED_VARS:
            rejected[str(name)] = "too_many_vars"
            continue
        reason = declaration_rejection(name)
        if reason:
            rejected[str(name)] = reason
            continue
        value = coerce_declared_value(raw)
        if value is None:
            rejected[str(name)] = "value_not_scalar"
            continue
        accepted[str(name).strip()] = value
    if rejected:
        # 只记变量名与理由：声明值可能被仓库误塞进敏感内容，不进日志。
        log.warning("task env declaration rejected %s (%s)",
                    sorted(rejected.items()), source or "-")
    return accepted


def load_declared_env(workdir: str, *, read_text=None) -> dict:
    """读取 ``<workdir>/.grape/task-env.json`` 的声明；文件不存在即无声明。

    ``read_text`` 供云沙箱路径注入：仓在箱内，宿主侧只能经沙箱文件接口读。
    """
    if not workdir:
        return {}
    path = os.path.join(workdir, DECLARATION_RELPATH)
    reader = read_text or (lambda p: _read_local_text(p))
    try:
        text = reader(path)
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 - 声明读不到只退回无声明，不阻断任务
        log.warning("task env declaration unreadable (%s): %s", path, exc)
        return {}
    return parse_declared_env(text, source=path)


def _read_local_text(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def platform_env_defaults() -> dict:
    """平台按契约下发的默认值：目前只有 webServer 启动超时（可被仓库声明覆写）。"""
    return {WEB_SERVER_TIMEOUT_KEY: str(web_server_timeout_ms())}


def _project_allow_size(env: dict, names, _values: dict | None = None) -> int:
    """试算: 若把 names 登记进放行清单, 序列化后多长。只算不写(整批拒绝的预检)。

    ``_values`` 供「键尚未写入 env」时的真实取值(items 合成结果), 缺省回落 env。"""
    raw = env.get(CUSTOM_ENV_ALLOW_KEY) or ""
    allow: dict = {}
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        parsed = []
    if isinstance(parsed, dict):
        allow = {str(k): v for k, v in parsed.items() if k}
    elif isinstance(parsed, list):
        allow = {str(k): env.get(str(k), "") for k in parsed if k}
    _src = _values if _values is not None else env
    allow.update({str(name): _src.get(str(name), env.get(str(name), "")) for name in names if name})
    return len(json.dumps(allow, ensure_ascii=False))


def _register_allow(env: dict, names) -> None:
    """把本次声明的变量登记进 ACP 放行清单（Issue #6146 口径：name→value 映射）。

    hermes 等 ACP 后端的子进程只收 ``GRAPE_*``/``REPO_*`` 上下文键与清单内键，声明变量
    不带这两个前缀，未登记就停在父进程 env 里、webServer 子进程读不到。
    """
    raw = env.get(CUSTOM_ENV_ALLOW_KEY) or ""
    allow: dict = {}
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        parsed = []
    if isinstance(parsed, dict):
        allow = {str(k): v for k, v in parsed.items() if k}
    elif isinstance(parsed, list):
        allow = {str(k): env.get(str(k), "") for k in parsed if k}
    allow.update({str(name): env.get(str(name), "") for name in names if name})
    _serialized = json.dumps(allow, ensure_ascii=False)
    if len(_serialized) > MAX_DECLARED_SERIALIZE_CHARS:
        # 整批拒绝: 校验先于任何 env 写入, 避免「半写入后 raise」让调用方 catch 后
        # 拿到既无放行键也无原始声明的静默失效态(文案与行为相反)。
        log.warning("task-env declaration rejected: serialized %d chars exceeds "
                    "single-string budget %d",
                    len(_serialized), MAX_DECLARED_SERIALIZE_CHARS)
        raise ValueError("declared env exceeds single-string budget; "
                         "declaration rejected before any env mutation")
    env[CUSTOM_ENV_ALLOW_KEY] = _serialized


def apply_declared_env(env: dict, workdir: str, *, label: str = "",
                       read_text=None) -> dict:
    """把平台默认值 + 仓库声明合入任务 env，并放行到 agent 子进程。

    合并优先级：平台/任务已下发的同名键 > 仓库声明 > 平台默认值。声明文件由仓库随分支
    走，同一任务里平台派发的凭据与租户上下文不能被它覆盖。

    返回 ``{"path", "declared", "applied"}`` 供调用方留痕；``applied`` 是本次真正写入
    env 的键名（不含值）。
    """
    summary = {"path": "", "declared": [], "applied": []}
    if not isinstance(env, dict):
        return summary
    if workdir:
        summary["path"] = os.path.join(workdir, DECLARATION_RELPATH)
    declared = load_declared_env(workdir, read_text=read_text)
    summary["declared"] = sorted(declared)

    items = platform_env_defaults()
    items.update(declared)
    if WEB_SERVER_TIMEOUT_KEY in declared:
        # 声明只能在上界内调大：超过上界的值按上界生效，避免一个仓库把
        # 「启动挂死」拖成任务级超时才被发现。
        configured = _positive_int(declared[WEB_SERVER_TIMEOUT_KEY],
                                   DEFAULT_WEB_SERVER_TIMEOUT_MS)
        items[WEB_SERVER_TIMEOUT_KEY] = str(min(configured, MAX_WEB_SERVER_TIMEOUT_MS))

    applied: list[str] = []
    _would_apply = [name for name, _v in items.items() if name not in env]
    if _would_apply:
        _probe = _project_allow_size(env, _would_apply, _values=items)
        if _probe > MAX_DECLARED_SERIALIZE_CHARS:
            log.warning("task-env declaration rejected as a whole batch: projected "
                        "allow-list %d chars exceeds single-string budget %d; no key "
                        "written into env",
                        _probe, MAX_DECLARED_SERIALIZE_CHARS)
            summary["applied"] = []
            return summary
    for name, value in items.items():
        if name in env:
            continue
        env[name] = value
        applied.append(name)
    if applied:
        _register_allow(env, applied)
        log.info("%stask env declaration applied: %s (source=%s)",
                 label or "", sorted(applied), summary["path"] or "-")
    summary["applied"] = sorted(applied)
    return summary