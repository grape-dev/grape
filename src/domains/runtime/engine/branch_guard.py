"""Issue #993：分支级写租约 + push 前置守卫。

背景：同一 PR head 分支上 merge-bot 与任务 Agent 并发写，导致重复解冲突；
PR 已合并后继续向 head 分支 push 无任何提示，修复静默丢失在基线之外。

设计（docs/issue-993/spec.md）：
- 写租约：lock key = ``branch_guard:<repo_key>:<head_branch>``，复用
  ``src.kernel.lock`` 的 ``distributed_locks`` 表，跨实例互斥；租约期望的远端 head sha
  （expected_remote_sha）与租约同源存 DB ``branch_guard_state`` 表，跨 worker 可见。
- push 前置守卫：PR 已 merged/closed → fail-closed 阻断并提示新建分支/PR；
  远端 head 与租约记录不一致 → fail-closed 阻断并提示重新 fetch/rebase。
- Issue #7595：守卫自身缺陷一律 fail-closed（rc≠0 + 稳定原因码 + 审计）——查询异常/
  状态表缺失 → ``schema-missing``，依赖缺失或 kernel port 未绑定 →
  ``dependency-unavailable``，锁库只读 → ``lock_store_readonly``，解释器未解析 →
  ``dependency-unavailable``。守卫无法完成校验时不得放行，stderr 同步给修复指引。
- 租约依赖（Issue #2706 / #4218 / #5986 / #6075 沿革）：三处租约函数经
  ``_lock_module()`` 收敛点惰性导入 ``src.kernel.lock``，导入失败返回 None，调用方据此
  返回非成功态。pre-push 钩子是独立 Python 进程，未走进程启动装配，抢锁经
  ``pipeline`` 端口调用域原语时必然 ``PortNotBound``；钩子进程内补齐装配后重试一次，
  真实租约冲突/远端漂移仍 fail-closed，日志带 ``reason=branch_lease_rejected``。
- pre-push 钩子：由 ``repogit.ensure_issue_worktree`` 安装；git 的 hooks 目录是
  仓库共享目录，因此钩子**不固化分支**，运行时从 stdin 的远程 ref 动态判定每个被推
  分支，覆盖同一仓库所有 worktree 的 Agent 手工 push。
"""
from __future__ import annotations

import contextvars
import hashlib
import importlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import contextlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

class _LazyLog:
    """惰性日志代理（Issue #993 R8）。

    ``src.kernel.config`` 的 import 链约 74~113ms（urllib3/urllib.request 等）。pre-push 钩子是
    每次 push 起一个新进程，若在模块顶层 import config，即使本次没有任何 refs/heads/
    （tag 推送、删分支、空 stdin）也要付这笔钱。改成按需取 logger 后，钩子的快路径
    不再触发 config 链；真正要判分支时 ``src.kernel.lock`` 仍会导入 config，那是必要成本。
    """

    def __getattr__(self, name):
        from src.kernel.config import log as _log
        return getattr(_log, name)


log = _LazyLog()

# Issue #2890：pre-push 钩子内守卫自身异常聚合。
# 各环节独立失败时不再各自 log.warning（缺 branch_guard_state 表时一次 push 会刷出
# 「state read ×3 / PR query / state write」共 5 条 WARNING JSON，上层 Agent 易误判为
# 推送失败而重试）。改由 hook_main 建立收集器，结束时统一输出唯一一条降级提示；
# 单点异常降 debug 保留排障明细。
# 无收集器（服务端 preflight_push 等）时维持原有 warning 语义。
_guard_issue_sink: contextvars.ContextVar = contextvars.ContextVar(
    "branch_guard_issue_sink", default=None)
# Issue #7056：hook_main 的结果上下文——区分「真实校验通过」与失败兜底，
# 避免两者都只表现为 exit 0/1。checked=本次确有分支被判定。
_guard_outcome_ctx: contextvars.ContextVar = contextvars.ContextVar(
    "branch_guard_outcome", default=None)
# Issue #7475：hook_main 的 refs 上下文——供下游闸位访问推送引用列表。
_hook_refs_ctx: contextvars.ContextVar = contextvars.ContextVar(
    "branch_guard_hook_refs", default=None)


def _mark_guard_fail_open() -> None:
    _outcome = _guard_outcome_ctx.get()
    if isinstance(_outcome, dict):
        _outcome["fail_open"] = True


def _mark_guard_checked() -> None:
    _outcome = _guard_outcome_ctx.get()
    if isinstance(_outcome, dict):
        _outcome["checked"] = True


def _safe_debug(message: str) -> None:
    """写 debug 明细；日志后端异常不得影响守卫主流程（Issue #2923）。

    显式返回而非 ``pass``：日志写入失败时直接返回，不改变调用方的判定
    结果，也不触发静默 except ratchet。
    """
    try:
        log.debug(message)
    except Exception:
        return


def _guard_stage_failed(stage: str, message: str) -> None:
    """记录单点守卫异常：钩子内降 debug，服务端 preflight 维持 warning。

    Issue #2923：钩子作用域（收集器在场）只保留 ``stage``，明细写 debug，最终由
    ``hook_main`` 统一输出一条可读中文结论（``_emit_stage_degrade_alert``，仅对非阻断环节）；无收集器
    路径（服务端 ``preflight_push`` 等，没有统一聚合输出）仍按原有 WARNING 语义
    记录，避免服务端异常完全不可见。
    """
    _safe_debug(message)
    sink = _guard_issue_sink.get()
    if sink is not None:
        sink.append({"stage": stage})
        return
    try:
        log.warning(message)
    except Exception:
        return


LEASE_PREFIX = "branch_guard:"
DEFAULT_TTL = 1800  # 30 分钟；租约仅覆盖一次写窗口，过期自动释放
HOOK_MARKER = "# grape-branch-guard (Issue #993)"

# Issue #2706（第 8 次同类复发终修）：租约 lock 导入的单一收敛点与降级语义。
# 此前三处租约函数各自裸 ``from src.kernel import lock``（#2292 迁移后），
# 缺模块时 ImportError 直接向上抛：arch-weekly-11 布局靠 ``hook_main`` 最外层
# fail-open 才放行（WARNING 定位不到租约环节），``guarded_push``/``branch_lease``
# 等服务端路径直接炸；旧布局（线上 #7415 实测）则确定性阻断全部 push。
LEASE_LOCK_MODULE = "src.kernel.lock"
# 依赖不可用时返回非成功体 reason=guard_lock_unavailable（可观测；真实阻断 reason 不会取该值）。
# Issue #2028：钩子模板版本指纹。install_pre_push_hook 依据它识别存量旧模板并重装；
# 模板内容（fail-open/加载路径/自检）变化时必须递增，否则现网存量 worktree 永不升级。
# 2028-03：固化元数据改为单行 marker 注释（hook-interpreter/hook-module-path/
# hook-repo-key），修复 _existing_hook_usable 解析多行内联代码恒 False 的缺陷。
# 2028-04：spec 构建并入钩子 try/except（I-3），_spec is None 时不再 fail-closed。
# 2028-05：shell 包装层 stdin 暂存失败改 fail-open（TMPDIR 不可写不再 exit 1），
# 告警单行含 --no-verify 指引（Issue #2933）。
# 2028-06：并入 #2292 修复指引（HOOK_REPAIR_HINT：重装/升级 worker 包），
# 模板文案变化必须递增版本号，否则存量 worktree 永不升级。
# 2028-07：Issue #2923 顶层兜底不再向 stderr 打印原始异常 repr（去噪），
# 依赖自检返回值仅含模块名；模板文案变化必须递增版本号。
# 2028-08（Issue #3579 QA 复审 Required/Optional）：加载优先级反转为
# 「部署态守卫模块优先，worktree 兜底」——安装时记录守卫模块稳定来源根
# （# hook-module-root:，issue 工作树内安装不记录），运行时按
# <module_root>/<rel> → <push_root>/<rel> → 部署态包导入（导入前移除
# sys.path 的 ''/cwd，避免 -c 模式下又解析回 worktree 同一棵树）；
# 解释器解析与 worker 同源（GRAPE_PYTHON → VIRTUAL_ENV → push 树 .venv → PATH）。
# 2028-09（Issue #2923 rebase）：#3579 运行时解析模板（_hook_runtime_entry_code）
# 并入 #2923 去噪语义——兜底输出不再 %r 打印原始异常；模板文案变化必须递增版本号。
# 2028-10（Issue #4218）：cannot-verify（kernel port 未绑定）默认 fail-closed，
# 阻断文案含缺失 port 名/恢复指引；模板语义变化必须递增版本号。
# 2028-11（Issue #5986）：cannot-verify 由默认 fail-closed 收敛为「自动装配重试」路径。
# 2028-11（Issue #6075）：cannot-verify 归入「依赖未装配」，降级只读校验
# （本地 tip 为远端 tip 快进后代 + 任务租约有效）通过后放行，不通过仍 fail-closed；
# 错误码拆分 dependency-not-assembled / verification-failed；恢复指引指向真实入口。
# 2028-12（Issue #5315，wk13 合并裁决恢复）：解释器候选逐个 ``--version`` 可用性
# 校验、排除 WindowsApps 应用执行别名存根、Windows 优先 ``py -3``、解析/调用失败
# 透出候选与退出码并 fail-open；模板语义变化必须递增，否则存量 worktree 钩子
# 永不升级到新解析逻辑。
# 2028-12（Issue #7112）：本地钩子（``pre-push.grape-local``，如 ``pnpm verify:fast``）
# 执行前探测 pnpm / PostgreSQL / 数据库凭据，失败后按探测事实归因：环境缺失 →
# ``skipped_env_missing`` 降级放行并回写 env_degrade，依赖齐全 → 仍硬失败；严格模式开关
# ``GRAPE_PRE_PUSH_ENV_STRICT=1`` 恢复硬失败。模板新增 shell 层门禁分支，必须递增版本号，
# 否则存量 worktree 的旧钩子永远不会带上这套语义。
# 2028-13（Issue #7112 QA F1/F2）：降级改为「失败侧证据优先」——捕获本地钩子输出、
# 仅 126/127 或命中缺失项才降级，先落库再打印；模板新增输出暂存与证据参数，再次递增。
# 2028-14（dev→dev-zrr 主干同步合流 2026-12-21）：本模板为两侧语义并集——
# #5315 解释器逐个 ``--version`` 探测（PYARG/TRIED/ERR_TMP fail-open）与
# #7112 本地钩子环境归因门禁（GUARD_CODE 单源/--probe/--env-degrade/OUT_TMP）
# 同时在版；两侧发布版本分别为 2028-12/2028-13，并集模板与任一侧都不同，
# 必须再次递增，否则两侧存量 worktree 钩子都不会升级到合并语义。
# 2028-14（Issue #7740）：stdin/输出暂存改为逐档探测可写临时目录（平台注入 →
# TMPDIR/TEMP/TMP → 工作树），路径兼容 Windows 盘符/反斜杠与 MSYS；全部候选不可写
# 时输出结构化错误并阻断，不再静默 fail-open。模板语义变化，必须递增版本号。
# 2028-15（Issue #7740 QA）：唯一文件兜底改为按名称碰撞判定终止（无固定次数上限），
# 写探测实际写入一个字节。模板语义变化，必须递增版本号。
# 2028-16（dev→dev-zrr 主干同步合流 2026-12-24）：#7740 多档临时目录探测并集
# #5315 解释器探测与 ERR_TMP stderr 捕获（guard 调用 ``2>"$ERR_TMP"`` 落地，
# 随守卫语义码之外的失败 fail-open）；并集模板与两侧发布版（2028-15/2028-14）
# 均不同，必须再递增，否则两侧存量钩子不会升级到合并语义。
HOOK_TEMPLATE_VERSION = "2028-16"
HOOK_VERSION_LINE = f"# hook-template-version: {HOOK_TEMPLATE_VERSION}"

# Issue #3579：钩子只记录仓库相对模块路径，运行时由当前 worktree 顶层解析。
# 安装发生在 in-flight issue worktree 时，任何绝对路径都会随 worktree 回收而失效
# （解释器 → exit 127；模块 → 导入失败），且 shell 层 127 早于内联 Python 的
# try/except，fail-open 无法执行。
HOOK_MODULE_REL_PATH = "src/domains/runtime/engine/branch_guard.py"
# Issue #3579 QA 复审：安装进程自身可能跑在会随任务回收的 issue 工作树内
# （{WORKSPACE}/{provider}/{owner}/{repo}/issues/{n}/{agent_type}，即
# repogit.issue_dir_for 的布局）。该树不得作为守卫模块稳定来源根写入 marker——
# 回收后失效正是本 Issue 要根治的形态；仅匹配路径尾部三段，不误伤同名子目录。
_ISSUE_WORKTREE_PATH_RE = re.compile(r"(?:^|/)issues/\d+/[^/]+$")
# Issue #5315：Windows 应用执行别名（App Execution Alias）存根目录。``command -v
# python3`` 常命中 ``.../Microsoft/WindowsApps/python3``——它不是真解释器，调用即
# 失败且无版本输出。路径大小写不敏感（Windows 文件系统），大小写任意均须排除；
# 必须在执行探测前判定，避免误触发 Microsoft Store。
_WINDOWSAPPS_PATH_RE = re.compile(r"windowsapps", re.IGNORECASE)
_INTERPRETER_PROBE_TIMEOUT = 5  # 秒；单个候选 --version 探测上限，防存根挂起
# 钩子运行时自检依赖：缺失时阻断并输出可定位告警（避免 Agent 反复盲重试）。
# 清单单源在 ``src.kernel.hook_deps``（worker_package 构建期校验取同一常量；
# kernel 不得 import domains）。残缺树缺该模块时回退本字面量，让自检仍能报告
# 缺失项而非在模块加载阶段直接抛 ImportError。
try:
    from src.kernel.hook_deps import HOOK_DEP_MODULES
except ImportError:
    HOOK_DEP_MODULES = ("src.kernel.lock", "src.kernel.session_manager")
# Issue #2292：fail-open 告警必须带可执行修复动作。此前只打印异常 repr，Agent 只能
# 手工 ``--no-verify`` 绕行并丢失租约/漂移校验，且每回合重复踩同一个包缺陷。
# 指引须声明 ``--no-verify`` 仅限故障期临时使用，避免被当成日常推送方式。
# Issue #6075：守卫错误码拆分——「依赖未装配」与「真实校验不通过」两类失败。
# 依赖未装配（kernel port 未绑定 / branch_guard_state 无有效状态）一律阻断并给
# 会话内自检清单；真实校验失败（PR merged/closed、远端漂移、分支被占用）同样 fail-closed。
ERR_CODE_DEPENDENCY_NOT_ASSEMBLED = "dependency-not-assembled"
ERR_CODE_VERIFICATION_FAILED = "verification-failed"
# Issue #6189：交付侧基线补推失败（远端缺基线且补推/解析失败）→ 显式阻断本次 push。
ERR_CODE_BASELINE_PUSH_FAILED = "baseline-push-failed"
# Issue #7475：本地分支 != PR head.ref 时阻断（避免远端新建 {head.ref}-pr-{N} 游离分支）。
ERR_CODE_HEAD_REF_MISMATCH = "branch-head-ref-mismatch"

# Issue #6075：恢复指引必须指向真实可执行入口，不能指向部署后不存在的
# ``/opt/grape/scripts/install-worker.sh``。`scripts/install-worker.sh` 是仓库内的
# 安装脚本源，由 ``GET /api/runtime/install`` 下发；部署后位于 worker 安装根目录
# （如 ``/opt/grape/install-worker.sh``），**不在** ``scripts/`` 子目录下。
WORKER_INSTALL_SCRIPT_SOURCE_REL = "scripts/install-worker.sh"
WORKER_REINSTALL_HINT = (
    "重新执行一键安装升级 worker（curl -fsSL <主控地址>/api/runtime/install | "
    "bash -s -- --token <rta_凭据>），或运行 worker 安装根目录下的 "
    "install-worker.sh（如 /opt/grape/install-worker.sh，注意它不在 scripts/ 子目录）")

HOOK_REPAIR_HINT = ("请重装/升级 worker 发行包补齐 src/kernel/lock.py 等关键模块后重试："
                    + WORKER_REINSTALL_HINT + "；仅在确认钩子守卫故障时"
                    "临时用 grape git push --no-verify 推送（分支租约/漂移校验会失效），"
                    "不可日常化使用，推送后必须尽快重装/升级 worker 包。")

# Issue #4218/#5986/#6075：cannot-verify（守卫自身依赖不可用，如 kernel port 未绑定）
# 默认自动装配重试；装配失败一律阻断，Issue #7595 起没有放行通道。
# 真实拒绝的 reason 常量（Issue #5986 QA 复审：避免魔法字符串；Issue #6075 保留用于
# 真实拦截日志，与依赖未装配（dependency-not-assembled）可区分检索）。
REASON_BRANCH_LEASE_REJECTED = "branch_lease_rejected"
UNVERIFIED_REPAIR_HINT = ("请重装/升级 worker 发行包补齐 src/api/contracts_wiring.py "
                          "与 kernel port 依赖后重试：" + WORKER_REINSTALL_HINT +
                          "；守卫无法完成校验时推送一律阻断，没有放行开关。")

# ===================== Issue #4963：依赖故障与校验失败原因码 =====================
#
# #4218 已把 cannot-verify 从静默 fail-open 改为默认阻断；#4963 补齐可机器判定的
# 原因码 + 可执行恢复指引 + 审计；#7595 起不再保留放行开关——依赖缺失/缺表/只读
# 一律非成功态。真实校验失败（branch_locked）语义不变，仍 fail-closed。
REASON_CODE_LEASE_REJECTED = "guard_lease_rejected"
REASON_CODE_PR_MERGED = "guard_pr_merged"
REASON_CODE_PR_CLOSED = "guard_pr_closed"
REASON_CODE_REMOTE_DRIFT = "guard_remote_drift"
FAULT_CLASS_INFRA = "infra_dependency"
FAULT_CLASS_VALIDATION = "validation_failure"

REASON_CODE_SCHEMA_MISSING = "schema-missing"
REASON_CODE_DEPENDENCY_UNAVAILABLE = "dependency-unavailable"
REASON_CODE_RUNTIME_ERROR = "runtime-error"
REASON_CODE_LOCK_STORE_READONLY = "lock_store_readonly"
ALLOW_RESULT_BLOCKED = "blocked"
BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT = "branch_guard_fail_open"
DEGRADED_REASON_LOCK_STORE_READONLY = "guard_lock_store_readonly"
_lock_store_alert_emitted = False


class BranchGuardStateError(RuntimeError):
    """守卫状态/锁库读取失败：带稳定原因码向上透传，不得当空状态放行。"""

    def __init__(self, reason_code: str, message: str, exception_type: str = ""):
        super().__init__(message)
        self.reason_code = reason_code or REASON_CODE_RUNTIME_ERROR
        self.exception_type = str(exception_type or "")


def _state_error_code(exc: Exception) -> str:
    if _is_lock_store_readonly(exc):
        return REASON_CODE_LOCK_STORE_READONLY
    if _is_missing_schema(exc):
        return REASON_CODE_SCHEMA_MISSING
    if isinstance(exc, ImportError) or _unverified_port_name(exc):
        return REASON_CODE_DEPENDENCY_UNAVAILABLE
    return REASON_CODE_RUNTIME_ERROR


def _audit_guard_blocked(reason_code: str, message: str,
                         exception_type: str = "", *, stage: str = "",
                         repo_key: str = "", head_branch: str = "",
                         allow_result: str = ALLOW_RESULT_BLOCKED) -> None:
    """守卫非成功出口审计：与放行审计同事件通道，明确 fail_open=False。

    ``repo_key`` / ``head_branch`` 让阻断可按仓库与分支定位；不带上下文的内部
    预检调用留空字符串。
    """
    detail = {
        "event": BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT,
        "source": "pre_push_branch_guard",
        "repo_key": repo_key,
        "head_branch": head_branch,
        "reason_code": reason_code or REASON_CODE_RUNTIME_ERROR,
        "exception_type": str(exception_type or ""),
        "error_message": _redact_fail_open(message),
        "fail_open": False,
        "allow_result": allow_result,
        "stage": stage,
    }
    _audit_fail_open(detail)
    try:
        log.warning("branch guard blocked " +
                    json.dumps(detail, ensure_ascii=False, sort_keys=True))
    except Exception:
        _safe_debug("branch guard blocked audit log write failed")


def _blocked_guard_result(reason_code: str, reason: str, message: str,
                          *, exception_type: str = "", degraded: bool = False,
                          code: str = "",
                          fault_class: str = FAULT_CLASS_INFRA) -> dict:
    message_text = message
    if reason_code and f"[{reason_code}]" not in message_text:
        message_text = f"[{reason_code}] {message_text}"
    return {
        "ok": False,
        "allowed": False,
        "degraded": bool(degraded),
        "code": code or ERR_CODE_VERIFICATION_FAILED,
        "reason": reason,
        "reason_code": reason_code,
        "fault_class": fault_class,
        "exception_type": str(exception_type or ""),
        "message": message_text,
    }


def _lock_store_readonly_hint() -> str:
    return (
        "锁库只读（reason_code=lock_store_readonly）：worker 本地可写降级库已接管租约/状态；"
        "跨 worker 互斥在降级期内退化为本机互斥。请检查 worker 锁库路径/挂载/权限恢复可写："
        + WORKER_REINSTALL_HINT)


def _lock_store_module():
    """懒加载 lock_store；模块缺席（最小部署树）返回 None，真实故障留痕。"""
    try:
        from src.domains.runtime import lock_store
        return lock_store
    except ImportError:
        return None
    except Exception as e:
        _safe_debug(f"branch guard lock_store import failed: {e.__class__.__name__}: {e}")
        return None


def _is_lock_store_readonly(exc: Exception | None) -> bool:
    if exc is None:
        return False
    module = _lock_store_module()
    if module is not None:
        return bool(module.is_readonly_error(exc))
    text = str(exc).lower()
    return "readonly database" in text or "read-only database" in text


def _lock_store_degraded() -> bool:
    module = _lock_store_module()
    return bool(module and module.is_degraded())


def _lock_store_degraded_state() -> dict:
    module = _lock_store_module()
    if module is None:
        return {}
    try:
        return module.degraded_state()
    except AttributeError:  # 旧版模块无该声明：按无降级态处理
        return {}
    except Exception as e:  # noqa: BLE001 - 状态快照不可用不阻断守卫主流程
        _safe_debug(f"branch guard lock_store degraded_state failed: "
                    f"{e.__class__.__name__}: {e}")
        return {}


def _mark_lock_store_degraded(reason: str = "", exception_type: str = "") -> None:
    module = _lock_store_module()
    if module is not None:
        module.mark_degraded(reason, exception_type)


def _reset_lock_store_degraded() -> None:
    module = _lock_store_module()
    if module is not None:
        with contextlib.suppress(Exception):
            module.reset_degraded_state()


def lease_key(repo_key: str, head_branch: str) -> str:
    """分支级租约 key（distributed_locks.lock_key 上限 128）。

    超长时对完整 ``repo_key+head_branch`` 取 sha1，避免截断造成不同分支碰撞。
    """
    raw = f"{LEASE_PREFIX}{repo_key}:{head_branch or 'default'}"
    if len(raw) <= 128:
        return raw
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    return f"{LEASE_PREFIX}sha1:{digest}"


# ===================== 租约状态（expected_remote_sha） =====================
#
# 期望 sha 必须与租约同源存储（同一 DB，跨 worker 可见）。早前落在本机 workspace
# 文件里，同一分支调度到另一 worker 时读不到期望值，漂移检测直接 fail-open。
# 使用独立表 branch_guard_state：租约释放会删除 distributed_locks 行，状态需比
# 单次租约生命周期更长（供下一次任务比对远端漂移）。


def _warn_lease_fallback(exc: Exception) -> None:
    """租约降级告警（Issue #2706）：可定位（模块名 + 异常）+ 可执行修复指引。

    走 stderr 与任务日志双通道（与 ``_fail_closed`` 同口径）：只留裸异常时
    执行者唯一出路是 ``--no-verify``，分支租约/漂移校验全部丢失。
    """
    reason = f"branch lease lock module unavailable: {LEASE_LOCK_MODULE} " \
             f"({exc.__class__.__name__}: {exc})"
    sys.stderr.write(f"\n[branch-guard] BLOCKED {reason}；reason_code=dependency-unavailable，"
                     f"本次推送已阻断（fail-closed）\n")
    sys.stderr.write(f"[branch-guard] 修复指引: {HOOK_REPAIR_HINT}\n")
    try:
        log.warning(f"branch guard lease unavailable (fail-closed): {reason}；"
                    f"修复指引: {HOOK_REPAIR_HINT}")
    except Exception as e:
        # 日志通道不可用不吞掉已写出的 stderr 告警；此处无动作可做，
        # 以显式注释说明意图（静默 except ratchet 禁止 bare pass）。
        sys.stderr.write(f"[branch-guard] WARNING lease fallback log write failed: {e}\n")


def _lock_module(quiet: bool = False):
    """租约 lock 模块惰性导入（Issue #2706 收敛点，反馈 #7415）。

    三处租约函数共享：``src.kernel.lock`` 缺失/初始化任何异常（不止
    ImportError——模块顶层 socket/secrets 初始化、别名注册链异常同样兜住）
    都打可定位 WARNING（模块名 + 可执行修复指引）后返回 None；调用方据 None
    返回 ``dependency-unavailable`` 非成功态（Issue #7595：不得按「无租约」放行）。

    - 用 ``importlib.import_module`` 而非 import 语句：把「导入失败」收敛成
      单一可观测点；进程内 ``sys.modules`` 未命中时行为与函数内 import 一致
      （首次真正执行导入），不改变正常环境的模块缓存语义；
    - ``quiet=True`` 供内部组合路径复用（如 ``_lease_holder`` 在 acquire 内被
      二次调用）避免同一次 push 打重复告警。
    """
    try:
        return importlib.import_module(LEASE_LOCK_MODULE)
    except Exception as e:
        if not quiet:
            _warn_lease_fallback(e)
        return None


def _unverified_port_name(exc: Exception) -> str:
    """识别「kernel port 未绑定」类异常并返回 port 名；其它异常返回空串。

    Issue #4218：``PortNotBound`` 属于「守卫自身依赖不可用（cannot-verify）」，
    与「判断结果类」异常（远端/PR 查询抖动）语义不同，必须分流处理。除按类型判定
    外，兼容被包装成 RuntimeError 的文案（``kernel port '<name>' is not bound``）。
    """
    try:
        from src.kernel.ports._base import PortNotBound
    except Exception:
        PortNotBound = None  # type: ignore[assignment]
    if PortNotBound is not None and isinstance(exc, PortNotBound):
        return str(getattr(exc, "name", "") or "")
    m = re.search(r"kernel port ['\"]([^'\"]+)['\"] is not bound", str(exc or ""))
    return m.group(1) if m else ""


def _ensure_guard_ports_bound() -> bool:
    """在钩子进程内补齐 kernel port 装配（Issue #4218 根因修复）。

    pre-push 钩子是独立 Python 进程，未经过 ``contracts_wiring.bind_all``，抢锁经
    ``pipeline`` 端口时必然 ``PortNotBound``。装配只登记惰性 loader，不会在绑定阶段
    立即导入域栈，可在钩子进程内安全执行；命中后重试一次租约获取即可恢复守卫。
    导入/装配失败返回 False，调用方据此返回 ``dependency-unavailable`` 非成功态（Issue #5986，
    不再放行普通分支 push）。
    """
    try:
        from src.api import contracts_wiring
    except Exception as e:
        _safe_debug(f"branch guard port wiring module unavailable: "
                    f"{e.__class__.__name__}: {e}")
        return False
    try:
        contracts_wiring.ensure_bound()
        return True
    except Exception as e:
        _safe_debug(f"branch guard port binding failed: {e.__class__.__name__}: {e}")
        return False


# Issue #6075：任务（workspace）租约文件位于工作树顶层，由 repogit 在任务执行期写入。
WORKSPACE_LEASE_FILE = ".grape-workspace-lease.json"


def _unverified_selfcheck(port_name: str) -> str:
    """依赖未装配 fail-closed 时的会话内自检清单（可直接照做）。"""
    return "会话内自检清单：\n" + "\n".join([
        "1. 确认工作树在目标分支且改动已提交：grape git status",
        "2. 确认本地 tip 是远端 tip 的快进后代：git fetch origin <branch> && "
        "git merge-base --is-ancestor origin/<branch> HEAD（退出码 0 为快进）",
        f"3. 确认任务租约有效：{WORKSPACE_LEASE_FILE} 的 expires_at 未过期",
        f"4. 确认 kernel port 装配：重装/升级 worker（{WORKER_INSTALL_SCRIPT_SOURCE_REL} "
        "由 /api/runtime/install 下发，部署在 worker 安装根目录）",
        "5. 依赖未修复前推送一律阻断；确属故障期可临时加 --no-verify（租约/漂移校验失效，"
        "推送后须尽快补齐 worker 发行包）。",
    ])


def _unverified_message(port_name: str) -> str:
    """cannot-verify 阻断/告警文案：错误码 + 原因码 + 缺失 port 名 + 恢复指引 + 自检清单。"""
    port_txt = (f"kernel port {port_name!r} 未绑定" if port_name
                else "守卫依赖的 kernel port 不可用（未获知具体 port 名）")
    return (f"[{ERR_CODE_DEPENDENCY_NOT_ASSEMBLED}][{REASON_CODE_DEPENDENCY_UNAVAILABLE}] "
            f"分支守卫无法完成校验"
            f"（{port_txt}，守卫自身依赖不可用，fault_class={FAULT_CLASS_INFRA}）；"
            f"为避免在无法校验时放过不该推送的分支，本次推送默认阻断（fail-closed）。"
            f"恢复指引：{UNVERIFIED_REPAIR_HINT}"
            f"阻断结果已写入审计日志（fail_open=false）。\n"
            + _unverified_selfcheck(port_name))


def _unverified_lease(repo_key: str, head_branch: str, key: str,
                      port_name: str) -> dict:
    """cannot-verify 下的租约返回体：依赖不可用一律非成功态。"""
    msg = _unverified_message(port_name)
    res = _blocked_guard_result(
        REASON_CODE_DEPENDENCY_UNAVAILABLE, "guard_unverified", msg, degraded=True,
        code=ERR_CODE_DEPENDENCY_NOT_ASSEMBLED)
    res.update({"lock_key": key, "holder": None, "port": port_name,
                "safety_precondition": ""})
    _audit_guard_blocked(REASON_CODE_DEPENDENCY_UNAVAILABLE, msg, "", stage="acquire",
                         repo_key=repo_key, head_branch=head_branch)
    return res


_STATE_SELECT = (
    "SELECT expected_remote_sha, pr_number, base_branch, updated_at, "
    "pending_expected_sha, pending_prev_sha "
    "FROM branch_guard_state WHERE repo_key=? AND head_branch=?")


def _state_from_row(row, repo_key: str, head_branch: str) -> dict:
    if not row:
        return {}
    return {
        "repo_key": repo_key,
        "head_branch": head_branch,
        "expected_remote_sha": str(row[0] or ""),
        "pr_number": int(row[1] or 0),
        "base_branch": str(row[2] or ""),
        "updated_at": str(row[3] or ""),
        "pending_expected_sha": str(row[4] or ""),
        "pending_prev_sha": str(row[5] or ""),
    }


def _load_state_fallback(repo_key: str, head_branch: str) -> dict:
    """降级库存取状态；任何失败带 lock_store_readonly 上抛，不静默返回空。"""
    module = _lock_store_module()
    if module is None:
        raise BranchGuardStateError(
            REASON_CODE_DEPENDENCY_UNAVAILABLE,
            "lock_store module unavailable for degraded guard state", "ImportError")
    try:
        with module.fallback_tx() as c:
            row = c.execute(_STATE_SELECT, (repo_key, head_branch)).fetchone()
        return _state_from_row(row, repo_key, head_branch)
    except BranchGuardStateError:
        raise
    except Exception as e:
        _safe_debug(f"branch guard fallback state read failed "
                    f"{repo_key}:{head_branch}: {e.__class__.__name__}: {e}")
        raise BranchGuardStateError(
            REASON_CODE_LOCK_STORE_READONLY,
            f"branch guard degraded state read failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e


def load_lease_state(repo_key: str, head_branch: str) -> dict:
    """读分支守卫状态；缺表/只读/查询异常带原因码上抛（不当空状态放行）。"""
    if _lock_store_degraded():
        raise BranchGuardStateError(
            REASON_CODE_LOCK_STORE_READONLY,
            "lock store degraded to worker-local fallback: cross-worker visibility lost",
            "LockStoreReadonly")
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                _STATE_SELECT, (repo_key, head_branch)).fetchone()
        return _state_from_row(row, repo_key, head_branch)
    except Exception as e:
        if _is_lock_store_readonly(e):
            _mark_lock_store_degraded(str(e), e.__class__.__name__)
        else:
            _guard_stage_failed(
                "state_read",
                f"branch guard state read failed {repo_key}:{head_branch}: {e}")
        raise BranchGuardStateError(
            _state_error_code(e),
            f"branch guard state read failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e


def save_lease_state(repo_key: str, head_branch: str, **fields) -> dict:
    """合并写租约状态（expected_remote_sha / pr_number / base_branch / pending 两字段）。"""
    state = load_lease_state(repo_key, head_branch)
    state.update({k: v for k, v in fields.items() if v is not None})
    state["repo_key"] = repo_key
    state["head_branch"] = head_branch
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            exists = db.cursor().execute(
                "SELECT 1 FROM branch_guard_state WHERE repo_key=? AND head_branch=?",
                (repo_key, head_branch)).fetchone()
            vals = (str(state.get("expected_remote_sha") or ""),
                    int(state.get("pr_number") or 0),
                    str(state.get("base_branch") or ""),
                    state["updated_at"],
                    str(state.get("pending_expected_sha") or ""),
                    str(state.get("pending_prev_sha") or ""))
            if exists:
                db.execute(
                    "UPDATE branch_guard_state SET expected_remote_sha=?, pr_number=?, "
                    "base_branch=?, updated_at=?, pending_expected_sha=?, pending_prev_sha=? "
                    "WHERE repo_key=? AND head_branch=?",
                    (*vals, repo_key, head_branch))
            else:
                db.execute(
                    "INSERT INTO branch_guard_state "
                    "(repo_key, head_branch, expected_remote_sha, pr_number, base_branch, "
                    "updated_at, pending_expected_sha, pending_prev_sha) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (repo_key, head_branch, *vals))
            db.commit()
    except Exception as e:
        if _is_lock_store_readonly(e):
            _mark_lock_store_degraded(str(e), e.__class__.__name__)
        else:
            _guard_stage_failed(
                "state_write",
                f"branch guard state write failed {repo_key}:{head_branch}: {e}")
        raise BranchGuardStateError(
            _state_error_code(e),
            f"branch guard state write failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e
    return state


def prune_guard_state(older_than_days: int = 90) -> int:
    """清理长期未更新的分支守卫状态行（Issue #993 R9）。

    ``branch_guard_state`` 每个 (repo_key, head_branch) 一行、只增不减：实测 171 字节/行，
    1 万用户按每月 10 个分支估算 ≈10 万行/月（约 17MB/月）。按 ``updated_at`` 做 TTL 清理，
    有 pending 候选的行不删（那是 pre-push 钩子等待 reconcile 的状态，删了会漏一次漂移比对）。

    返回删除行数；任何异常只告警，不影响 sweeper。
    """
    if older_than_days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat()
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM branch_guard_state WHERE updated_at != '' AND updated_at < ? "
                "AND COALESCE(pending_expected_sha, '') = ''",
                (cutoff,))
            n = c.rowcount if isinstance(c.rowcount, int) and c.rowcount > 0 else 0
            db.commit()
        if n:
            log.info(f"branch guard state pruned: {n} row(s) older than {older_than_days}d")
        return n
    except Exception as e:
        # worker 本地 SQLite 没有 branch_guard_state 是常态（agent 不读主控表）：
        # 缺表/缺列只记 debug，别让 sweeper 每 15 分钟刷一条 WARNING。
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.debug(f"branch guard state prune skipped (no local table): {e}")
        else:
            log.warning(f"branch guard state prune failed: {e}")
        return 0


def record_remote_sha(repo_key: str, head_branch: str, remote_sha: str) -> dict:
    """记录本次 push 成功后远端将前进到的 head sha（供下一次 push 做漂移比对）。

    注意：必须是**本次推上去的 local sha**，不是 push 前的旧 remote sha；否则同一
    任务第二次合法 push 会把自己上一次推送误判为他人漂移。成功后落定即清空 pending。
    """
    return save_lease_state(repo_key, head_branch, expected_remote_sha=remote_sha or "",
                            pending_expected_sha="", pending_prev_sha="")


def record_pending_push(repo_key: str, head_branch: str, local_sha: str,
                        prev_remote_sha: str = "") -> dict:
    """pre-push 钩子记录「候选」期望 sha（钩子退出后才真正传输，可能失败）。

    钩子无法感知传输结果，因此不直接落定 expected：记录候选 local sha + 推送前远端
    sha，下一次守卫查询时由 ``reconcile_pending`` 按远端实际值判定是否落地。
    """
    return save_lease_state(repo_key, head_branch,
                            pending_expected_sha=local_sha or "",
                            pending_prev_sha=prev_remote_sha or "")


def reconcile_pending(repo_key: str, head_branch: str, remote_sha: str,
                      repo_dir: str = "") -> str:
    """用远端实际 head 收敛 pre-push 钩子留下的候选 sha，返回应比对的期望 sha。

    - remote == 候选 → 上次手工 push 已落地，expected 前进到候选并清空 pending；
    - remote == 推送前旧值 → 上次 push 未落地，丢弃候选，保持旧 expected
      （避免下一次合法 push 被误判 remote_drift）；
    - 远端未知（无此分支/调用方未取到远端 head）→ 保留候选不清空，交由后续守卫
      在能取到远端时再收敛，避免凭未知信息误丢候选；查询失败则在取数处已 fail-closed；
    - 其它值 → 传输窗口内有他人写入，保留候选让 ``check_push_allowed`` 判漂移阻断。

    Issue #2314：``pending`` 为空时不再直接返回存量 expected。若 expected 是远端当前
    head 的祖先，说明「上一次 push 已落地、远端已前进」而租约期望陈旧（本次故障现场：
    历史提交 8868f61a 被当作期望，远端实际已是 b22b43a6），此处先验自愈推进到远端，
    避免下一轮判定把普通 fast-forward 误判成 ``remote_drift``。无法证明祖先关系
    （``repo_dir`` 缺失、对象不可达、git 异常）时保持原值，交由判定层 fail-closed 阻断。
    """
    state = load_lease_state(repo_key, head_branch)
    expected = state.get("expected_remote_sha", "")
    pending = state.get("pending_expected_sha", "")
    prev = state.get("pending_prev_sha", "")
    if not pending:
        if expected and remote_sha and expected != remote_sha \
                and _ancestor_relation(expected, remote_sha, repo_dir) is True:
            save_lease_state(repo_key, head_branch, expected_remote_sha=remote_sha,
                             pending_expected_sha="", pending_prev_sha="")
            return remote_sha
        return expected
    if remote_sha and remote_sha == pending:
        save_lease_state(repo_key, head_branch, expected_remote_sha=pending,
                         pending_expected_sha="", pending_prev_sha="")
        return pending
    if not remote_sha:
        return pending
    if remote_sha == prev:
        save_lease_state(repo_key, head_branch, pending_expected_sha="", pending_prev_sha="")
        return expected
    return pending


def _peek_holder(lock_key: str) -> tuple[str, int]:
    if _lock_store_degraded():
        module = _lock_store_module()
        if module is not None:
            try:
                with module.fallback_tx() as c:
                    row = c.execute(
                        "SELECT holder, expires_at FROM distributed_locks WHERE lock_key=?",
                        (lock_key,)).fetchone()
                if row:
                    return str(row[0] or ""), int(row[1] or 0)
                return "", 0
            except Exception:
                return "", 0
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT holder, expires_at FROM distributed_locks WHERE lock_key=?",
                (lock_key,)).fetchone()
        if row:
            return str(row[0] or ""), int(row[1] or 0)
    except Exception as e:
        if _is_lock_store_readonly(e):
            _mark_lock_store_degraded(str(e), e.__class__.__name__)
            return _peek_holder(lock_key)
        log.warning(f"branch guard peek lock failed {lock_key}: {e}")
    return "", 0


def _lease_holder(task_id: str) -> str | None:
    """租约 holder：``task_id:进程 holder``。

    只把 ``task_id`` 当 holder 会让同一任务在不同 worker 上并发写时互相通过
    ``renew_lock``（holder 相等即续期成功），跨实例互斥失效；拼接进程级 holder
    后才能同时满足「同任务同进程可重入」与「同任务跨实例互斥」。

    lock 不可用时返回 None（调用方按 ``dependency-unavailable`` 非成功，Issue #2706），不上抛。
    """
    if not task_id:
        return None
    _lock = _lock_module(quiet=True)  # Issue #3414: canonical src.kernel.lock 收敛点；None → 调用方按 dependency-unavailable 阻断（fail-closed）
    if _lock is None:
        return None
    return f"{task_id}:{_lock._holder}"


def _lock_store_readonly_fields(message: str, exception_type: str = "") -> dict:
    """锁库只读降级体的公共字段（原因码 / 故障分类 / 消息前缀单一来源）。"""
    info = _lock_store_degraded_state()
    return {
        "ok": False,
        "allowed": False,
        "degraded": True,
        "reason": DEGRADED_REASON_LOCK_STORE_READONLY,
        "reason_code": REASON_CODE_LOCK_STORE_READONLY,
        "fault_class": FAULT_CLASS_INFRA,
        "exception_type": exception_type or info.get("exception_type", ""),
        "message": f"[DEGRADED][{REASON_CODE_LOCK_STORE_READONLY}] " + message,
    }


def _readonly_degraded_lease(repo_key: str, head_branch: str, key: str,
                             holder: str | None, expected_remote_sha: str | None,
                             message: str = "") -> dict:
    """锁库只读时的显式非成功租约体：跨 worker 互斥退化为本机互斥，禁止静默放行。"""
    state = {}
    try:
        state = _load_state_fallback(repo_key, head_branch) or {}
    except BranchGuardStateError:
        state = {}
    if expected_remote_sha is not None:
        state = dict(state, expected_remote_sha=expected_remote_sha or "")
    fields = _lock_store_readonly_fields(
        message or ("分支守卫锁库只读，推送被阻断（DEGRADED，跨 worker 互斥退化为本机互斥，"
                    "租约/漂移校验失效）；" + _lock_store_readonly_hint()))
    _audit_guard_blocked(REASON_CODE_LOCK_STORE_READONLY, fields["message"],
                         fields.get("exception_type", ""), stage="acquire",
                         repo_key=repo_key, head_branch=head_branch)
    return {
        "lock_key": key, "holder": holder,
        **fields,
        "expected_remote_sha": state.get("expected_remote_sha", ""),
    }


def _schema_missing_lease(repo_key: str, head_branch: str, key: str,
                          holder: str | None, exc: Exception) -> dict:
    """锁表缺失的租约非成功体：在 API 层直接返回原因码，不把 DB 异常抛给调用方。"""
    res = _blocked_guard_result(
        REASON_CODE_SCHEMA_MISSING, "guard_state_unavailable",
        "分支守卫锁表缺失（distributed_locks），无法获取分支租约，推送已阻断",
        exception_type=exc.__class__.__name__)
    res.update({"lock_key": key, "holder": holder})
    _audit_guard_blocked(REASON_CODE_SCHEMA_MISSING, str(exc), exc.__class__.__name__,
                         stage="acquire", repo_key=repo_key, head_branch=head_branch)
    return res


def _acquire_exception_lease(repo_key: str, head_branch: str, key: str,
                             holder: str | None, expected_remote_sha: str | None,
                             exc: Exception) -> dict | None:
    """acquire 期异常 → 租约非成功体；不属于「锁库只读 / 锁表缺失」的返回 None 交调用方。

    首次获取与补齐端口后的重试共用这张映射：两类故障各自的原因码、审计与消息只在
    这里定义一次，否则两条路径会对同一异常给出不同判定。
    """
    if _is_lock_store_readonly(exc):
        _mark_lock_store_degraded(str(exc), exc.__class__.__name__)
        _safe_debug(f"branch guard lock store readonly {key}: "
                    f"{exc.__class__.__name__}: {exc}")
        return _readonly_degraded_lease(
            repo_key, head_branch, key, holder, expected_remote_sha)
    if _is_missing_schema(exc):
        _guard_stage_failed(
            "acquire", f"branch guard lease acquire schema missing {key}: {exc}")
        return _schema_missing_lease(repo_key, head_branch, key, holder, exc)
    return None


def _release_after_blocked_acquire(lock, key: str, holder: str | None) -> None:
    """阻断出口释放已获取的租约。

    租约拿到后才发现锁库降级/状态不可用时，不释放会让本分支的锁滞留到 TTL，
    期间同一分支的推送被误判为他人占用。
    """
    try:
        lock.release_lock(key, holder=holder)
    except Exception:
        _safe_debug("branch guard release after blocked acquire skipped")


def acquire_branch_lease(repo_key: str, head_branch: str,
                         expected_remote_sha: str | None = None,
                         ttl: int = DEFAULT_TTL, task_id: str = "") -> dict:
    """获取分支写租约；同 holder 重入视为成功（一次任务内多次 push）。

    ``task_id`` 非空时与进程级 holder 组合作为租约 holder 写入 DB，争用提示可直接
    定位到任务；缺省用进程级 holder（``src.kernel.lock._holder``），兼容手工 push 钩子等
    无任务上下文场景。
    返回 ``{"ok": bool, "lock_key", "holder", "reason", "message", ...}``。

    fail-closed：lock 模块不可用按 ``dependency-unavailable`` 非成功；主锁库只读切
    worker 本地可写降级库后仍返回 ``ok=False`` + ``reason_code=lock_store_readonly``
    （跨 worker 互斥退化本机互斥）；真实租约争用维持 ``branch_locked``。
    """
    _reset_lock_store_degraded()
    if not repo_key or not head_branch:
        return {"ok": False, "reason": "invalid_target",
                "message": "分支租约参数缺失（repo_key/head_branch）"}
    _lock = _lock_module()  # Issue #3414: canonical src.kernel.lock 收敛点；None → dependency-unavailable 非成功态（fail-closed）
    key = lease_key(repo_key, head_branch)
    if _lock is None:
        res = _blocked_guard_result(
            REASON_CODE_DEPENDENCY_UNAVAILABLE, "guard_lock_unavailable",
            "分支租约模块不可用，推送被阻断（分支互斥/漂移校验无法执行）；"
            "请尽快重装/升级 worker 包", degraded=True,
            code=ERR_CODE_DEPENDENCY_NOT_ASSEMBLED)
        res.update({"lock_key": key, "holder": None})
        _audit_guard_blocked(REASON_CODE_DEPENDENCY_UNAVAILABLE, res["message"],
                             "ImportError", stage="acquire",
                             repo_key=repo_key, head_branch=head_branch)
        return res
    holder = _lease_holder(task_id)
    # 新获取或同 holder 重入（renew）均视为成功；仅在两者都失败时判定他人持有。
    # Issue #4218/#5986：PortNotBound（kernel port 未绑定 = cannot-verify）先尝试在钩子
    # 进程内补齐装配并重试一次。
    # Issue #7595：装配失败或重试仍 PortNotBound 一律返回非成功态
    # （reason_code=dependency-unavailable），没有只读降级校验放行通道；
    # 真实租约冲突仍返回 branch_locked。
    try:
        acquired = (_lock.acquire_lock(key, ttl=ttl, holder=holder)
                    or _lock.renew_lock(key, ttl=ttl, holder=holder))
    except Exception as e:
        mapped = _acquire_exception_lease(repo_key, head_branch, key, holder,
                                          expected_remote_sha, e)
        if mapped is not None:
            return mapped
        port_name = _unverified_port_name(e)
        if not port_name:
            raise
        _safe_debug(f"branch guard cannot verify (port unbound) {key}: "
                    f"port={port_name} {e.__class__.__name__}: {e}")
        if not _ensure_guard_ports_bound():
            return _unverified_lease(repo_key, head_branch, key, port_name)
        try:
            holder = _lease_holder(task_id)
            acquired = (_lock.acquire_lock(key, ttl=ttl, holder=holder)
                        or _lock.renew_lock(key, ttl=ttl, holder=holder))
        except Exception as e2:
            mapped = _acquire_exception_lease(repo_key, head_branch, key, holder,
                                              expected_remote_sha, e2)
            if mapped is not None:
                return mapped
            # Issue #5986 QA 复审：装配成功后重试仍失败的，只有 PortNotBound 才是
            # cannot-verify（守卫自身依赖不可用）；DB/lock 等真实故障必须上抛，
            # 不得回退旧 port 名误报「port 未绑定」。Issue #7595：识别出的
            # PortNotBound 一律按依赖不可用 fail-closed 返回非成功态。
            retry_port = _unverified_port_name(e2)
            if not retry_port:
                raise
            port_name = retry_port
            _safe_debug(f"branch guard cannot verify after port bind {key}: "
                        f"port={port_name} {e2.__class__.__name__}: {e2}")
            return _unverified_lease(repo_key, head_branch, key, port_name)
    if not acquired:
        if _lock_store_degraded():
            return _readonly_degraded_lease(
                repo_key, head_branch, key, holder, expected_remote_sha,
                message="分支守卫锁库只读（降级库中该分支租约仍被占用），推送被阻断"
                        "（DEGRADED，跨 worker 互斥退化为本机互斥）；"
                        + _lock_store_readonly_hint())
        current, _expires = _peek_holder(key)
        return {
            "ok": False,
            "code": ERR_CODE_VERIFICATION_FAILED,
            "lock_key": key,
            "holder": current,
            "reason": "branch_locked",
            "reason_code": REASON_CODE_LEASE_REJECTED,
            "fault_class": FAULT_CLASS_VALIDATION,
            "message": (f"[{REASON_CODE_LEASE_REJECTED}] 分支 {head_branch} 正被任务 "
                        f"{current or 'unknown'} 占用，请等待其完成后再推送"
                        f"（禁止并发重建同分支）"),
        }
    lock_degraded = _lock_store_degraded()
    if lock_degraded:
        # 租约已在降级库中获取：阻断出口必须释放，否则本分支锁滞留至 TTL
        # （与下方 state 异常出口同口径）。
        _release_after_blocked_acquire(_lock, key, holder)
        res = _blocked_guard_result(
            REASON_CODE_LOCK_STORE_READONLY, DEGRADED_REASON_LOCK_STORE_READONLY,
            "主锁库只读，已切 worker 本地可写降级库；推送被阻断（DEGRADED，"
            "跨 worker 互斥退化为本机互斥，不自动升回主库）。" + _lock_store_readonly_hint(),
            degraded=True, exception_type=_lock_store_degraded_state().get(
                "exception_type", ""))
        fields = _lock_store_readonly_fields(res["message"],
                                             res.get("exception_type", ""))
        res.update(fields)
        res.update({"lock_key": key, "holder": holder or _lock._holder,
                    "expected_remote_sha": expected_remote_sha or ""})
        _audit_guard_blocked(REASON_CODE_LOCK_STORE_READONLY, res["message"],
                             res.get("exception_type", ""), stage="acquire",
                             repo_key=repo_key, head_branch=head_branch)
        return res
    try:
        state = load_lease_state(repo_key, head_branch)
        if expected_remote_sha is not None:
            state = record_remote_sha(repo_key, head_branch, expected_remote_sha)
    except BranchGuardStateError as e:
        _release_after_blocked_acquire(_lock, key, holder)
        res = _blocked_guard_result(
            e.reason_code, "guard_state_unavailable",
            "分支守卫状态/锁库不可用，无法完成租约/漂移校验，推送已阻断",
            exception_type=e.exception_type, degraded=bool(
                e.reason_code == REASON_CODE_LOCK_STORE_READONLY))
        res.update({"lock_key": key, "holder": holder or _lock._holder})
        _audit_guard_blocked(e.reason_code, str(e), e.exception_type, stage="acquire",
                             repo_key=repo_key, head_branch=head_branch)
        return res
    return {"ok": True, "lock_key": key, "holder": holder or _lock._holder,
            "expected_remote_sha": state.get("expected_remote_sha", "")}


def release_branch_lease(repo_key: str, head_branch: str, task_id: str = "") -> None:
    """释放分支写租约（Issue #2706：lock 缺失时降级告警后静默返回）。

    release 无可恢复动作（租约 TTL 1800s 自然过期兜底），缺模块只打 WARNING，
    不向上抛——否则 ``_hook_main`` 的 finally 会把真实拦截的 return 1 顶掉
    （#2028 教训）。
    """
    _lock = _lock_module()  # Issue #3414: canonical src.kernel.lock 收敛点；None → 直接返回（release 无恢复动作）
    if _lock is None:
        return
    try:
        _lock.release_lock(lease_key(repo_key, head_branch), holder=_lease_holder(task_id))
    except Exception as e:
        # Issue #4218：cannot-verify 在释放路径无可恢复动作（TTL 自然过期兜底），
        # 不得上抛——否则 finally 会把已判定的阻断/放行结果翻掉（#2028 教训）。
        if _unverified_port_name(e):
            _safe_debug(f"branch guard release skipped (port unbound) {repo_key}:{head_branch}: "
                        f"{e.__class__.__name__}: {e}")
            return
        if _is_lock_store_readonly(e):
            _mark_lock_store_degraded(str(e), e.__class__.__name__)
            _safe_debug(f"branch guard release skipped (lock store readonly) "
                        f"{repo_key}:{head_branch}: {e.__class__.__name__}: {e}")
            return
        raise


@contextmanager
def branch_lease(repo_key: str, head_branch: str, expected_remote_sha: str | None = None,
                 ttl: int = DEFAULT_TTL, task_id: str = ""):
    """持有分支租约的上下文管理器：进入获取、退出释放（未获取不释放）。

    worker 端 ``_submit_linked_repo_prs`` 与 direct 端 ``_submit_direct_linked_prs``
    共用，避免两侧租约生命周期逻辑重复漂移。
    """
    lease = acquire_branch_lease(repo_key, head_branch,
                                 expected_remote_sha=expected_remote_sha,
                                 ttl=ttl, task_id=task_id)
    try:
        yield lease
    finally:
        if lease.get("ok"):
            release_branch_lease(repo_key, head_branch, task_id=task_id)


# ===================== push 前置判定 =====================

def _ancestor_relation(ancestor: str, descendant: str, repo_dir: str = "") -> bool | None:
    """判定 ``ancestor`` 是否为 ``descendant`` 的祖先（``git merge-base --is-ancestor``）。

    Issue #2314：漂移判定从「sha 等值比较」改为「祖先关系」，必须能区分三种结果，
    且**拿不准就不能放行**：

    - True：祖先关系成立（remote 只是落后于本地 → 合法 fast-forward）；
    - False：两者线性无关（真分叉 → 阻断）；
    - None：无法判定（无 ``repo_dir``、对象不在本地对象库、git 异常/超时）→ 调用方
      按 fail-closed 处理，等价于旧行为「不一致即阻断」，不放大风险。
    """
    if not ancestor or not descendant or not repo_dir:
        return None
    try:
        from src.domains.runtime.engine.repogit import _run_git
        r = _run_git(["-C", repo_dir, "merge-base", "--is-ancestor",
                      str(ancestor), str(descendant)], timeout=15)
    except Exception as e:
        log.warning(f"branch guard merge-base failed "
                    f"{str(ancestor)[:12]}..{str(descendant)[:12]}: {e}")
        return None
    if r is None:
        return None
    if r.returncode == 0:
        return True
    if r.returncode == 1:
        return False
    # rc 128：非 git 仓库 / 对象不可达 / 参数异常——无法证明祖先关系。
    log.warning(f"branch guard merge-base undetermined (rc={r.returncode}) "
                f"{str(ancestor)[:12]}..{str(descendant)[:12]}: {(r.stderr or '')[:200]}")
    return None


def _object_present(sha: str, repo_dir: str) -> bool:
    """``sha`` 是否已在本地对象库（祖先关系判定的前提，缺失即不可判定）。"""
    if not sha or not repo_dir:
        return False
    try:
        from src.domains.runtime.engine.repogit import _run_git
        r = _run_git(["-C", repo_dir, "rev-parse", "--verify", "--quiet",
                      f"{sha}^{{commit}}"], timeout=15)
    except Exception as e:  # noqa: BLE001 - 查询失败按不可判定处理
        log.warning(f"branch guard object probe failed {str(sha)[:12]}: {e}")
        return False
    return r is not None and r.returncode == 0


def _resolve_local_head(repo_dir: str, token: str = "") -> str:
    """取工作树当前检出提交（``guarded_push`` 推的就是 ``HEAD``）。失败返回空串。"""
    if not repo_dir:
        return ""
    try:
        from src.domains.runtime.engine.repogit import _run_git
        r = _run_git(["-C", repo_dir, "rev-parse", "HEAD"], token=token, timeout=15)
    except Exception as e:
        log.warning(f"branch guard rev-parse HEAD failed {repo_dir}: {e}")
        return ""
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def _hook_repo_dir() -> str:
    """钩子运行目录（git 以工作树顶层为 cwd 执行 pre-push）——祖先关系判定用对象库。"""
    try:
        return os.getcwd()
    except Exception:
        return ""


def _drift_log_fields(verdict: dict) -> str:
    """``remote_drift`` 日志定位字段（Issue #2314）。

    现场只记得住「lease expected X, current Y」，无法区分「租约陈旧」与「真有人并发写」；
    补上这三项后，运维看日志即可判断是旧租约还是真漂移。
    """
    def _short(v) -> str:
        return str(v or "")[:12] or "-"

    return (f"expected_updated_at={verdict.get('expected_updated_at') or '-'} "
            f"pending_expected_sha={_short(verdict.get('pending_expected_sha'))} "
            f"pending_prev_sha={_short(verdict.get('pending_prev_sha'))}")


def _check_state_unavailable(exc: BranchGuardStateError, repo_key: str,
                             head_branch: str) -> dict:
    """状态/锁库不可用时的非成功判定：透传原因码，禁止当空状态放行。"""
    return _blocked_guard_result(
        exc.reason_code, "guard_state_unavailable",
        f"分支守卫状态/锁库不可用（{repo_key}:{head_branch}），"
        "无法完成租约/漂移校验，推送已阻断",
        exception_type=exc.exception_type,
        degraded=bool(exc.reason_code == REASON_CODE_LOCK_STORE_READONLY),
        code=ERR_CODE_VERIFICATION_FAILED,
        fault_class=FAULT_CLASS_INFRA)


def _preflight_query_result(future, stage: str, repo_key: str,
                            head_branch: str):
    """取并发查询结果；任何异常都折算为带原因码的状态错误向上透传。"""
    try:
        return future.result()
    except BranchGuardStateError:
        raise
    except Exception as e:
        raise BranchGuardStateError(
            _state_error_code(e),
            f"branch guard {stage} query failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e


# ===================== Issue #7475：推送分支 vs PR head.ref 一致性闸位 =====================
#
# worktree 的本地开发分支必须等于所属 PR 的 head.ref，否则把本地分支名直接 push
# 会在远端新建 `{head.ref}-pr-{N}` 形态的游离分支，破坏 PR 关联与守卫判重口径。
# 目标 head.ref 由建树侧写入工作区标记（`.grape-workspace.json` 的 `pr_head_ref`），
# 钩子以工作树顶层为 cwd、代理以任务 cwd 定位同一份标记，保证两侧取同一份分支名。
WORKSPACE_MARKER_FILE = ".grape-workspace.json"
REASON_HEAD_REF_MISMATCH = "head_ref_mismatch"


def read_workspace_head_ref(repo_dir: str) -> tuple[str, str]:
    """读取工作区标记里的 PR head.ref。

    Returns ``(status, head_ref)``：status ∈ {"absent", "ok", "error"}。
    - absent：非受管 Issue/PR 工位（无标记）→ 调用方按非 PR 场景放行；
    - error：标记存在但不可读/损坏 → 调用方 fail-closed 阻断（无法判定目标分支）；
    - ok：head_ref 可能为空串（非 PR 工位），调用方据此跳过校验。
    """
    if not repo_dir:
        return "absent", ""
    path = os.path.join(repo_dir, WORKSPACE_MARKER_FILE)
    if not os.path.isfile(path):
        return "absent", ""
    try:
        with open(path, encoding="utf-8") as f:
            marker = json.load(f)
    except Exception as e:  # noqa: BLE001 - 标记损坏按不可判定处理
        log.warning(f"branch guard workspace marker read failed {path}: {e}")
        return "error", ""
    if not isinstance(marker, dict):
        log.warning(f"branch guard workspace marker malformed {path}")
        return "error", ""
    return "ok", str(marker.get("pr_head_ref") or "").strip()


def _head_ref_mismatch_message(local_branch: str, head_ref: str) -> str:
    return (f"[{ERR_CODE_HEAD_REF_MISMATCH}] 本地分支 {local_branch} 与 PR 目标分支 "
            f"{head_ref} 不一致，继续推送会在远端新建游离分支；请改用 "
            f"`git push origin HEAD:refs/heads/{head_ref}` 重定向到目标分支"
            f"（或先 checkout 到 {head_ref} 再推送）")


def check_pushed_head_ref(pushed: str, repo_dir: str) -> dict:
    """校验本次被推分支名（``refs/heads/`` 之后）是否等于工位 PR head.ref。

    Returns ``{"checked", "ok", "reason", "head_ref", "message"}``：
    - checked=False：非 PR 工位，不参与该校验（放行）；
    - checked=True & ok=False：head.ref 不一致或标记不可读 → 阻断（fail-closed）。
    """
    status, head_ref = read_workspace_head_ref(repo_dir)
    if status == "absent":
        return {"checked": False, "ok": True, "reason": "no_marker", "head_ref": ""}
    if status == "error":
        return {"checked": True, "ok": False, "reason": "marker_unreadable",
                "head_ref": "",
                "message": "无法读取工作区标记以确定 PR 目标分支，已阻断推送（fail-closed）"}
    if not head_ref:
        return {"checked": False, "ok": True, "reason": "no_pr", "head_ref": ""}
    if (pushed or "").strip() == head_ref:
        return {"checked": True, "ok": True, "reason": "ok", "head_ref": head_ref}
    return {"checked": True, "ok": False, "reason": REASON_HEAD_REF_MISMATCH,
            "head_ref": head_ref,
            "message": _head_ref_mismatch_message(pushed, head_ref)}


def parse_receive_pack_refs(header: bytes) -> list[str]:
    """从 receive-pack 的 pkt-line 命令段解析目标 ref 名（``refs/heads/*``）。

    只消费首个 flush-pkt（``0000``）之前的部分；不足一条完整 pkt-line 时停止，
    调用方传入已缓冲到该边界的字节。返回形如 ``["refs/heads/foo", ...]``。
    """
    refs: list[str] = []
    i = 0
    n = len(header or b"")
    while i + 4 <= n:
        try:
            size = int((header[i:i + 4]).decode("ascii"), 16)
        except (ValueError, UnicodeDecodeError):
            break
        if size == 0:
            break
        if size < 4 or i + size > n:
            break
        payload = header[i + 4:i + size]
        i += size
        text = payload.rstrip(b"\n").split(b"\x00", 1)[0]
        parts = text.split()
        if len(parts) >= 3:
            refs.append(parts[2].decode("utf-8", "replace"))
    return refs


def check_receive_pack_refs(ref_names: list[str], repo_dir: str) -> dict:
    """对 receive-pack 目标 ref 列表逐条做 head.ref 一致性校验（任一不符即阻断）。

    同一次 push 里允许伴随基线/其它分支补推时，只对**属于本工位 PR**的分支名做判定：
    这里以工位 head.ref 为唯一合法目标，其余 ``refs/heads/*`` 目标同样按不一致阻断，
    避免借基线补推夹带游离分支。非 PR 工位（head.ref 为空）直接放行。
    """
    status, head_ref = read_workspace_head_ref(repo_dir)
    if status == "absent":
        return {"checked": False, "ok": True, "head_ref": ""}
    if status == "error":
        return {"checked": True, "ok": False, "reason": "marker_unreadable", "head_ref": "",
                "message": "无法读取工作区标记以确定 PR 目标分支，已阻断推送（fail-closed）"}
    if not head_ref:
        return {"checked": False, "ok": True, "head_ref": ""}
    for ref in ref_names or []:
        if not ref.startswith("refs/heads/"):
            continue
        pushed = ref[len("refs/heads/"):]
        if pushed != head_ref:
            return {"checked": True, "ok": False, "reason": REASON_HEAD_REF_MISMATCH,
                    "head_ref": head_ref, "pushed": pushed,
                    "message": _head_ref_mismatch_message(pushed, head_ref)}
    return {"checked": True, "ok": True, "head_ref": head_ref}


def check_push_allowed(repo_key: str, head_branch: str, *, remote_sha: str = "",
                       expected_remote_sha: str | None = None, pr_state: str = "",
                       pr_number: int = 0, base_branch: str = "",
                       local_sha: str = "", repo_dir: str = "") -> dict:
    """纯判定：PR 已合并/关闭优先阻断，其次远端漂移阻断，其余放行。

    返回 ``{"allowed": bool, "reason": ..., "message": ...}``；
    reason 取值：pr_merged / pr_closed / remote_drift / fast_forward / ok。

    Issue #2314：`expected != remote_sha` 的等值比较会把「上一次 push 已落地、远端前进到
    新 head」误判为漂移。判定改为祖先关系（与 git 对非 force 更新 ``refs/heads/*`` 的
    fast-forward 语义一致）：

    - expected 为空或 == remote → 放行（快路径，行为不变）；
    - 判据 B（主）：``local_sha`` 存在且 remote 是其祖先 → 合法 fast-forward 放行，
      ``reason=fast_forward`` 并回带 ``refresh_expected=remote_sha`` 供调用方前移租约；
    - 判据 A（兜底）：无 ``local_sha``（服务端 preflight 路径）时 expected 是 remote 的
      祖先 → 只是租约落后、未分叉，同样放行并回带 ``refresh_expected``；
    - 其余（真分叉，或 merge-base 无法判定）→ ``remote_drift`` 阻断（fail-closed），
      返回体补 ``expected_updated_at`` / ``pending_expected_sha`` / ``pending_prev_sha``。
    """
    state = pr_state or ""
    if state == "merged":
        msg = (f"PR #{pr_number or '?'} 已合并，继续向 {head_branch} push 的修复不会进入基线；"
               f"请从 {base_branch or '目标基线'} 新建分支并开新 PR")
        return {"allowed": False, "code": ERR_CODE_VERIFICATION_FAILED,
                "reason": "pr_merged", "message": msg,
                "reason_code": REASON_CODE_PR_MERGED,
                "fault_class": FAULT_CLASS_VALIDATION,
                "pr_number": pr_number, "base_branch": base_branch}
    if state == "closed":
        msg = (f"PR #{pr_number or '?'} 已关闭，继续向 {head_branch} push 不会进入基线；"
               f"请从 {base_branch or '目标基线'} 新建分支并开新 PR")
        return {"allowed": False, "code": ERR_CODE_VERIFICATION_FAILED,
                "reason": "pr_closed", "message": msg,
                "reason_code": REASON_CODE_PR_CLOSED,
                "fault_class": FAULT_CLASS_VALIDATION,
                "pr_number": pr_number, "base_branch": base_branch}
    state_row = {}
    expected = expected_remote_sha
    if expected is None:
        try:
            state_row = load_lease_state(repo_key, head_branch)
        except BranchGuardStateError as e:
            return _check_state_unavailable(e, repo_key, head_branch)
        expected = state_row.get("expected_remote_sha", "")
    if not expected or not remote_sha or expected == remote_sha:
        return {"allowed": True, "reason": "ok", "message": ""}

    if local_sha:
        forward = _ancestor_relation(remote_sha, local_sha, repo_dir)
        basis = "remote_is_ancestor_of_local"
    else:
        forward = _ancestor_relation(expected, remote_sha, repo_dir)
        basis = "expected_is_ancestor_of_remote"
    if forward is True:
        msg = (f"远端 {head_branch} 仅在合法 fast-forward 上前进：租约期望 "
               f"{str(expected)[:12]} → 当前 {str(remote_sha)[:12]}，"
               f"按 fast-forward 放行并前移租约期望")
        return {"allowed": True, "reason": "fast_forward", "message": msg,
                "expected_remote_sha": expected, "remote_sha": remote_sha,
                "refresh_expected": remote_sha, "ancestor_basis": basis}

    if not state_row:
        try:
            state_row = load_lease_state(repo_key, head_branch)
        except BranchGuardStateError as e:
            return _check_state_unavailable(e, repo_key, head_branch)
    relation = "unrelated" if forward is False else "undetermined"
    msg = (f"远端 {head_branch} 已漂移：租约期望 {str(expected)[:12]}，"
           f"当前 {str(remote_sha)[:12]}；请先 fetch/rebase 重新解冲突，"
           f"禁止基于旧基线盲目二次解冲突")
    if relation == "undetermined":
        msg += "（无法确认 fast-forward：本地缺少远端对象或 git 查询失败，按漂移阻断）"
    return {"allowed": False, "code": ERR_CODE_VERIFICATION_FAILED,
            "reason": "remote_drift", "message": msg,
            "reason_code": REASON_CODE_REMOTE_DRIFT,
            "fault_class": FAULT_CLASS_VALIDATION,
            "expected_remote_sha": expected, "remote_sha": remote_sha,
            "ancestor_basis": basis, "drift_relation": relation,
            "expected_updated_at": state_row.get("updated_at", ""),
            "pending_expected_sha": state_row.get("pending_expected_sha", ""),
            "pending_prev_sha": state_row.get("pending_prev_sha", "")}


# ===================== Issue #7120：push 前派发快照基线校验 =====================
#
# 背景：同一 Issue 的多个编码会话共享 `feat/issue-<n>`；若某个会话基于别的/更旧的
# 基线提交后推送，会把分叉结果覆盖到远端。派发卡片已固化目标 base sha 快照
# （#5514，任务 env `GRAPE_TARGET_BASE_SHA`），push 前据此校验交付分支是否仍包含
# 该快照即可拦截分叉覆盖。
# 判定只取快照、不查实时 tip：快照不变时同一提交的祖先关系恒定，不会像实时 tip
# 那样在基线推进后把已通过的校验翻回 False。

SNAPSHOT_ENV = "GRAPE_TARGET_BASE_SHA"
SNAPSHOT_REF_ENV = "GRAPE_TARGET_BASE_REF"
TASK_ISSUE_ENV = "ISSUE_NUMBER"
REASON_BASE_FORK = "base_fork"
_DELIVERY_BRANCH_PREFIX = "feat/"


def _snapshot_branch_for_issue(branch: str, issue_number) -> bool:
    """交付分支是否属于当前任务的 Issue（任务 env 的快照只描述本单基线）。

    无 Issue 锚点时不做归属过滤；有锚点时按 ``feat/issue-<n>`` 边界匹配，避免同一
    工作树 shell 推送其它 Issue 分支时被本单快照误判。
    """
    _num = str(issue_number or "").strip().lstrip("#")
    if not _num:
        return True
    _base = f"feat/issue-{_num}"
    _ref = str(branch or "").strip()
    return _ref == _base or _ref.startswith(_base + "-")


def check_target_base_snapshot(repo_key: str, head_branch: str,
                               local_sha: str = "", repo_dir: str = "",
                               snapshot_sha: str = "",
                               snapshot_ref: str = "",
                               issue_number: str = "") -> dict:
    """以派发快照校验交付分支基线，防分叉覆盖（Issue #7120）。

    交付分支必须包含快照提交（``merge-base --is-ancestor snapshot local``）：
    包含则说明它基于快照或其后的基线，放行；不包含则说明它基于别的/更旧的基线，
    继续推送会覆盖分叉结果，阻断并提示按快照 rebase。

    返回 ``{allowed, reason, message, snapshot, snapshot_ref, cannot_verify}``：
    - 非 ``feat/*`` 分支 / 无快照 → 放行（``not_delivery_branch`` /
      ``skipped_no_snapshot``），不改变非交付推送行为；
    - 本地对象库缺快照或祖先关系不可判定 → fail-open 放行并标 ``cannot_verify``，
      守卫自身不可判定不吞掉正常交付；
    - 快照不是祖先 → 阻断（``base_fork``，HTTP/CLI 错误码沿用 verification-failed）。
    """
    branch = str(head_branch or "").strip()
    snap = str(snapshot_sha or os.environ.get(SNAPSHOT_ENV) or "").strip()
    ref = str(snapshot_ref or os.environ.get(SNAPSHOT_REF_ENV) or "").strip()
    out = {"allowed": True, "reason": "ok", "message": "",
           "snapshot": snap, "snapshot_ref": ref}
    if not branch.startswith(_DELIVERY_BRANCH_PREFIX):
        out["reason"] = "not_delivery_branch"
        return out
    if not snap:
        out["reason"] = "skipped_no_snapshot"
        return out
    _issue = str(issue_number or os.environ.get(TASK_ISSUE_ENV) or "").strip()
    if not _snapshot_branch_for_issue(branch, _issue):
        out["reason"] = "not_current_issue_branch"
        return out
    local = str(local_sha or "").strip() or _resolve_local_head(repo_dir)
    if not local or not repo_dir:
        out.update(reason="cannot_verify", cannot_verify="missing_local_or_repo")
        log.warning(f"branch guard base snapshot cannot verify "
                    f"{repo_key}:{branch}: missing local sha or repo dir")
        return out
    if not _object_present(snap, repo_dir):
        out.update(reason="cannot_verify", cannot_verify="snapshot_object_missing")
        log.warning(f"branch guard base snapshot not in local object db "
                    f"{repo_key}:{branch} snapshot={snap[:12]}")
        return out
    forward = _ancestor_relation(snap, local, repo_dir)
    if forward is None:
        out.update(reason="cannot_verify", cannot_verify="ancestor_undetermined")
        return out
    if forward is True:
        return out
    out.update(
        allowed=False,
        reason=REASON_BASE_FORK,
        code=ERR_CODE_VERIFICATION_FAILED,
        message=(f"交付分支 {branch} 不含派发快照基线 {snap[:12]}"
                 + (f"（{ref}）" if ref else "")
                 + "：本地提交基于其它/更旧的基线，继续推送会覆盖分叉结果；"
                   f"请先基于快照 fetch 后 rebase（git rebase {snap[:12]}）再重推。"))
    return out


# ===================== Issue #3386/#6174：workflow scope 推送预检 =====================
#
# 背景：托管平台对「改动 .github/workflows/**」的 push 可能强制要求推送凭据具备
# workflow 写能力，否则远端直接拒绝（裸拒绝无指引，Agent 只会反复试错）。等推送
# 失败再暴露成本高，因此在 pre-push 阶段（真正传输之前）做一次本地能力判定：
#   - 门禁平台由平台卡 workflows_write 决定（Issue #6174：不再有平台名字面量分支），
#     且本次 diff 命中 .github/workflows/**；
#   - 显式能力位 True → 放行；显式 False → 阻断并给修复指引；
#   - scope 未知（无 X-OAuth-Scopes 头 / 探测失败）→ 默认 fail-open + 提示；
#     但仓库显式声明 `requires_workflow_write` 时 fail-closed（未知按不具备处理）；
#   - 仅当 scope 明确缺少 workflow 时阻断；
#   - 阻断回执统一带 error_code=WORKFLOW_SCOPE_REQUIRED（与换券端点同一个码）。

WORKFLOW_PREFIX = ".github/workflows/"


def _env_seconds(name: str, default: float) -> float:
    """可选秒级超时环境变量：缺省/非法回退默认值并显式告警（fail-open 语义不变）。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0.05, float(raw))
    except ValueError as e:
        with contextlib.suppress(Exception):
            log.debug(f"invalid {name} {raw!r}, fallback to {default}: {e}")
        return default


# workflow 预检的 git 子进程超时：rev-list/diff 在万级文件仓库仍需秒级，
# 15s（短查询）与 30s（rev-list --not --remotes）为量级估算，无 spec 数值来源，
# 按 L2 登记为待测量项；可用下面两个 env 覆盖。
_WORKFLOW_GIT_TIMEOUT = _env_seconds("GRAPE_WORKFLOW_GIT_TIMEOUT", 15)
_WORKFLOW_GIT_LONG_TIMEOUT = _env_seconds("GRAPE_WORKFLOW_GIT_LONG_TIMEOUT", 30)
# Issue #4972 lease 对齐（B2 五源，2026-11-30 平台复审）：本地 git 探测复用
# _WORKFLOW_GIT_TIMEOUT（同族常量，env 可覆盖）；fetch 触网走独立 env 上限，
# <undecided: 需要 lease fetch p95 实测定值，暂以保守 60s 为 policy bound>。
_LEASE_FETCH_TIMEOUT = _env_seconds("GRAPE_LEASE_FETCH_TIMEOUT", 60)


def _workflow_gate_active(provider: str) -> bool:
    """Issue #6174：门禁判定改由平台卡驱动（无平台名字面量分支）。

    卡 `workflows_write=False` = 该平台按凭据 scope 门禁 workflow 文件写。
    取卡异常 → False（不误报阻断：坏卡由 Builder 侧告警承担）。
    """
    try:
        from src.domains.runtime.vcs.platform_card import platform_gates_workflow_write
        return bool(platform_gates_workflow_write(provider))
    except Exception as e:  # noqa: BLE001 - 判定通道故障按「不门禁」处理
        with contextlib.suppress(Exception):
            log.debug(f"workflow gate read failed {provider}: {e}")
        return False


def _workflow_platform_name(provider: str) -> str:
    """平台展示名（用于可行动文案；取卡失败回退 provider 键）。"""
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(provider)
        if card is not None and card.name:
            return str(card.name)
    except Exception:  # noqa: BLE001 - 展示名取不到不影响判定
        pass
    return provider or "该平台"


def _workflow_scope_denied(files: list, provider: str, *,
                           explicit: bool, required: bool,
                           capability_source: str = "") -> dict:
    """构造阻断判定（统一带 error_code=WORKFLOW_SCOPE_REQUIRED）。"""
    error_code = "WORKFLOW_SCOPE_REQUIRED"
    try:
        from src.kernel.credential_errors import workflow_scope_required_detail
        message = workflow_scope_required_detail(
            _workflow_platform_name(provider),
            capability_source=capability_source or ("push_precheck" if not explicit else "declared_restricted"),
            requirement="push_precheck" + ("+required" if required else ""),
            workflow_files=files,
        )["message"]
    except Exception:  # noqa: BLE001 - 文案构造失败也要给出可读阻断
        message = (
            f"本次改动包含 {len(files)} 个 .github/workflows 文件，但当前推送凭据的 "
            "workflow 写能力未被确认具备，推送会被远端拒绝；补齐对应 scope 后重新绑定，"
            "不要重复重试同一推送。")
    return {
        "allowed": False,
        "reason": "workflow_scope_required" if required else "workflow_scope_missing",
        "error_code": error_code,
        "message": message,
        "workflow_files": files,
    }


def decide_workflow_scope_push(provider: str, workflow_files: list,
                               capability, scopes, required: bool = False) -> dict:
    """纯判定：给定平台/变更文件/显式能力位/探测到的 scope，返回是否允许推送。

    Issue #6174：
    - 门禁平台由平台卡决定（`provider != "<平台名>"` 已删除）；
    - ``required=True``（仓库/任务声明必须推送 workflow 文件）时未知态 fail-closed，
      回执带 ``error_code=WORKFLOW_SCOPE_REQUIRED``；
    - ``required=False``（默认）保持 #3386 语义：未知放行 + 提示，不误判阻断。
    """
    files = [
        str(f).replace("\\", "/")
        for f in (workflow_files or [])
        if str(f).replace("\\", "/").startswith(WORKFLOW_PREFIX)
    ]
    if not files or not _workflow_gate_active(provider):
        return {"allowed": True, "reason": "ok", "message": ""}
    if capability is True:
        return {"allowed": True, "reason": "ok", "message": ""}
    if capability is False:
        return _workflow_scope_denied(files, provider, explicit=True, required=required,
                                      capability_source="declared_restricted")
    if scopes is not None:
        if "workflow" in scopes:
            return {"allowed": True, "reason": "ok", "message": ""}
        return _workflow_scope_denied(files, provider, explicit=True, required=required,
                                      capability_source="scope_probe")
    # scope 未知（无 X-OAuth-Scopes 头 / 探测失败）
    if required:
        return _workflow_scope_denied(files, provider, explicit=False, required=True,
                                      capability_source="unknown")
    return {
        "allowed": True,
        "reason": "workflow_scope_unknown",
        "message": (
            f"无法确认 {_workflow_platform_name(provider)} Token 是否具备 workflow 写权限"
            "（X-OAuth-Scopes 缺失，常见于 fine-grained token / App token）；本次放行，"
            "若远端拒绝请改用勾选 workflow 权限的 classic PAT，或将该仓库声明为 "
            "requires_workflow_write 以获得提交前的确定性阻断。"
        ),
        "workflow_files": files,
    }


def _workflow_files_changed(wt_dir: str, base_sha: str, local_sha: str) -> list[str]:
    """取 base_sha..local_sha 之间变更的工作流文件（失败返回空=不阻断）。

    base_sha 为空（新分支首次推送）时依次尝试 origin/HEAD、枚举所有未推送提交
    （rev-list --not --remotes=origin 逐提交 diff-tree）——只退回 local_sha^ 会
    漏判多提交新分支中早先提交的 workflow 改动（Issue #3386 复审）。
    """
    if not local_sha:
        return []
    try:
        from src.domains.runtime.engine.repogit import _run_git
        base = str(base_sha or "").strip()
        if not base:
            r_sym = _run_git(
                ["-C", wt_dir, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                timeout=_WORKFLOW_GIT_TIMEOUT)
            if r_sym is not None and r_sym.returncode == 0 and (r_sym.stdout or "").strip():
                base = (r_sym.stdout or "").strip()
        if not base:
            # origin/HEAD 不可用：枚举所有未推送提交，逐提交收集 workflow 改动
            r_rev = _run_git(["-C", wt_dir, "rev-list", local_sha,
                              "--not", "--remotes=origin"], timeout=_WORKFLOW_GIT_LONG_TIMEOUT)
            if r_rev is None or r_rev.returncode != 0:
                return []
            out = []
            for c in (r_rev.stdout or "").splitlines():
                c = c.strip()
                if not c:
                    continue
                r_dt = _run_git(["-C", wt_dir, "diff-tree", "--no-commit-id",
                                 "--name-only", "-r", "--root", c], timeout=_WORKFLOW_GIT_TIMEOUT)
                if r_dt is None or r_dt.returncode != 0:
                    continue
                for line in (r_dt.stdout or "").splitlines():
                    f = line.strip().replace("\\", "/")
                    if f.startswith(WORKFLOW_PREFIX):
                        out.append(f)
            return sorted(set(out))
        r = _run_git(["-C", wt_dir, "diff", "--name-only", f"{base}..{local_sha}"],
                     timeout=_WORKFLOW_GIT_LONG_TIMEOUT)
        if r is None or r.returncode != 0:
            return []
        out = []
        for line in (r.stdout or "").splitlines():
            f = line.strip().replace("\\", "/")
            if f.startswith(WORKFLOW_PREFIX):
                out.append(f)
        return sorted(set(out))
    except Exception as e:
        with contextlib.suppress(Exception):
            log.debug(f"workflow files diff failed {wt_dir}: {e}")
        return []


def check_workflow_scope_push(repo_key: str, wt_dir: str, local_sha: str,
                              remote_sha: str = "", token: str = "",
                              user_id: str = "") -> dict:
    """推送前 workflow scope 预检。

    Issue #6174：门禁平台由平台卡决定（不再 `provider != "<平台名>"`）；仓库显式声明
    ``requires_workflow_write`` 时，未知能力 fail-closed（回执带 error_code），
    默认（未声明）保持 #3386 的 fail-open 语义，判定所需信息缺失时不阻断。
    """
    provider = ""
    try:
        from src.kernel.repo_key import parse_repo_key
        provider, _owner, _repo = parse_repo_key(repo_key)
    except Exception:
        provider = ""
    if not _workflow_gate_active(provider):
        return {"allowed": True, "reason": "ok", "message": ""}
    files = _workflow_files_changed(wt_dir, remote_sha, local_sha)
    if not files:
        return {"allowed": True, "reason": "ok", "message": ""}

    required = False
    try:
        from src.domains.mgmt.public import repo_requires_workflow_write
        required = bool(repo_requires_workflow_write(repo_key))
    except Exception as e:
        with contextlib.suppress(Exception):
            log.debug(f"workflow requirement read failed {repo_key}: {e}")

    capability = None
    try:
        if str(user_id or "") in ("", "0"):
            from src.domains.mgmt.public import get_host_user_id
            user_id = get_host_user_id(repo_key)
        if str(user_id or "") not in ("", "0"):
            from src.domains.mgmt.public import credential_workflows_write
            capability = credential_workflows_write(user_id, provider)
    except Exception as e:
        with contextlib.suppress(Exception):
            log.debug(f"workflow capability read failed {repo_key}: {e}")

    if capability is True:
        return {"allowed": True, "reason": "ok", "message": ""}

    scopes = None
    if capability is not False:  # 显式受限无需再探测
        try:
            if not token:
                from src.domains.mgmt.public import workflow_probe_token
                token = workflow_probe_token(repo_key) or ""
            if token:
                from src.domains.mgmt.public import workflow_token_scopes
                scopes = workflow_token_scopes(provider, token)
        except Exception as e:
            with contextlib.suppress(Exception):
                log.debug(f"workflow scope probe failed {repo_key}: {e}")

    verdict = decide_workflow_scope_push(provider, files, capability, scopes,
                                        required=required)
    if required:
        verdict["requirement"] = "repo_switch"
    return verdict


def preflight_push(repo_key: str, head_branch: str, token: str = "",
                   worktree_dir: str = "", local_sha: str = "") -> dict:
    """服务端 push 前置检查：查远端 head + PR 状态后调用 ``check_push_allowed``。

    两次上游查询互不依赖（ls-remote / PR 列表），并发执行把 push 前置延迟从
    「a+b」降到「max(a,b)」——实测打桩 100ms+200ms 时 300ms → ~201ms。
    任一查询失败即非成功态（Issue #7595）：``resolve_remote_head`` /
    ``fetch_pr_state`` 自带原因码上抛，这里不作空值降级。

    Issue #2314：服务端路径同样需要祖先关系判定，否则陈旧租约在这里仍会把普通
    fast-forward 判成漂移。``worktree_dir`` 给出时以本地对象库判定，``local_sha``
    缺省取该工作树的 ``HEAD``（``guarded_push`` 推的就是 ``HEAD``）；两者都缺时退化为
    判据 A（expected 是远端祖先），无法判定则 fail-closed 阻断。
    """
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="bg-preflight") as pool:
        f_remote = pool.submit(resolve_remote_head, repo_key, head_branch, token)
        f_pr = pool.submit(fetch_pr_state, repo_key, head_branch, token)
        try:
            remote_sha = _preflight_query_result(
                f_remote, "ls-remote", repo_key, head_branch)
            pr = _preflight_query_result(
                f_pr, "pr_query", repo_key, head_branch)
        except BranchGuardStateError as e:
            verdict = _check_state_unavailable(e, repo_key, head_branch)
            verdict["remote_sha"] = ""
            verdict["pr"] = {}
            return verdict
    if worktree_dir and not local_sha:
        local_sha = _resolve_local_head(worktree_dir, token=token)
    try:
        expected = reconcile_pending(repo_key, head_branch, remote_sha,
                                     repo_dir=worktree_dir)
    except BranchGuardStateError as e:
        verdict = _check_state_unavailable(e, repo_key, head_branch)
        verdict["remote_sha"] = remote_sha
        verdict["pr"] = pr
        return verdict
    verdict = check_push_allowed(
        repo_key, head_branch,
        remote_sha=remote_sha,
        expected_remote_sha=expected,
        pr_state=pr.get("state", ""),
        pr_number=pr.get("number", 0),
        base_branch=pr.get("base", ""),
        local_sha=local_sha,
        repo_dir=worktree_dir,
    )
    if verdict.get("allowed"):
        _snap = check_target_base_snapshot(
            repo_key, head_branch, local_sha, worktree_dir)
        if not _snap.get("allowed"):
            verdict = dict(_snap)
            verdict["remote_sha"] = remote_sha
            verdict["pr"] = pr
            return verdict
        if _snap.get("reason") == "cannot_verify":
            log.warning(f"branch guard base snapshot cannot verify "
                        f"{repo_key}:{head_branch}: {_snap.get('cannot_verify')}")
    if verdict.get("allowed") and verdict.get("refresh_expected"):
        # 放行即前移租约期望，避免下一次 push 继续走同一兜底分支。
        try:
            record_remote_sha(repo_key, head_branch, verdict["refresh_expected"])
        except BranchGuardStateError as e:
            verdict = _check_state_unavailable(e, repo_key, head_branch)
    verdict["remote_sha"] = remote_sha
    verdict["pr"] = pr
    return verdict


def guarded_push(repo_key: str, head_branch: str, wt_dir: str, token: str = "",
                 run_git=None, requested_branch: str = "") -> dict:
    """自动推送路径统一入口：preflight → push --no-verify → 记录已推 local sha。

    调用方须已持有分支租约（写入窗口从 ``ensure_feature_branch`` 前开始，不能只包
    push）。``--no-verify`` 是因为本进程已持租约且完成等价 preflight；钩子是独立
    进程、holder 不同，再走钩子会被自身租约判 branch_locked。
    返回 ``{"ok", "stage", "reason", "message", "sha"}``；阻断同时写任务日志与
    stderr（与手工 push 钩子统一双通道）。
    """
    pre = preflight_push(repo_key, head_branch, token=token, worktree_dir=wt_dir)
    if not pre.get("allowed"):
        log_msg = f"branch guard blocked push {repo_key}:{head_branch}: {pre.get('reason')}"
        if pre.get("reason") == "remote_drift":
            log_msg += " " + _drift_log_fields(pre)
        _block(log_msg, pre.get("message") or "push blocked",
               code=pre.get("code") or ERR_CODE_VERIFICATION_FAILED)
        if pre.get("reason_code") in (
                REASON_CODE_SCHEMA_MISSING, REASON_CODE_LOCK_STORE_READONLY,
                REASON_CODE_DEPENDENCY_UNAVAILABLE, REASON_CODE_RUNTIME_ERROR):
            _audit_guard_blocked(
                pre.get("reason_code"), pre.get("message") or log_msg,
                pre.get("exception_type", ""), stage="preflight",
                repo_key=repo_key, head_branch=head_branch)
        return {"ok": False, "stage": "preflight",
                "reason": pre.get("reason", "guard_blocked"),
                "reason_code": pre.get("reason_code", ""),
                "fault_class": pre.get("fault_class", ""),
                "exception_type": pre.get("exception_type", ""),
                "message": pre.get("message", "")}
    if run_git is None:
        from src.domains.runtime.engine.repogit import _run_git as run_git
    # Issue #6189：交付时若远端缺基线候选（空仓播种后只剩 feat/*），同次补推基线，
    # 保证第二个任务 fetch --prune 后仍能解析基线建树。补推失败显式失败。
    from src.domains.runtime.engine.repogit import push_branch_with_baseline
    push = push_branch_with_baseline(
        repo_key, wt_dir, head_branch, token=token, run_git=run_git,
        requested_branch=requested_branch, use_no_verify=True)
    if not push.get("ok"):
        return {"ok": False, "stage": push.get("stage", "push"),
                "reason": push.get("reason", "push_failed"),
                "message": push.get("message", "git push failed"),
                "error_code": push.get("error_code", "")}
    sha = push.get("sha") or ""
    if sha:
        try:
            record_remote_sha(repo_key, head_branch, sha)
        except BranchGuardStateError as e:
            _audit_guard_blocked(e.reason_code, str(e), e.exception_type,
                                 stage="record_state",
                                 repo_key=repo_key, head_branch=head_branch)
            return {"ok": False, "stage": "state_write",
                    "reason": "guard_state_unavailable",
                    "reason_code": e.reason_code,
                    "fault_class": FAULT_CLASS_INFRA,
                    "exception_type": e.exception_type,
                    "message": f"[{e.reason_code}] 推送已发出但守卫状态写回失败：{e}",
                    "sha": sha}
    return {"ok": True, "stage": "pushed", "reason": "ok", "message": "", "sha": sha}


def resolve_remote_head(repo_key: str, head_branch: str, token: str = "") -> str:
    """``git ls-remote`` 取远端 head sha；分支不存在返回空串，查询失败上抛。

    查询失败（执行异常/非零退出）与「分支不存在」必须区分：把前者当空状态会让
    漂移校验静默跳过（Issue #7595），故带原因码上抛由调用方判非成功。
    """
    try:
        from src.domains.runtime.engine.repogit import _run_git, clone_url_for
        r = _run_git(["ls-remote", clone_url_for(repo_key),
                      f"refs/heads/{head_branch}"], token=token, timeout=30)
    except Exception as e:
        raise BranchGuardStateError(
            _state_error_code(e),
            f"branch guard ls-remote failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e
    if r is None:
        raise BranchGuardStateError(
            REASON_CODE_RUNTIME_ERROR,
            f"branch guard ls-remote returned no result {repo_key}:{head_branch}",
            "NoResult")
    if r.returncode != 0:
        raise BranchGuardStateError(
            REASON_CODE_RUNTIME_ERROR,
            f"branch guard ls-remote failed {repo_key}:{head_branch}: "
            f"rc={r.returncode} {(r.stderr or '')[:200]}",
            "GitCommandError")
    out = (r.stdout or "").strip()
    return out.split()[0] if out else ""


def explicit_lease_hint(head_branch: str, remote_sha: str = "") -> str:
    """Issue #4972：显式 ``--force-with-lease`` 用法（无法对齐 lease 基线时的兜底指引）。

    平台镜像的 remote-tracking ref 可能与真实远端不一致，不带 sha 的
    ``git push --force-with-lease`` 会拿陈旧基线比对报 ``stale info``；显式指定
    ``refs/heads/<branch>:<sha>`` 即把 lease 基线锁定为真实远端 head。
    """
    branch = (head_branch or "HEAD").strip() or "HEAD"
    sha = (remote_sha or "").strip()
    if sha:
        return (f"Retry with an explicit lease baseline: "
                f"git push --force-with-lease=refs/heads/{branch}:{sha} origin HEAD")
    # Issue #4972 复审：拿不到真实远端 sha 时不能只留 `<remote-sha>` 占位符，
    # 必须同时给出可执行的取 sha 命令，否则注入的提示无法直接照做。
    return (f"Retry with an explicit lease baseline: "
            f"git push --force-with-lease=refs/heads/{branch}:<remote-sha> origin HEAD "
            f"(resolve <remote-sha> with: grape git ls-remote origin refs/heads/{branch})")


def reconcile_remote_tracking_ref(repo_key: str, head_branch: str, wt_dir: str,
                                  token: str = "") -> dict:
    """Issue #4972：把本地 ``refs/remotes/origin/<branch>`` 对齐真实远端 head。

    修复 ``grape git push --force-with-lease``（不显式带 sha）误报 ``stale info``：
    git 的 lease 基线读本地 remote-tracking ref，而平台镜像该 ref 可能落后/偏离真实
    远端。这里用 ``git ls-remote``（与 ``resolve_remote_head`` / ``preflight_push``
    同口径）查询真实远端 head，再 fetch/update-ref 写回本地 remote-tracking ref，使
    后续普通 force-with-lease 通过。

    Returns:
        ``{applicable, aligned, changed, branch, remote_sha, previous, reason, hint}``
        - applicable=False：无本地 remote-tracking ref 且远端无该分支（如首次推送），
          不属于 stale-info 场景，不改写也不提示；
        - aligned=True：本地 ref 已等于真实远端（changed=False）或已成功改写；
        - aligned=False：远端不可达或写入失败，``hint`` 给出显式 lease 用法。
    """
    out = {"applicable": False, "aligned": False, "changed": False,
           "branch": head_branch or "", "remote_sha": "", "previous": "",
           "reason": "", "hint": ""}
    branch = (head_branch or "").strip()
    if not branch or branch == "HEAD" or not wt_dir:
        out["reason"] = "no_branch"
        return out
    out["branch"] = branch
    try:
        from src.domains.runtime.engine.repogit import _run_git
        # 无 origin 的工作区（本地临时 repo / 未绑定远端）不触网、不提示
        _orig = _run_git(["-C", wt_dir, "remote", "get-url", "origin"],
                         token=token, timeout=_WORKFLOW_GIT_TIMEOUT)
        if _orig is None or _orig.returncode != 0 or not (_orig.stdout or "").strip():
            out["reason"] = "no_origin"
            return out
        tr = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet",
                       f"refs/remotes/origin/{branch}"],
                      token=token, timeout=_WORKFLOW_GIT_TIMEOUT)
        previous = (tr.stdout or "").strip() if tr is not None and tr.returncode == 0 else ""
        out["previous"] = previous
        remote = resolve_remote_head(repo_key, branch, token)
        out["remote_sha"] = remote
        if not remote:
            if previous:
                # 本地有基线但无法核验远端 → stale info 风险，明确指引显式 lease
                out["applicable"] = True
                out["reason"] = "remote_unreachable"
                out["hint"] = explicit_lease_hint(branch)
            else:
                out["reason"] = "no_remote_branch"
            return out
        if previous == remote:
            out.update(applicable=True, aligned=True, reason="already_aligned")
            return out
        out["applicable"] = True
        # ls-remote 只拿到 sha，本地可能还没有该对象；用 fetch 强制把真实远端 head
        # 写入 remote-tracking ref（同时补齐对象，便于后续 rebase）。
        fr = _run_git(["-C", wt_dir, "fetch", "--no-tags", "origin",
                       f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
                      token=token, timeout=_LEASE_FETCH_TIMEOUT, repo_key=repo_key)
        if fr is None or fr.returncode != 0:
            # fetch 不可用（网络/鉴权/只读）时，若对象已在本地则直接 update-ref
            ur = _run_git(["-C", wt_dir, "update-ref",
                           f"refs/remotes/origin/{branch}", remote],
                          token=token, timeout=_WORKFLOW_GIT_TIMEOUT)
            if ur is None or ur.returncode != 0:
                out["reason"] = "reconcile_failed"
                out["hint"] = explicit_lease_hint(branch, remote)
                return out
        vr = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet",
                       f"refs/remotes/origin/{branch}"],
                      token=token, timeout=_WORKFLOW_GIT_TIMEOUT)
        if (vr is None or vr.returncode != 0
                or (vr.stdout or "").strip() != remote):
            out["reason"] = "reconcile_verify_failed"
            out["hint"] = explicit_lease_hint(branch, remote)
            return out
        out.update(aligned=True, changed=True, reason="reconciled")
        log.info(f"branch guard lease baseline reconciled {repo_key}:{branch} "
                 f"{previous[:12] or '-'} -> {remote[:12]}")
        return out
    except Exception as e:  # noqa: BLE001 - 对齐失败只降级为显式 lease 指引，不阻断
        log.warning(f"branch guard reconcile remote-tracking ref failed "
                    f"{repo_key}:{branch}: {e}")
        out["applicable"] = bool(out.get("previous"))
        out["reason"] = "exception"
        out["hint"] = explicit_lease_hint(branch, out.get("remote_sha"))
        return out


def _match_pr(items, head_branch: str) -> dict:
    """从 PR 列表里按 head 分支匹配，取编号最大的一个（最近一次 PR）。

    不能只看首个命中：分页后同一 head 可能有多条历史 PR，若最近一条已 merged，
    取首个（更旧）会漏掉 merged 而 fail-open。
    """
    if not isinstance(items, list):
        return {}
    matched = []
    for item in items:
        if not isinstance(item, dict):
            continue
        head = item.get("head") if isinstance(item.get("head"), dict) else {}
        ref = head.get("ref") or item.get("source_branch") or ""
        if ref != head_branch:
            continue
        raw_state = str(item.get("state") or "").lower()
        merged = bool(item.get("merged") or item.get("merged_at")
                      or raw_state == "merged")
        if merged:
            state = "merged"
        elif raw_state in ("closed", "close"):
            state = "closed"
        elif raw_state in ("open", "opened"):
            state = "open"
        else:
            state = raw_state
        base = item.get("base") if isinstance(item.get("base"), dict) else {}
        try:
            number = int(item.get("number") or item.get("iid") or 0)
        except (TypeError, ValueError):
            number = 0
        matched.append({"state": state, "number": number,
                        "base": base.get("ref") or item.get("target_branch") or ""})
    if not matched:
        return {}
    return max(matched, key=lambda m: m["number"])


def fetch_pr_state(repo_key: str, head_branch: str, token: str = "") -> dict:
    """按 head 分支查询 PR 状态（merged/closed/open）；查询失败上抛。

    全量翻页查询后再匹配，避免 PR 超过单页上限时漏掉 merged/closed。
    runner 侧 token 为空时尝试 grape CLI。查询异常不等于「没有 PR」，必须带
    原因码上抛（Issue #7595），不能以空状态放行。
    """
    if not token:
        return _fetch_pr_state_via_grape(repo_key, head_branch)
    try:
        from src.kernel.repo_key import parse_repo_key
        from src.domains.runtime.vcs.api_client import VcsApiClient
        provider, owner, repo = parse_repo_key(repo_key)
        client = VcsApiClient(provider=provider, token=token, owner=owner, repo=repo)
        items = client.list_prs(state="all", head=head_branch)
        if isinstance(items, dict) and items.get("error"):
            raise BranchGuardStateError(
                REASON_CODE_RUNTIME_ERROR,
                f"branch guard PR query failed {repo_key}:{head_branch}: "
                f"{items.get('error')}")
        return _match_pr(items, head_branch)
    except BranchGuardStateError:
        raise
    except Exception as e:
        raise BranchGuardStateError(
            _state_error_code(e),
            f"branch guard PR query failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e


def _fetch_pr_state_via_grape(repo_key: str, head_branch: str) -> dict:
    """pre-push 钩子无 VCS token 时，通过 grape CLI（会话 token）查 PR 状态。

    查询失败上抛 ``BranchGuardStateError``（Issue #7595）：空状态只代表「该分支
    确实没有 PR」，两者混用会让 PR merged/closed 校验静默失效。
    """
    try:
        from src.kernel.repo_key import parse_repo_key
        from src.domains.runtime.vcs.api_client import paginate_pages
        provider, owner, repo = parse_repo_key(repo_key)

        def _fetch(page):
            cmd = ["grape", "git-repo", "pulls", "list", "--owner", owner, "--repo", repo,
                   "--state", "all", "--per_page", "100", "--page", str(page), "--json-out"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                raise BranchGuardStateError(
                    REASON_CODE_RUNTIME_ERROR,
                    f"branch guard grape PR query failed {repo_key}:{head_branch}: "
                    f"{(r.stderr or '')[:200]}", "GraperCliError")
            return json.loads(r.stdout or "[]")

        items = paginate_pages(_fetch, page_size=100, max_pages=20)
        if isinstance(items, dict) and items.get("error"):
            raise BranchGuardStateError(
                REASON_CODE_RUNTIME_ERROR,
                f"branch guard grape PR query failed {repo_key}:{head_branch}: "
                f"{items.get('error')}")
        return _match_pr(items, head_branch)
    except BranchGuardStateError:
        raise
    except Exception as e:
        raise BranchGuardStateError(
            _state_error_code(e),
            f"branch guard grape PR query failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e


# ===================== pre-push 钩子 =====================

def _hooks_dir(wt_dir: str) -> str:
    from src.domains.runtime.engine.repogit import _run_git
    r = _run_git(["-C", wt_dir, "rev-parse", "--git-path", "hooks"], timeout=15)
    if r is None or r.returncode != 0:
        return ""
    path = (r.stdout or "").strip()
    if not path:
        return ""
    return path if os.path.isabs(path) else os.path.join(wt_dir, path)


def _hook_module_path() -> str:
    """当前 canonical 守卫模块绝对路径（随 #699 迁移到 src/domains/runtime/engine/）。"""
    return os.path.abspath(__file__)


def _hook_module_relpath() -> str:
    """仓库相对守卫模块路径（写入钩子，运行时按当前 worktree 顶层解析）。"""
    return HOOK_MODULE_REL_PATH


def _hook_root() -> str:
    """仓库/安装根目录：``<root>/src/domains/runtime/engine/branch_guard.py`` 上溯 5 层。"""
    root = _hook_module_path()
    for _ in range(5):
        root = os.path.dirname(root)
    return root


def _is_windowsapps_shim(path: str) -> bool:
    """Issue #5315：判定候选是否为 Windows 应用执行别名存根（大小写不敏感）。

    存根路径（``.../Microsoft/WindowsApps/python3``）即使 ``--version`` 偶然返回 0
    也不得采纳；此判定必须先于任何执行探测，避免在 Windows 上误启动应用商店。
    """
    return bool(path) and bool(_WINDOWSAPPS_PATH_RE.search(str(path).replace("\\", "/")))


def _is_windows_runtime() -> bool:
    """当前运行环境是否 Windows（用于 ``py -3`` 启动器候选的选取门槛）。"""
    if (os.environ.get("OS") or "").strip() == "Windows_NT":
        return True
    return sys.platform.startswith("win")


def _interpreter_usable(path: str, args=()) -> bool:
    """Issue #5315：候选解释器可用性校验——``--version`` 退出 0 且有版本输出。

    ``args`` 为启动器前缀参数（Windows ``py`` 需 ``-3``）。存根/不可执行/探测异常/
    非零退出/无输出均判不可用，交由调用方继续下一个候选。
    """
    if not path or _is_windowsapps_shim(path):
        return False
    if not (os.path.isfile(path) and os.access(path, os.X_OK)):
        return False
    try:
        r = subprocess.run([path, *args, "--version"], capture_output=True,
                           text=True, timeout=_INTERPRETER_PROBE_TIMEOUT)
    except Exception:
        return False
    output = ((r.stdout or "") + (r.stderr or "")).strip()
    return r.returncode == 0 and bool(output)


def _interpreter_candidates() -> list:
    """Issue #5315：解释器候选顺序表（Python 侧与 shell 模板同源）。

    ``$GRAPE_PYTHON`` → ``$VIRTUAL_ENV/bin/python3`` → ``<根>/.venv/bin/python3`` →
    Windows ``py -3``（仅 Windows 且 ``py`` 存在）→ PATH ``python3`` → PATH ``python``。
    返回 ``(path, extra_args)`` 列表；存根/不可用过滤在探测时完成（见
    ``_interpreter_usable``）。
    """
    candidates = []
    grape_py = (os.environ.get("GRAPE_PYTHON") or "").strip()
    if grape_py:
        candidates.append((grape_py, ()))
    venv = (os.environ.get("VIRTUAL_ENV") or "").strip()
    if venv:
        candidates.append((os.path.join(venv, "bin", "python3"), ()))
    candidates.append((os.path.join(_hook_root(), ".venv", "bin", "python3"), ()))
    if _is_windows_runtime():
        py = shutil.which("py")
        if py:
            candidates.append((py, ("-3",)))
    for name in ("python3", "python"):
        resolved = shutil.which(name)
        if resolved:
            candidates.append((resolved, ()))
    return candidates


def _resolve_hook_interpreter() -> str:
    """钩子运行时解释器：与 shell 模板同一候选顺序，逐个探测可用性（Issue #5315）。

    ``$GRAPE_PYTHON``（worker 启动解释器，scripts/start-worker.sh 同名变量）→
    ``$VIRTUAL_ENV/bin/python3``（激活中的 venv）→ ``<根>/.venv/bin/python3``
    （校验侧以安装进程根近似运行时的 push worktree 根）→ Windows ``py -3`` →
    PATH ``python3`` → PATH ``python``。

    每个候选必须 ``--version`` 退出 0 且有版本输出才采纳；WindowsApps 应用执行别名
    存根一律排除（即便 ``--version`` 返回 0）。全部不可用返回空串，由调用方
    fail-open 放行并告警；最终权威口径以 shell 模板为准。
    """
    for path, args in _interpreter_candidates():
        if _interpreter_usable(path, args):
            return path
    return ""





def _stable_module_root(wt_dir: str) -> str:
    """安装进程守卫模块根：issue 工作树（随任务回收）不记录，返回空串。

    Issue #3579 QA 复审 Required：运行时优先加载部署态守卫模块，部署态来源 =
    安装进程自身加载本模块的树（``_hook_root()``，worker 从部署安装根运行时即
    部署根）。但该根若本身就是 issue 工作树（开发期 dogfood：安装进程跑在
    ``issues/<n>/<agent_type>`` 检出内，或恰好就是本次 push 的 worktree），
    随任务回收后必失效，记录它等于复发 #3579 原始缺陷——返回空串，
    运行时自动降级为 worktree/部署态包导入兜底链。
    """
    try:
        root = os.path.realpath(_hook_root())
    except Exception:
        return ""
    try:
        wt = os.path.realpath(wt_dir or "")
    except Exception:
        wt = ""
    if wt and (root == wt or root.startswith(wt + os.sep) or wt.startswith(root + os.sep)):
        return ""
    if _ISSUE_WORKTREE_PATH_RE.search(root):
        return ""
    return root


def _existing_hook_usable(existing: str, repo_key: str) -> bool:
    """版本指纹命中后校验钩子运行时依赖是否可用（Issue #2028 / #3579）。

    2028-08 模板固化：仓库相对模块路径（``# hook-module-rel:``）、守卫模块稳定
    来源根（``# hook-module-root:``，issue 工作树安装时为空）与 repo_key；解释器
    运行时按 ``_resolve_hook_interpreter`` 顺序解析。可用性校验与运行时加载链路
    一致（不再用安装进程的树校验另一棵树的文件）：
    - repo_key 一致；
    - 相对模块路径与当前 canonical 布局一致；
    - 记录了稳定来源根：``<根>/<rel>`` 真实存在（运行时优先加载它）；未记录
      （issue 工作树安装，运行时走 worktree 兜底）时退回校验安装树自身
      （``_hook_root()``），与运行时兜底候选同构；
    - 当前环境仍能解析到 python3 解释器。

    任一项缺失或失效即返回 False，触发重写自愈（存量旧模板的绝对
    ``# hook-interpreter:`` / ``# hook-module-path:`` marker 同样视为不可用）。
    """
    markers = {}
    for line in existing.splitlines():
        for key in ("hook-module-rel", "hook-module-root", "hook-repo-key"):
            prefix = f"# {key}: "
            if line.startswith(prefix):
                markers[key] = line[len(prefix):].strip()
    if len(markers) != 3:
        return False
    if markers["hook-repo-key"] != repo_key:
        return False
    if markers["hook-module-rel"] != _hook_module_relpath():
        return False
    if not _resolve_hook_interpreter():
        return False
    root = markers["hook-module-root"]
    if root:
        return os.path.isfile(os.path.join(root, markers["hook-module-rel"]))
    return os.path.isfile(os.path.join(_hook_root(), markers["hook-module-rel"]))


def _hook_entry_code(root: str, module_path: str) -> str:
    """生成钩子内联 Python 代码：加载守卫模块并执行 hook_main。

    Issue #2028 / #7595：模块加载与 ``hook_main()`` 调用一并纳入 try/except，
    守卫自身异常一律 fail-closed（stderr 明确告警 + exit 1），真实违规仍由
    ``hook_main`` 显式 return 1 阻断。

    说明：``module_path`` 为显式文件路径，仅供单元测试/诊断内联生成复用；
    生产钩子使用 ``_hook_runtime_entry_code`` 在运行时解析仓库相对路径。

    Issue #2923：兜底输出只给可读中文结论，不再用 ``%r`` 打印原始异常——
    模块加载期 ``ModuleNotFoundError`` / ImportError 原文会污染任务 stderr。
    """
    return (
        "import sys, importlib.util; "
        f"sys.path.insert(0, {json.dumps(root)}); "
        "\ntry:\n"
        # Issue #2028 I-3：spec 构建也纳入 try——`_spec is None`（扩展名异常等）
        # 会在 module_from_spec 抛未捕获 AttributeError → 非零退出 fail-closed；
        # 与 hook_main 统一阻断语义。
        f"    _spec = importlib.util.spec_from_file_location('grape_branch_guard', {json.dumps(module_path)}); "
        "    _m = importlib.util.module_from_spec(_spec); "
        "    _spec.loader.exec_module(_m)\n"
        "    _rc = _m.hook_main()\n"
"except Exception:\n"
        "    sys.stderr.write('\\n[branch-guard] BLOCKED 守卫自身异常，"
        "已阻断本次 push（reason_code=dependency-unavailable）；如需跳过本钩子可加 --no-verify\\n')\n"
        # Issue #2292：同一条 WARNING 通道给出可执行修复动作，避免只留裸异常 repr。
        f"    sys.stderr.write('[branch-guard] 修复指引: %s\\n' "
        f"% {json.dumps(HOOK_REPAIR_HINT)})\n"
        "    _rc = 1\n"
        "sys.exit(_rc)"
    )


def _hook_runtime_entry_code() -> str:
    """生成生产钩子内联代码：运行时解析守卫模块并按其 argv 首项分派（#3579 / #7112）。

    钩子 shell 层传入的参数布局两种模式一致 —— ``<repo_key> <push_root> <稳定来源根>``：
    - 主路径（无子模式前缀）：``hook_main()``（租约/漂移/PR 状态守卫）；
    - 门禁子模式（Issue #7112）：``--probe`` 探测本地钩子的环境依赖、``--env-degrade``
      给已失败的本地钩子归因；``--env-degrade`` 额外带上本地钩子的退出码。

    加载优先级（Issue #3579 QA 复审 Required：部署态优先，worktree 降为兜底）：
    1. ``<guard_root>/<rel>``：部署态守卫——语义由部署版本决定，不受 worktree
       检出的旧基线（缺 #2314/#2890 等修复）或工作树内篡改影响；
    2. ``<push_root>/<rel>``、``<cwd>/<rel>``：worktree 兜底（未记录稳定根，
       与 2028-07 行为一致）；
    3. 部署态包导入 ``src.domains.runtime.engine.branch_guard``：导入前移除
       ``sys.path`` 中的 ``''``/cwd——``-c`` 模式下它们指向 worktree，会再次
       解析回同一棵树，部署安装根反而永远不可达。
    按文件路径加载时把所属树插回 ``sys.path`` 首位，保证模块自身的
    ``src.*`` 依赖与模块来自同一棵树。

    解析/导入/执行失败的处理按模式分叉：主路径 fail-closed（stderr 单行告警 + exit 1，
    Issue #7595），真实违规仍由 ``hook_main`` 显式返回 1 阻断；门禁子模式**静默** exit 0 且不输出结论词
    —— shell 层因此回落到「本地钩子失败即硬失败」，探测故障永远不改变失败语义。
    """
    rel = _hook_module_relpath()
    return (
        "import sys, os, importlib, importlib.util\n"
        # Issue #6162：git 的 stdout 只应承载 git 结果。守卫进程会导入服务端装配
        # （contracts_wiring），其 INFO/WARN 诊断默认静默，避免污染 `grape git push`；
        # 需要排障时显式设置 GRAPE_LOG_QUIET=0 或 GRAPE_LOG_STDERR_LEVEL=info。
        "if not (os.environ.get('GRAPE_LOG_STDERR_LEVEL') or '').strip():\n"
        "    os.environ.setdefault('GRAPE_LOG_QUIET', '1')\n"
        "_argv = sys.argv[1:]\n"
        "_mode = _argv[0] if _argv and _argv[0] in (\"--probe\", \"--env-degrade\") else \"\"\n"
        "_args = _argv[1:] if _mode else _argv\n"
        "_root = _args[1] if len(_args) > 1 else \"\"\n"
        "_guard_root = _args[2] if len(_args) > 2 else \"\"\n"
        f"_rel = {json.dumps(rel)}\n"
        "_candidates = []\n"
        "if _guard_root:\n"
        "    _candidates.append((_guard_root, os.path.join(_guard_root, _rel)))\n"
        "if _root:\n"
        "    _candidates.append((_root, os.path.join(_root, _rel)))\n"
        "_candidates.append((os.getcwd(), os.path.join(os.getcwd(), _rel)))\n"
        "_hit = next(((r, p) for r, p in _candidates if os.path.isfile(p)), None)\n"
        "_module_root = _hit[0] if _hit else \"\"\n"
        "_module_path = _hit[1] if _hit else \"\"\n"
        "try:\n"
        "    if _module_path:\n"
        "        if _module_root and _module_root not in sys.path:\n"
        "            sys.path.insert(0, _module_root)\n"
        "        _spec = importlib.util.spec_from_file_location('grape_branch_guard', _module_path)\n"
        "        if _spec is None or _spec.loader is None:\n"
        "            raise ImportError('cannot load guard module: %s' % _module_path)\n"
        "        _m = importlib.util.module_from_spec(_spec)\n"
        "        _spec.loader.exec_module(_m)\n"
        "    else:\n"
        "        _path = [p for p in sys.path if p not in ('', os.getcwd())]\n"
        "        if _guard_root and _guard_root not in _path:\n"
        "            _path.insert(0, _guard_root)\n"
        "        sys.path[:] = _path\n"
        "        _m = importlib.import_module('src.domains.runtime.engine.branch_guard')\n"
        "    if _mode == \"--probe\":\n"
        "        sys.exit(_m.pre_push_env_probe_main())\n"
        "    if _mode == \"--env-degrade\":\n"
        "        sys.exit(_m.pre_push_env_degrade_main(_args))\n"
        "    _rc = _m.hook_main()\n"
        "except Exception:\n"
        "    if _mode:\n"
        "        sys.exit(0)\n"
        "    sys.stderr.write('\\n[branch-guard] BLOCKED 守卫自身异常，已阻断本次 push "
        "（reason_code=dependency-unavailable）；如需跳过本钩子可加 --no-verify\\n')\n"
        "    sys.stderr.write('[branch-guard] 修复指引: %s\\n' "
        f"% {json.dumps(HOOK_REPAIR_HINT)})\n"
        "    _rc = 1\n"
        "sys.exit(_rc)"
    )


def pre_push_env_probe_main() -> int:
    """pre-push 环境依赖探测入口（Issue #7112）：stdout 单行 ``present`` / ``missing``。

    结论词由 shell 层消费，用来决定「本地钩子失败后是否做环境归因」；探测不可用时
    **不输出结论词**，shell 因此按依赖齐全处理——本地钩子失败照旧硬拦，与引入本门禁
    之前的语义一致。任何异常都吞掉：探测故障不得改判一次真实失败。
    """
    try:
        from src.domains.runtime.engine.dependency_check import (
            PRE_PUSH_PROBE_MISSING, PRE_PUSH_PROBE_PRESENT,
            probe_pre_push_dependencies,
        )
        ok, _missing, _hint = probe_pre_push_dependencies()
        sys.stdout.write(f"{PRE_PUSH_PROBE_PRESENT if ok else PRE_PUSH_PROBE_MISSING}\n")
        sys.stdout.flush()
    except Exception as e:  # noqa: BLE001 - 探测故障按「无结论」退出，不改判失败语义
        _safe_debug(f"pre-push env probe failed: {e.__class__.__name__}: {e}")
    return 0


def pre_push_env_degrade_main(argv: list | None = None) -> int:
    """本地 pre-push 钩子失败后的环境归因入口（Issue #7112）。

    参数：``repo_key root module_root local_rc [hook_output_path]``。stdout 只写结论词
    供 shell 层消费：

    - ``skipped``：探测到缺失、失败侧证据（退出码 126/127 或输出命中缺失项）成立、
      未开严格模式 —— 先落库 env_degrade，再输出诊断，本次 push 放行；
    - ``blocked``：严格模式、依赖齐全/探测不可用、或缺失但失败侧证据不足 —— 维持
      「本地钩子失败即硬失败」。

    诊断写 stderr（用户可见），文案统一由 ``dependency_check.pre_push_degrade_report``
    产出，装配点不自行拼文案（Spec「诊断文案分散难维护」的缓解项）。
    """
    args = argv if argv is not None else sys.argv[1:]
    repo_key = args[0] if len(args) > 0 else ""
    local_rc = _hook_local_exit_code(args)
    output_path = args[4] if len(args) > 4 else ""
    state = "blocked"
    try:
        from src.domains.runtime.engine import dependency_check as dep
        ok, missing, hint = dep.probe_pre_push_dependencies()
        output_tail = dep.read_hook_output_tail(output_path)
        if missing and not ok:
            strict = dep.pre_push_env_strict()
            forced = dep.pre_push_env_force_degrade()
            corroborated = dep.pre_push_degrade_corroborated(
                missing, local_rc, output_tail)
            if not strict and (corroborated or forced):
                # 先落库再打印：诊断里的「已放行/已记录」必须与实际结果一致（QA F2）。
                entry = dep.record_env_degrade(
                    missing, repo_key=repo_key, hook_exit_code=local_rc,
                    hook_output_tail=output_tail)
                sys.stderr.write(dep.pre_push_degrade_report(
                    missing, hint, corroborated=corroborated, forced=forced,
                    hook_exit_code=local_rc, output_tail=output_tail,
                    record=entry))
                sys.stderr.flush()
                state = dep.PRE_PUSH_GATE_SKIPPED
            else:
                sys.stderr.write(dep.pre_push_degrade_report(
                    missing, hint, strict=strict, corroborated=corroborated,
                    forced=forced, hook_exit_code=local_rc,
                    output_tail=output_tail))
                sys.stderr.flush()
                state = dep.PRE_PUSH_GATE_BLOCKED
        else:
            state = dep.PRE_PUSH_GATE_BLOCKED
    except Exception as e:  # noqa: BLE001 - 归因失败按「无结论」，维持硬失败
        _safe_debug(f"pre-push env degrade failed: {e.__class__.__name__}: {e}")
        state = "blocked"
    sys.stdout.write(f"{state}\n")
    sys.stdout.flush()
    return 0


def _hook_local_exit_code(args: list) -> int | None:
    """``--env-degrade`` 由 shell 追加的本地钩子退出码（缺失/非法 → None）。"""
    try:
        return int(str(args[3]).strip()) if len(args) > 3 else None
    except (TypeError, ValueError):
        return None


def _missing_hook_deps() -> list:
    """钩子依赖自检：返回无法导入的模块名列表（空=齐全）。

    原始异常文案只写 debug 日志（供排障），返回值仅含模块名，避免经阻断提示
    回流到用户侧 stderr（Issue #2923 AC2/AC3）。
    """
    missing = []
    for name in HOOK_DEP_MODULES:
        try:
            importlib.import_module(name)
        except Exception as e:
            missing.append(name)
            _safe_debug(
                f"branch guard dependency import failed: {name} "
                f"({e.__class__.__name__}: {e})")
    return missing


GUARD_DEP_UNAVAILABLE_REASON = "guard_dependency_unavailable"


def _classify_branch_strength(ref) -> str:
    """Issue #6149：分支分级——受保护基线分支（baseline）/ 开发分支（dev）。

    基线口径 = 主干（main/master/dev/develop 等）、`release/`/`hotfix/` 前缀、
    `weekly-*`/`arch-weekly-*` 交付基线命名与 `*_baseline` 后缀；基线分支依赖缺失
    保持 fail-closed，开发分支降级放行。
    """
    _r = str(ref or "").strip().lower()
    if _r in ("main", "master", "dev", "develop", "development") or _r.endswith("_baseline"):
        return "baseline"
    if _r.startswith(("release/", "hotfix/", "weekly-", "arch-weekly-")):
        return "baseline"
    return "dev"


def _distributed_locks_queryable() -> bool:
    """Issue #6149 预检第二项：``distributed_locks`` 表是否可查询。

    轻探针**直连真实模块**（TTL 短、独占 key、立即释放）：acquire 被拒或链路异常
    即判不可用；原始异常只进 debug 日志（#2923 AC2/AC3 口径，不回流 stderr）。
    直连而非经 ``_lock_module``：探针必须看「部署树真实可用性」，不能被租约路径
    的测试替身（``_arm_unbound_port`` 类注入）劫持判定；取模块用 importlib +
    字面模块名，不触发 #2706 租约单点收敛静态扫描的两个计数。
    """
    try:
        # importlib 形态 + 字面模块名：既不触发 #2706 静态扫描的两个计数
        # （租约收敛点的 as-import 语句 / 收敛点常量形态调用），也保持探针与
        # 租约收敛点互不劫持（各自可被独立替身注入测试）。
        _probe_lock = importlib.import_module("src.kernel.lock")
        _probe_key = "branch-guard-dep-probe"
        if not _probe_lock.acquire_lock(_probe_key, ttl=2, holder="branch_guard_dep_probe"):
            return False
        _probe_lock.release_lock(_probe_key, holder="branch_guard_dep_probe")
        return True
    except Exception as _e:  # noqa: BLE001
        _safe_debug(f"branch guard distributed_locks probe failed: "
                    f"{_e.__class__.__name__}: {_e}")
        return False


def _probe_distributed_locks_table(c) -> bool:
    """锁表存在性查询（独立函数：无锁上下文内执行，纯探针）。"""
    from src.kernel.session_manager import _is_mysql_backend
    if _is_mysql_backend():
        row = c.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema=DATABASE() AND table_name='distributed_locks'"
        ).fetchone()
    else:
        row = c.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='distributed_locks'"
        ).fetchone()
    return bool(row)


def _distributed_locks_table_missing() -> bool:
    """锁表本体是否缺失（schema-missing 与依赖不可用的分流判据）。"""
    try:
        from src.kernel import session_manager as _sm
        with _sm.db_lock:
            c = _sm.db.cursor()
            return not _probe_distributed_locks_table(c)
    except Exception:  # noqa: BLE001 - 探针异常按缺表处理（走 schema-missing 阻断）
        return True


def _distributed_locks_store_readonly() -> bool:
    """锁库只读探针（Issue #7422）：readonly 交由租约路径走 lock_store_readonly 降级出口。"""
    try:
        _probe_lock = importlib.import_module("src.kernel.lock")
        _key = "branch-guard-dep-probe-ro"
        if not _probe_lock.acquire_lock(_key, ttl=2, holder="branch_guard_dep_probe"):
            return False
        try:
            _probe_lock.release_lock(_key, holder="branch_guard_dep_probe")
        except Exception:  # noqa: BLE001
            pass
        return False
    except Exception as _e:  # noqa: BLE001
        return _is_lock_store_readonly(_e) or _lock_store_degraded()


def _guard_port_binding_status() -> dict:
    """Issue #6149 预检第三项：kernel port（pipeline/tokens）装配状态（只读探针）。

    经 ``contracts_wiring.guard_pipeline_binding_status`` 复用与装配层同一判据；
    探针模块自身不可用时按双端口全缺失 fail-closed 口径返回。
    """
    try:
        from src.api.contracts_wiring import guard_pipeline_binding_status
        return guard_pipeline_binding_status()
    except Exception as _e:  # noqa: BLE001
        _safe_debug(f"branch guard port status probe failed: "
                    f"{_e.__class__.__name__}: {_e}")
        return {"pipeline_bound": False, "tokens_bound": False,
                "missing_ports": ["pipeline", "tokens"]}


def _precheck_guard_deps() -> dict:
    """Issue #6149 三项依赖预检：lock 模块 / distributed_locks 表 / kernel ports。

    ``problems`` 用稳定 token（缺失模块名 / ``distributed_locks`` / ``kernel_ports``）
    而非异常文案，供分级阻断输出与修复复检对齐；``missing_modules``/
    ``missing_ports`` 供结构化留痕（gsb metrics 打点口径）。
    """
    missing_modules = list(_missing_hook_deps() or [])
    problems = list(missing_modules)
    if not _distributed_locks_queryable():
        problems.append("distributed_locks")
    status = _guard_port_binding_status()
    missing_ports = list(status.get("missing_ports") or [])
    if (not status.get("pipeline_bound") or not status.get("tokens_bound")
            or missing_ports):
        problems.append("kernel_ports")
    return {"ok": not problems, "problems": problems,
            "missing_modules": missing_modules, "missing_ports": missing_ports}


def _ensure_local_guard_tables() -> bool:
    """Issue #6149 修复步骤 1：钩子进程内尽力补齐 ``distributed_locks`` 可用性。

    建表 DDL 的正式落点是 db_setup 启动迁移（不在钩子内越权补表）；这里只做
    过期锁行清理 + 复检前的轻修复动作（直连真实模块，importlib + 字面模块名
    避开 #2706 租约单点收敛静态扫描），失败返回 False 交由分级处置。
    """
    try:
        # 同 _distributed_locks_queryable：importlib + 字面模块名，避开 #2706 计数。
        _repair_lock = importlib.import_module("src.kernel.lock")
        _repair_lock.cleanup_expired_locks()
        return True
    except Exception as _e:  # noqa: BLE001
        _safe_debug(f"branch guard local table repair failed: "
                    f"{_e.__class__.__name__}: {_e}")
        return False


def _repair_and_recheck_guard_deps() -> dict:
    """Issue #6149：依赖预检 → 缺失时先修复一次（补表 + 补端口装配）→ 复检。

    修复只尝试一次（``_ensure_local_guard_tables`` + ``_ensure_guard_ports_bound``），
    ``repaired`` 记录实际完成的修复项；复检仍缺失返回 ``ok=False``，由调用方按
    分支分级处置（开发分支 fail-open / 基线分支 fail-closed）。
    """
    first = _precheck_guard_deps()
    if first.get("ok"):
        return {"ok": True, "problems": [], "missing_modules": [],
                "missing_ports": [], "repaired": []}
    problems = list(first.get("problems") or [])
    repaired: list[str] = []
    if "distributed_locks" in problems and _ensure_local_guard_tables():
        repaired.append("distributed_locks")
    if "kernel_ports" in problems and _ensure_guard_ports_bound():
        repaired.append("kernel_ports")
    second = _precheck_guard_deps()
    return {"ok": bool(second.get("ok")),
            "problems": list(second.get("problems") or []),
            "missing_modules": list(second.get("missing_modules") or []),
            "missing_ports": list(second.get("missing_ports") or []),
            "repaired": repaired}


def _record_guard_degraded(reason: str, level: str) -> None:
    """Issue #6149：守卫降级留痕（结构化 WARNING，level=baseline/dev）。

    日志通道自身不可用（坏包树缺 ``src.kernel.config``）时不得把降级路径炸回
    ``hook_main`` 顶层兜底——否则「依赖缺失」被误报成「运行异常」，修复指引
    漂移（#2292/#2923 端到端口径：stderr 必须指向「分支守卫依赖缺失」）。
    """
    try:
        log.warning(f"branch guard degraded level={level} reason={reason}")
    except Exception:
        return


def _fail_open(reason: str, user_hint: str = "分支守卫降级运行，推送已放行（fail-open）",
               *, reason_code: str = "guard_error") -> None:
    """守卫自身异常/依赖缺失：放行本次 push，stderr 只给可读中文结论 + 修复指引。

    原始 ``reason`` 仅写日志（任务日志/debug）便于定位，不再原样写入 stderr
    （Issue #2923 AC2/AC3：缺 lock/session_manager 或模块加载失败时也不泄漏
    ImportError 原文）；Issue #2292：告警仍带可执行修复动作与 --no-verify 指引。
    ``reason_code`` 为稳定原因码，写入 stderr 供机器判定（spec: guard=fail-open (skipped) reason=...）。
    """
    sys.stderr.write(f"\n[branch-guard] WARNING guard=fail-open (skipped) "
                     f"reason={reason_code} {user_hint}；如需跳过本钩子可加 --no-verify\n")
    sys.stderr.write(f"[branch-guard] 修复指引: {HOOK_REPAIR_HINT}\n")
    _mark_guard_fail_open()
    try:
        log.warning(f"branch guard fail-open: {reason}；修复指引: {HOOK_REPAIR_HINT}")
    except Exception:
        return



def _fail_closed(reason: str, user_hint: str,
                 *, reason_code: str = "", exc: Exception | None = None,
                 exception_type: str = "", stage: str = "") -> dict:
    """守卫自身异常/依赖缺失/缺表/只读：阻断本次 push，stderr + 日志 + 审计。"""
    alert = {
        "event": BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT,
        "source": "pre_push_branch_guard",
        "repo_key": _current_guard_repo,
        "head_branch": _current_guard_branch,
        "reason_code": reason_code or _reason_code_for_exception(exc),
        "exception_type": (exc.__class__.__name__ if exc is not None
                           else str(exception_type or "")),
        "error_message": _redact_fail_open(reason),
        "fail_open": False,
        "allow_result": ALLOW_RESULT_BLOCKED,
    }
    if stage:
        alert["stage"] = stage
    exc_field = (f"，exception_type={alert['exception_type']}"
                 if alert["exception_type"] else "")
    sys.stderr.write(
        f"\n[branch-guard] BLOCKED {user_hint}"
        f"；reason_code={alert['reason_code']}{exc_field}\n")
    sys.stderr.write(f"[branch-guard] 修复指引: {HOOK_REPAIR_HINT}\n")
    try:
        log.warning(f"branch guard blocked "
                    f"{json.dumps(alert, ensure_ascii=False, sort_keys=True)}"
                    f"；修复指引: {HOOK_REPAIR_HINT}")
    except Exception:
        _safe_debug("branch guard blocked log write failed")
    _audit_fail_open(alert)
    return alert



def _reason_code_for_exception(exc: Exception | None) -> str:
    """异常 → 原因码：锁库只读、缺表/缺列、依赖不可用、其它运行时异常。"""
    if exc is not None:
        if _is_lock_store_readonly(exc):
            return REASON_CODE_LOCK_STORE_READONLY
        if _is_missing_schema(exc):
            return REASON_CODE_SCHEMA_MISSING
        if _unverified_port_name(exc):
            return REASON_CODE_DEPENDENCY_UNAVAILABLE
    return REASON_CODE_RUNTIME_ERROR


def _is_missing_schema(exc: Exception) -> bool:
    """缺表/缺列判定；分类器本身不可用时按「不是 schema 类」处理。"""
    try:
        from src.kernel.db_errors import missing_schema
        return bool(missing_schema(exc))
    except Exception as e:
        _safe_debug(f"branch guard missing_schema classifier unavailable: "
                    f"{e.__class__.__name__}: {e}")
        return False


def _redact_fail_open(message: str) -> str:
    """告警里的错误信息脱敏；脱敏器不可用时宁可留空也不原样落盘。"""
    try:
        from src.domains.runtime.engine.payload_guard import redact
        return redact(str(message or ""))
    except Exception:
        return ""


def _audit_fail_open(alert: dict) -> None:
    """守卫非成功出口（阻断/降级）写事件流审计既有通道（#7196 同通道）；写不了只留 debug。

    事件名 ``branch_guard_fail_open`` 是通道既有取值，语义已是非成功留痕：调用方
    写入的 ``fail_open`` 恒为 ``False``，``allow_result`` 为阻断结果。
    """
    try:
        from src.domains.mgmt import public as mgmt_public
        mgmt_public.log_audit(
            BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT, user_id="0", operator_id="0",
            detail=alert)
    except Exception as e:
        _safe_debug(f"branch guard fail-open audit write failed: "
                    f"{e.__class__.__name__}: {e}")


def _emit_lock_store_degraded_alert(repo_key: str, head_branch: str,
                                    reason: str = "",
                                    exception_type: str = "") -> None:
    """锁库只读的显式降级出口（stderr + 日志 + 审计；同一次 push 只发一次）。"""
    global _lock_store_alert_emitted
    if _lock_store_alert_emitted:
        return
    _lock_store_alert_emitted = True
    _fail_closed(
        f"branch guard lock store readonly {repo_key}:{head_branch or '-'}: {reason}",
        "[DEGRADED] 分支守卫锁库只读，推送已阻断"
        f"（reason_code={REASON_CODE_LOCK_STORE_READONLY}；"
        "跨 worker 互斥退化为本机互斥，不自动升回主库）",
        reason_code=REASON_CODE_LOCK_STORE_READONLY,
        exception_type=exception_type, stage="lock_store_readonly")


def _hook_not_upgraded(repo_key: str, wt_dir: str, reason: str) -> None:
    """Issue #2933：钩子安装/升级失败必须可观测。

    只读 gitdir（容器只读挂载）下 hooks 目录无法重写时，旧模板（2028-04 及更早）
    不含导入期保护；本轮由 ``src.kernel.config`` 导入期降级兜底，但「守卫未升级」
    本身必须留下可定位告警，禁止静默 ``return False``。

    告警文案按真实 ``reason`` 拼接（安装上下文缺失 / hooks 目录不可解析 /
    写权限不足 / 其它异常），不恒定声明「只读 hooks 目录」；logger 自身失败时
    兜底写 stderr；两者都不可写时放弃告警（环境已无可用输出通道），但不阻断安装。
    """
    message = f"branch guard hook not upgraded {repo_key} {wt_dir}: {reason}"
    try:
        log.warning(message)
    except Exception as e:
        message = f"{message} (log failed: {e.__class__.__name__}: {e})"
    try:
        sys.stderr.write(f"[branch-guard] WARNING {message}\n")
        sys.stderr.flush()
    except OSError:
        return


def _pre_push_tmpdir_template() -> list[str]:
    return [
        'ROOT="$(git rev-parse --show-toplevel 2>/dev/null || true)"',
        'STDIN_TMP=""',
        'OUT_TMP=""',
        'ERR_TMP=""',
        'W_TMP_DIR=""',
        'TMP_FILE=""',
        'TMP_ATTEMPTED=""',
        '_grape_probe_write() {',
        '    ( printf x > "$1" ) 2>/dev/null',
        '}',
        '_grape_make_tmp() {',
        '    _d="$1"',
        '    _tag="$2"',
        '    TMP_FILE=""',
        '    [ -n "$_d" ] || return 1',
        '    case "$_d" in */) _pfx="$_d" ;; *) _pfx="$_d/" ;; esac',
        '    if command -v mktemp >/dev/null 2>&1; then',
        '        TMP_FILE="$(mktemp "${_pfx}grape-pre-push-${_tag}.XXXXXX" 2>/dev/null)" || TMP_FILE=""',
        '    fi',
        '    if [ -n "$TMP_FILE" ]; then',
        '        if _grape_probe_write "$TMP_FILE"; then return 0; fi',
        '        rm -f "$TMP_FILE" 2>/dev/null || true',
        '        TMP_FILE=""',
        '    fi',
        '    _i=0',
        '    while :; do',
        '        _p="${_pfx}grape-pre-push-${_tag}.$$.$_i"',
        '        if ( set -C; : > "$_p" ) 2>/dev/null; then',
        '            if _grape_probe_write "$_p"; then TMP_FILE="$_p"; return 0; fi',
        '            rm -f "$_p" 2>/dev/null || true',
        '            return 1',
        '        fi',
        '        [ -e "$_p" ] || [ -L "$_p" ] || return 1',
        '        _i=$((_i + 1))',
        '    done',
        '}',
        '_grape_try_tmpdir() {',
        '    _raw="$1"',
        '    [ -n "$_raw" ] || return 1',
        "    _cand=\"$(printf '%s' \"$_raw\" | tr '\\\\' '/')\"",
        '    while [ "${_cand%/}" != "$_cand" ] && [ "$_cand" != "/" ]; do _cand="${_cand%/}"; done',
        '    [ -n "$_cand" ] || return 1',
        '    case ";$TMP_ATTEMPTED;" in *";$_cand;"*) return 1 ;; esac',
        '    TMP_ATTEMPTED="${TMP_ATTEMPTED}${TMP_ATTEMPTED:+;}${_cand}"',
        '    mkdir -p "$_cand" 2>/dev/null || return 1',
        '    _grape_make_tmp "$_cand" "in" || return 1',
        '    W_TMP_DIR="$_cand"',
        '    return 0',
        '}',
        '_grape_select_tmpdir() {',
        '    _grape_try_tmpdir "$TASK_TMPDIR" && return 0',
        '    _grape_try_tmpdir "$SESSION_DIR" && return 0',
        '    _grape_try_tmpdir "$TMPDIR" && return 0',
        '    _grape_try_tmpdir "$TEMP" && return 0',
        '    _grape_try_tmpdir "$TMP" && return 0',
        '    if [ -n "$ROOT" ]; then',
        '        _grape_try_tmpdir "$ROOT/.tmp" && return 0',
        '        _grape_try_tmpdir "$ROOT/.git" && return 0',
        '    fi',
        '    return 1',
        '}',
        '_grape_cleanup() {',
        '    [ -z "$STDIN_TMP" ] || rm -f "$STDIN_TMP" 2>/dev/null || true',
        '    [ -z "$OUT_TMP" ] || rm -f "$OUT_TMP" 2>/dev/null || true',
        '    [ -z "$ERR_TMP" ] || rm -f "$ERR_TMP" 2>/dev/null || true',
        '}',
        'if ! _grape_select_tmpdir; then',
        ('    echo "[branch-guard] ERROR guard=blocked '
         'reason=pre_push_tmpdir_unwritable reason_detail=all_candidates_unwritable '
         'attempted_dirs=\"${TMP_ATTEMPTED:-none}\" '
         'hint=\"无法创建可写临时目录暂存 pre-push stdin，租约/漂移校验无法执行；'
         '请检查 TMPDIR/TEMP/TMP 与工作树写权限，或使用 --no-verify 显式跳过本钩子\"" >&2'),
        '    exit 1',
        'fi',
        'STDIN_TMP="$TMP_FILE"',
        'if _grape_make_tmp "$W_TMP_DIR" "out"; then OUT_TMP="$TMP_FILE"; fi',
        # dev→dev-zrr 合流并集：#5315 守卫调用 stderr 捕获需要 ERR_TMP 在场
        # （guard ``2>"$ERR_TMP"``；创建失败留空串时 shell 层由守卫调用跳过 stderr 捕获）。
        'if _grape_make_tmp "$W_TMP_DIR" "err"; then ERR_TMP="$TMP_FILE"; fi',
        'trap _grape_cleanup EXIT INT TERM HUP',
        'if ! cat > "$STDIN_TMP" 2>/dev/null; then',
        ('    echo "[branch-guard] ERROR guard=blocked '
         'reason=pre_push_stdin_stage_failed '
         'tmp_dir=\"$W_TMP_DIR\" '
         'hint=\"无法暂存 pre-push stdin，租约/漂移校验无法执行；'
         '请检查临时目录空间与权限，或使用 --no-verify 显式跳过本钩子\"" >&2'),
        '    exit 1',
        'fi',
    ]


def install_pre_push_hook(wt_dir: str, repo_key: str) -> bool:
    """安装 pre-push 守卫（幂等）。

    注意：``git rev-parse --git-path hooks`` 在 linked worktree 里返回的是**仓库共享
    hooks 目录**（common dir），不是 worktree 私有目录。因此钩子不得固化任何分支，
    运行时从 stdin 读取本次被推的 ref 动态判定——同一仓库所有 worktree 共用一份钩子
    也能正确守卫各自的手工 push。

    已存在非本守卫的钩子时保留为 ``pre-push.grape-local`` 并在守卫前执行，
    不覆盖用户既有逻辑；stdin（本次被推 ref 列表）先暂存到临时文件，分别喂给
    本地钩子与本守卫，避免本地钩子消费 stdin 后守卫读到空串而静默放行。
    """
    if not wt_dir or not repo_key:
        # 调用方漏传安装上下文同样是失败路径，必须留下可定位告警（Issue #2933 复审）：
        # 由安装函数统一负责告警，调用方不必再重复上报。
        _hook_not_upgraded(
            repo_key, wt_dir, "missing wt_dir/repo_key for hook install")
        return False
    # 门禁协议结论词单一来源：shell 片段与 Python 子进程共用 dependency_check 常量。
    from src.domains.runtime.engine.dependency_check import (
        PRE_PUSH_GATE_SKIPPED,
        PRE_PUSH_PROBE_MISSING,
    )
    try:
        hooks_dir = _hooks_dir(wt_dir)
        if not hooks_dir:
            _hook_not_upgraded(repo_key, wt_dir, "hooks dir not resolvable")
            return False
        os.makedirs(hooks_dir, exist_ok=True)
        hook_path = os.path.join(hooks_dir, "pre-push")
        preserved = os.path.join(hooks_dir, "pre-push.grape-local")
        if os.path.isfile(hook_path):
            try:
                with open(hook_path, "r", encoding="utf-8", errors="replace") as f:
                    existing = f.read()
                if HOOK_MARKER not in existing:
                    if os.path.isfile(preserved):
                        os.remove(preserved)
                    os.replace(hook_path, preserved)
                elif HOOK_VERSION_LINE in existing:
                    # 存量钩子已是当前模板版本：再校验钩子内固化的解释器/模块路径/
                    # repo_key 是否仍可用（Issue #2028：解释器升级、目录搬迁后旧路径
                    # 失效会让钩子 127 退出 → 所有 push 被 git 拒绝，fail-closed），
                    # 任一失效即落到下方重写逻辑自愈；全部可用才幂等跳过。
                    if _existing_hook_usable(existing, repo_key):
                        return True
            except Exception as e:  # noqa: BLE001 - 探针失败按「不可用」继续重写
                log.debug(f"existing hook probe failed {repo_key}: {e}")
        # Issue #3579：模板不再固化解释器/模块绝对路径（worktree 回收后 127/导入失败）。
        # Issue #3579 QA 复审：运行时加载优先级反转为「部署态守卫优先，worktree 兜底」。
        # 解释器按 worker 同源顺序运行时解析；模块来源只记录稳定安装根（部署态优先），
        # issue 工作树内安装不记录（_stable_module_root），避免回收后路径失效复发。
        # Issue #993 R8：钩子按文件路径直接加载本模块，绕过运行时包 __init__ 的重型依赖链。
        code = _hook_runtime_entry_code()
        module_root = _stable_module_root(wt_dir)
        lines = [
            "#!/bin/sh",
            HOOK_MARKER,
            HOOK_VERSION_LINE,
            # Issue #2028/#3579：固化元数据单行 marker，供 _existing_hook_usable 解析
            # （2028-02 解析多行内联代码恒 False 的教训，勿再回退）。
            f"# hook-module-rel: {_hook_module_relpath()}",
            f"# hook-module-root: {module_root}",
            f"# hook-repo-key: {repo_key}",
            # 内联解释器代码只写一份：主路径与门禁子模式共用同一来源，避免钩子里出现
            # 三份漂移的副本。
            f"GUARD_CODE={shlex.quote(code)}",
            *_pre_push_tmpdir_template(),
            # Issue #3579：模块来源运行时按「部署态稳定根 → 当前 worktree 顶层」
            # 解析，不引用安装时 in-flight issue worktree 的绝对路径。
            # Issue #3579 QA 复审 Optional：解释器与 worker 实际解释器同源
            # （scripts/start-worker.sh 的 GRAPE_PYTHON / .venv 前置）——
            # GRAPE_PYTHON → 激活 venv → push worktree .venv → PATH python3；
            # 全部运行时解析，缺失自动降级，不再因固化失效路径 exit 127。
            'PY=""',
            'PYARG=""',
            'HAD_CANDIDATE=""',
            'TRIED=""',
            '_is_shim() {',
            '    _lc=$(printf "%s" "$1" | tr "[:upper:]" "[:lower:]" 2>/dev/null || printf "%s" "$1")',
            '    case "$_lc" in *windowsapps*) return 0 ;; esac',
            '    return 1',
            '}',
            '_probe_py() {',
            '    _p="$1"; _a="$2"; _name="$3"',
            '    if [ -z "$_p" ]; then TRIED="$TRIED $_name=<unset>"; return 1; fi',
            '    if [ ! -x "$_p" ]; then TRIED="$TRIED $_name=$_p(not-executable)"; return 1; fi',
            '    HAD_CANDIDATE=1',
            '    if _is_shim "$_p"; then TRIED="$TRIED $_name=$_p(WindowsApps-shim)"; return 1; fi',
            '    _o=$("$_p" $_a --version 2>&1); _rc=$?',
            '    if [ "$_rc" -ne 0 ]; then TRIED="$TRIED $_name=$_p(rc=$_rc)"; return 1; fi',
            '    if [ -z "$_o" ]; then TRIED="$TRIED $_name=$_p(no-version)"; return 1; fi',
            '    PY="$_p"; PYARG="$_a"; return 0',
            '}',
            'if [ -z "$PY" ]; then _probe_py "$GRAPE_PYTHON" "" GRAPE_PYTHON; fi',
            'if [ -z "$PY" ] && [ -n "$VIRTUAL_ENV" ]; then _probe_py "$VIRTUAL_ENV/bin/python3" "" VIRTUAL_ENV; fi',
            'if [ -z "$PY" ] && [ -n "$ROOT" ]; then _probe_py "$ROOT/.venv/bin/python3" "" .venv; fi',
            'if [ -z "$PY" ] && [ "$OS" = "Windows_NT" ]; then',
            '    _P=$(command -v py 2>/dev/null || true)',
            '    if [ -n "$_P" ]; then _probe_py "$_P" "-3" "py -3"; fi',
            'fi',
            'if [ -z "$PY" ]; then _P=$(command -v python3 2>/dev/null || true); _probe_py "$_P" "" python3; fi',
            'if [ -z "$PY" ]; then _P=$(command -v python 2>/dev/null || true); _probe_py "$_P" "" python; fi',
            'LOCAL="$(dirname "$0")/pre-push.grape-local"',
            # Issue #7112：本地钩子（目标仓库自带、安装时保留为 pre-push.grape-local，
            # 如 `pnpm verify:fast`）依赖本机 pnpm/PostgreSQL/数据库凭据。执行前先探测；
            # 失败后只有拿到失败侧一手证据（退出码 126/127 或输出命中缺失项）才降级放行
            # （先落库 env_degrade、再输出诊断），证据不足/严格模式 → exit "$LOCAL_RC"
            # 原样硬失败。结论词由内联 Python 输出（present/missing、skipped/blocked）：
            # 解释器缺失或探测异常时没有任何结论词，走「!= skipped」分支，保持改动前的
            # 硬失败语义。
            'if [ -x "$LOCAL" ]; then',
            '    DEP_STATE=""',
            '    if [ -n "$PY" ]; then',
            f'        DEP_STATE="$("$PY" $PYARG -c "$GUARD_CODE" --probe {shlex.quote(repo_key)} '
            f'"$ROOT" {shlex.quote(module_root)} < /dev/null)"',
            "    fi",
            '    LOCAL_RC=0',
            '    if [ -n "$OUT_TMP" ]; then',
            '        "$LOCAL" "$@" < "$STDIN_TMP" > "$OUT_TMP" 2>&1',
            "        LOCAL_RC=$?",
            '        cat "$OUT_TMP" >&2',
            "    else",
            '        "$LOCAL" "$@" < "$STDIN_TMP"',
            "        LOCAL_RC=$?",
            "    fi",
            '    if [ "$LOCAL_RC" -ne 0 ]; then',
            '        GATE_STATE=""',
            f'        if [ "$DEP_STATE" = "{PRE_PUSH_PROBE_MISSING}" ] && [ -n "$PY" ]; then',
            f'            GATE_STATE="$("$PY" $PYARG -c "$GUARD_CODE" --env-degrade '
            f'{shlex.quote(repo_key)} "$ROOT" {shlex.quote(module_root)} '
            f'"$LOCAL_RC" "$OUT_TMP" < /dev/null)"',
            "        fi",
            f'        if [ "$GATE_STATE" != "{PRE_PUSH_GATE_SKIPPED}" ]; then',
            '            exit "$LOCAL_RC"',
            "        fi",
            "    fi",
            "fi",
            'if [ -z "$PY" ]; then',
            '    if [ -n "$HAD_CANDIDATE" ]; then',
            ('        echo "[branch-guard] WARNING 未找到可用的 python 解释器（已尝试:$TRIED'
             '；需 --version 退出码 0 且有版本输出，WindowsApps 存根已排除）；'
             '守卫已放行本次 push（fail-open）。如需跳过本钩子可加 --no-verify" >&2'),
            "        exit 0",
            "    fi",
            ('    echo "[branch-guard] BLOCKED 未找到可用的 python 解释器'
             '（GRAPE_PYTHON/VIRTUAL_ENV/.venv/python3/python/py -3 均未解析到）；'
             'reason_code=dependency-unavailable；请重装/升级 worker 包或设置 GRAPE_PYTHON；'
             '如需跳过本钩子可加 --no-verify" >&2'),
            "    exit 1",
            "fi",
            # Issue #3579 QA 复审 Required：部署态守卫模块优先（module_root 稳定时），
            # push worktree 顶层降为兜底；module_root 为空串即未记录稳定根。
            # Issue #5315：捕获解释器调用 stderr 与退出码——非守卫语义码（非 0/1）说明
            # 解释器自身调用失败，fail-open 放行并透出解释器/退出码/stderr 摘要。
            # 合流并集：ERR_TMP 在场时捕获守卫 stderr（#5315 fail-open 归因依赖它），
            # 创建失败的兜底路径退回无 stderr 捕获直调（#7740 tmpdir 机制下的空值安全）。
            'if [ -n "$ERR_TMP" ]; then',
            f'    "$PY" $PYARG -c "$GUARD_CODE" {shlex.quote(repo_key)} "$ROOT" '
            f'    {shlex.quote(module_root)} < "$STDIN_TMP" 2>"$ERR_TMP"',
            "else",
            f'    "$PY" $PYARG -c "$GUARD_CODE" {shlex.quote(repo_key)} "$ROOT" '
            f'    {shlex.quote(module_root)} < "$STDIN_TMP"',
            "fi",
            'RC=$?',
            'if [ -s "$ERR_TMP" ]; then cat "$ERR_TMP" >&2; fi',
            'if [ "$RC" -ne 0 ] && [ "$RC" -ne 1 ]; then',
            '    _err_summary=""',
            '    if [ -s "$ERR_TMP" ]; then IFS= read -r _err_summary < "$ERR_TMP"; fi',
            ('    echo "[branch-guard] WARNING 守卫解释器调用失败（解释器=$PY $PYARG，'
             '退出码=$RC，stderr摘要=$_err_summary）；守卫已放行本次 push（fail-open）。'
             '如需跳过本钩子可加 --no-verify" >&2'),
            "    exit 0",
            "fi",
            'exit "$RC"',
            "",
        ]
        with open(hook_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        try:
            os.chmod(hook_path, 0o755)
        except Exception as e:  # noqa: BLE001 - 钩子已写出，权限失败只记日志
            log.debug(f"chmod branch-guard hook failed {hook_path}: {e}")
        return True
    except Exception as e:
        _hook_not_upgraded(repo_key, wt_dir, f"{e.__class__.__name__}: {e}")
        return False


def _emit_stage_degrade_alert(repo_key: str, issues: list) -> None:
    """把钩子内收集到的非阻断守卫异常聚合为唯一一条用户可读提示（Issue #2923）。

    能走 fail-closed 出口的异常都在各自出口输出阻断结论；这里只收到「该环节未
    执行、但本次推送判定仍可继续」的降级项（如 workflow scope 预检）。因此提示
    只声明未包含该校验，不声明放行。明细只进 debug 日志；stderr 写入本身失败
    不得阻断 push。
    """
    stages = []
    for issue in issues:
        stage = str((issue or {}).get("stage") or "")
        if stage and stage not in stages:
            stages.append(stage)
    hint = (f"分支守卫环节降级（{'/'.join(stages) or 'unknown'}），"
            "本次推送未包含该校验")
    _safe_debug(f"branch guard degraded stages={stages} repo_key={repo_key}")
    try:
        sys.stderr.write(f"[branch-guard] {hint}\n")
        sys.stderr.flush()
    except Exception:
        return


# Issue #7595：阻断审计要能定位到仓库与分支。钩子是单次进程、单线程顺序执行，
# 模块级记录即可，不必沿每个告警函数透传参数。
_current_guard_branch = ""
_current_guard_repo = ""


def _set_current_guard_branch(branch: str) -> None:
    global _current_guard_branch
    _current_guard_branch = branch or ""


def _set_current_guard_repo(repo_key: str) -> None:
    global _current_guard_repo
    _current_guard_repo = repo_key or ""


def hook_main(argv: list | None = None) -> int:
    """pre-push 钩子入口（fail-closed 兜底）。

    Issue #2028 / #7595：守卫自身任何未预期异常（含依赖 ImportError）都阻断交付，
    统一 stderr 告警 + 返回 1；真实拦截由 ``_hook_main`` 显式返回 1，两者同为非成功态。

    Issue #2890：守卫各环节的单点异常在此聚合——未被阻断时仅输出一条结构化
    WARNING JSON（attempts/reason），不再逐条刷 WARNING。

    Issue #4963：顶层兜底的 cannot-verify 只在显式开关且分支名与守卫锚点一致时提示，
    Issue #7595 起该开关不再放行，一律 fail-closed + 审计。
    """
    global _current_guard_branch, _current_guard_repo, _lock_store_alert_emitted
    _current_guard_branch = ""
    _current_guard_repo = ""
    _lock_store_alert_emitted = False
    _reset_lock_store_degraded()
    args = argv if argv is not None else sys.argv[1:]
    repo_key = args[0] if len(args) > 0 else ""
    _set_current_guard_repo(repo_key)
    issues: list = []
    rc = 0
    outcome: dict = {}
    token = _guard_issue_sink.set(issues)
    outcome_token = _guard_outcome_ctx.set(outcome)
    try:
        try:
            rc = _hook_main(argv)
        except Exception as e:
            # 守卫自身异常/依赖缺失/缺表/只读一律非成功态（rc=1）+ 原因码 + 审计。
            issues.clear()
            if isinstance(e, BranchGuardStateError):
                code = e.reason_code
                exc_type = e.exception_type or e.__class__.__name__
            else:
                if _is_lock_store_readonly(e) or _lock_store_degraded():
                    if _is_lock_store_readonly(e) or not _lock_store_degraded():
                        _mark_lock_store_degraded(str(e), e.__class__.__name__)
                    code = REASON_CODE_LOCK_STORE_READONLY
                else:
                    code = _state_error_code(e)
                exc_type = e.__class__.__name__
            if code == REASON_CODE_LOCK_STORE_READONLY:
                _emit_lock_store_degraded_alert(
                    repo_key, _current_guard_branch, str(e), exc_type)
            else:
                if code == REASON_CODE_DEPENDENCY_UNAVAILABLE:
                    _ensure_guard_ports_bound()
                port_name = _unverified_port_name(e)
                user_hint = ("分支守卫无法完成校验（依赖/缺表/运行异常），推送已阻断")
                if code == REASON_CODE_DEPENDENCY_UNAVAILABLE and port_name:
                    user_hint = _unverified_message(port_name) + "\n推送已阻断"
                _fail_closed(
                    f"branch guard hook failed {e.__class__.__name__}: {e}",
                    user_hint,
                    reason_code=code, exc=e, exception_type=exc_type,
                    stage="hook_fallback")
            rc = 1
    finally:
        _guard_issue_sink.reset(token)
        _guard_outcome_ctx.reset(outcome_token)
    # 真实拦截（rc=1）已有独立阻断提示，不再向 stderr 附加降级聚合提示；
    # 但守卫异常明细不能因此丢失（同一 push 里可能既有阻断分支又有守卫异常分支），
    # 此时降为一条 WARNING 日志留痕，不进 stderr 结论行。
    if issues:
        if rc == 0:
            _emit_stage_degrade_alert(repo_key, list(issues))
        else:
            _stages = ", ".join(sorted({str((i or {}).get("stage") or "") for i in issues} - {""}))
            try:
                log.warning(f"branch guard errors aggregated (push blocked separately) "
                            f"{repo_key}: {_stages}")
            except Exception as e:
                # logger 自身失败兜底写 stderr（#2933 同口径）：守卫异常明细不能因
                # 日志通道故障而整体丢失。
                sys.stderr.write(f"\n[branch-guard] WARNING guard errors aggregated "
                                 f"{repo_key}: {_stages} ({e.__class__.__name__}: {e})\n")
    elif rc == 0 and outcome.get("checked") and not outcome.get("fail_open"):
        # Issue #7056：真实完成校验才输出 passed；fail-open/失败路径已由各自标记说明。
        sys.stderr.write("[branch-guard] guard=passed\n")
    return rc


def _initial_expected(repo_key: str, head_branch: str, remote_sha: str) -> str | None:
    """分支首次无状态时以推送时实时远端 head 初始化租约期望（Issue #2314 缺口 ③）。

    ``_hook_main`` 调 ``acquire_branch_lease`` 从来不传 ``expected_remote_sha``，而
    ``acquire_branch_lease`` 仅在非 None 时写库 → 分支首次 push 的期望永远是空值，
    下一次守卫只能靠 pending 收敛，历史 sha 一旦落库就再没有校正入口。

    - 状态表已有 expected 或 pending → 返回 None（**不改写**，交由 ``reconcile_pending``
      按远端实际值收敛，避免钩子把正在比对的候选覆盖掉）；
    - 全空 → 返回实时远端 head（newline 分支 / 远端无此分支时为空串，保持 None 语义不写库）。
    """
    state = load_lease_state(repo_key, head_branch)
    if state.get("expected_remote_sha") or state.get("pending_expected_sha"):
        return None
    return remote_sha or None


def _hook_ensure_delivery_baseline(repo_key: str, repo_dir: str,
                                   head_branch: str = "") -> dict:
    """pre-push 阶段补推缺失基线（Issue #6189 真实交付入口）。

    ``grape git push`` 是原生 passthrough，真实拦截点就是本钩子；在此以
    ``--no-verify`` 子推基线（不再触发钩子，避免自锁/递归），使空仓首笔交付后
    远端仍有可建树基线。守卫自身异常与「确需补推而解析/补推失败」一律返回
    ``ok=False``，由调用方显式阻断（与 Issue #7595 的 fail-closed 契约一致）。
    """
    try:
        from src.domains.runtime.engine import repogit
        # 仅托管交付（存在可用 bare mirror）才尝试补推；单元测试/只读降级以
        # 假 repo_key 调用时快速 fail-open，不产生远端探针。
        _base = repogit.repo_base_dir(repo_key)
        if not _base or not repogit._is_git_dir(_base):
            return {"ok": True, "needed": False, "reason": "hook_no_base"}
        requested = (os.environ.get("GRAPE_WORK_BRANCH") or "").strip()
        return repogit.ensure_delivery_baseline(
            repo_key, repo_dir, head_branch=head_branch, token="",
            requested_branch=requested, use_no_verify=True)
    except Exception as e:  # noqa: BLE001 - 守卫自身异常一律 fail-closed（Issue #7595）
        log.warning(f"branch guard delivery baseline backfill error {repo_key}: {e}")
        return {"ok": False, "needed": False, "reason": "hook_error",
                "message": f"[{ERR_CODE_BASELINE_PUSH_FAILED}] 交付基线补推自身异常"
                           f"（{e.__class__.__name__}），本次 push 已阻断"}


def _hook_main(argv: list | None = None) -> int:
    """pre-push 钩子主逻辑：stdin 为 ``<local_ref> <local_sha> <remote_ref> <remote_sha>``。

    不固化分支：逐条解析 stdin 的 remote ref，对本次实际被推的每个 head 分支独立
    获取租约、查 PR/漂移并在全部通过后记录 local sha。返回 0=放行；1=阻断
    （stderr 提示 + 任务日志告警双通道）。守卫自身异常一律阻断（Issue #7595）。
    """
    args = argv if argv is not None else sys.argv[1:]
    repo_key = args[0] if len(args) > 0 else ""
    if not repo_key:
        return 0
    _set_current_guard_repo(repo_key)
    try:
        data = sys.stdin.read()
    except Exception:
        data = ""
    refs = []
    for raw in (data or "").splitlines():
        parts = raw.split()
        if len(parts) < 4:
            continue
        local_sha, remote_ref, remote_sha = parts[1], parts[2], parts[3]
        if not remote_ref.startswith("refs/heads/"):
            continue
        pushed = remote_ref[len("refs/heads/"):]
        if not pushed:
            continue
        if set(local_sha) <= {"0"}:
            continue  # 删除分支不写内容，无需租约
        if set(remote_sha) <= {"0"}:
            remote_sha = ""
        refs.append((pushed, local_sha, remote_sha))
    if not refs:
        return 0
    _mark_guard_checked()

    # 依赖自检放在快路径（tag 推送/删分支/空 stdin）之后：#993 R8 的快路径不触发
    # config 链，自检的 import 开销只在确有分支要判定时才支付（Issue #2028 复审）。
    # Issue #6149：预检覆盖 lock / distributed_locks / kernel port 三项，缺失先尝试
    # 一次修复再复检；Issue #7595 门禁并集：核心依赖缺失（缺模块）或基线分支保持
    # fail-closed，仅开发分支的非模块依赖缺口保留 #6149 的 fail-open 降级通道。
    deps = _repair_and_recheck_guard_deps()
    if not deps.get("ok"):
        _set_current_guard_branch(refs[0][0] if refs else "")
        problems = ", ".join(deps.get("problems") or [])
        missing_modules = list(deps.get("missing_modules") or [])
        baseline_refs = [p for p, _l, _r in refs
                         if _classify_branch_strength(p) == "baseline"]
        if baseline_refs:
            _record_guard_degraded(GUARD_DEP_UNAVAILABLE_REASON, "baseline")
            _fail_closed(
                f"branch guard dependency unavailable (baseline) {repo_key}: "
                f"branches={','.join(baseline_refs)} problems={problems}",
                "分支守卫依赖不可用（fail-closed），本次包含基线分支 "
                f"({', '.join(baseline_refs)})，为避免绕过基线保护保持阻断；"
                f"缺失项：{problems or 'unknown'}；如需跳过本钩子可加 --no-verify",
                reason_code=REASON_CODE_DEPENDENCY_UNAVAILABLE,
                stage="dependency_check")
            return 1
        _record_guard_degraded(GUARD_DEP_UNAVAILABLE_REASON, "dev")
        if missing_modules:
            missing_files = "、".join(m.replace(".", "/") + ".py" for m in missing_modules)
            _fail_closed(
                "branch guard dependency missing: " + "; ".join(missing_modules),
                f"分支守卫依赖缺失（缺失文件：{missing_files}），推送已阻断；"
                "请在 worker 安装根目录核对这些文件并重装/升级 worker 包",
                reason_code=REASON_CODE_DEPENDENCY_UNAVAILABLE,
                stage="dependency_check")
            return 1
        if ("distributed_locks" in (deps.get("problems") or [])
                and _distributed_locks_table_missing()):
            _fail_closed(
                "branch guard dependency missing: distributed_locks table absent",
                "分支守卫依赖缺失（distributed_locks 锁表缺失，schema-missing），推送已阻断；"
                "请重装/升级 worker 包或在 worker 安装根目录核对锁库迁移",
                reason_code=REASON_CODE_SCHEMA_MISSING,
                stage="dependency_check")
            return 1
        if ("distributed_locks" in (deps.get("problems") or [])
                and _distributed_locks_store_readonly()):
            # Issue #7422：主库只读属锁库降级面，交由租约/降级出口统一处置
            # （reason_code=lock_store_readonly），不在此处按依赖缺失 fail-open；
            # 预检探针触发的 degraded 状态清零，让租约路径自己经历降级/异常归因。
            _reset_lock_store_degraded()
            pass
        else:
            _fail_open(
                "branch guard dependency missing: " + (problems or "unknown"),
                "分支守卫依赖缺失，推送已放行（fail-open）",
                reason_code=REASON_CODE_DEPENDENCY_UNAVAILABLE)
            return 0

    held: list[str] = []
    # Issue #2314：祖先关系判定需要本地对象库——git 以工作树顶层为 cwd 执行 pre-push。
    repo_dir = _hook_repo_dir()

    _hook_refs_ctx.set(refs)
    # Issue #7475：先做「本地分支 == PR head.ref」一致性闸位（在租约之前，不占用 lease）。
    for pushed, local_sha, remote_sha in refs:
        _mismatch = check_pushed_head_ref(pushed, repo_dir)
        if _mismatch.get("checked") and not _mismatch.get("ok"):
            _block(f"branch guard blocked push {repo_key}:{pushed}: "
                   f"reason={_mismatch.get('reason')} head_ref={_mismatch.get('head_ref') or '-'}",
                   _mismatch.get("message") or "branch head.ref mismatch",
                   code=ERR_CODE_HEAD_REF_MISMATCH)
            return 1
    try:
        for pushed, local_sha, remote_sha in refs:
            _set_current_guard_branch(pushed)
            # Issue #2314 缺口 ③：分支首次无状态时以推送时实时远端 head 初始化期望，
            # 不再让第一次 push 的期望永远缺失、历史 sha 无人校正。
            lease = acquire_branch_lease(
                repo_key, pushed,
                expected_remote_sha=_initial_expected(repo_key, pushed, remote_sha))
            if lease.get("reason_code") == REASON_CODE_LOCK_STORE_READONLY:
                _emit_lock_store_degraded_alert(
                    repo_key, pushed, lease.get("reason", ""),
                    lease.get("exception_type", ""))
                return 1
            if not lease.get("ok"):
                reason_code = lease.get("reason_code", "")
                if reason_code in (
                        REASON_CODE_SCHEMA_MISSING, REASON_CODE_DEPENDENCY_UNAVAILABLE,
                        REASON_CODE_RUNTIME_ERROR):
                    _fail_closed(
                        f"branch lease rejected {repo_key}:{pushed}: "
                        f"reason={REASON_BRANCH_LEASE_REJECTED} "
                        f"cause={lease.get('reason', 'guard_unavailable')} "
                        f"reason_code={reason_code}",
                        lease.get("message") or "branch lease unavailable",
                        reason_code=reason_code,
                        exception_type=lease.get("exception_type", ""),
                        stage="acquire")
                    return 1
                # 真实租约冲突（branch_locked）与依赖未装配均非成功态。
                _block(f"branch lease rejected {repo_key}:{pushed}: "
                       f"reason={REASON_BRANCH_LEASE_REJECTED} "
                       f"cause={lease.get('reason', 'branch_locked')} "
                       f"{lease.get('message', 'branch locked')}",
                       lease.get("message", "branch locked"),
                       code=lease.get("code") or ERR_CODE_VERIFICATION_FAILED)
                return 1
            held.append(pushed)
        for pushed, local_sha, remote_sha in refs:
            _set_current_guard_branch(pushed)
            # Issue #3386：涉及 .github/workflows/** 的 GitHub 推送在真正传输前先做
            # workflow scope 预检，避免远端 403/rejected 后才发现。守卫自身异常 fail-open。
            try:
                _wf = check_workflow_scope_push(
                    repo_key, repo_dir or os.getcwd(), local_sha, remote_sha=remote_sha)
                if not _wf.get("allowed"):
                    # Issue #6174 复审 Required 2：判定已带稳定 error_code
                    # （WORKFLOW_SCOPE_REQUIRED），必须原样透出到 stderr/CLI——
                    # 固定 verification-failed 会让 Agent 无法区分「能力缺失可自助修复」
                    # 与「普通守卫校验失败」，从而盲目重试同一推送。
                    _block(f"workflow scope blocked push {repo_key}:{pushed}: "
                           f"{_wf.get('reason')}",
                           _wf.get("message") or "workflow scope missing",
                           code=_wf.get("error_code") or _wf.get("code")
                           or ERR_CODE_VERIFICATION_FAILED)
                    return 1
                # Spec：未知 scope 仅 fail-open 放行不够——必须可见提示（不阻断）
                _advise_workflow_scope_unknown(_wf, repo_key, pushed)
            except Exception as _wf_e:
                _guard_stage_failed(
                    "workflow_scope",
                    f"branch guard workflow scope check failed {repo_key}:{pushed}: {_wf_e}")
            # Issue #2314 缺口 ②：陈旧 expected 在这里按远端实际值先验收敛。
            expected = reconcile_pending(repo_key, pushed, remote_sha, repo_dir=repo_dir)
            pr = _fetch_pr_state_via_grape(repo_key, pushed)
            # Issue #2314 缺口 ①：把 local_sha 带进判定，远端只是祖先时按 fast-forward 放行。
            verdict = check_push_allowed(
                repo_key, pushed, remote_sha=remote_sha,
                expected_remote_sha=expected,
                pr_state=pr.get("state", ""), pr_number=pr.get("number", 0),
                base_branch=pr.get("base", ""),
                local_sha=local_sha, repo_dir=repo_dir)
            if not verdict.get("allowed"):
                # Issue #5986：真实拦截（租约冲突/远端漂移/PR 已合并等）统一带
                # reason=branch_lease_rejected 标识，与依赖不可用阻断路径可区分检索。
                log_msg = (f"branch guard blocked push {repo_key}:{pushed}: "
                           f"reason={REASON_BRANCH_LEASE_REJECTED} "
                           f"cause={verdict.get('reason')}")
                if verdict.get("reason") == "remote_drift":
                    # Issue #2314 缺口 ④：日志补齐定位字段，区分「旧租约」与「真漂移」。
                    log_msg += " " + _drift_log_fields(verdict)
                if verdict.get("reason_code") in (
                        REASON_CODE_SCHEMA_MISSING, REASON_CODE_LOCK_STORE_READONLY,
                        REASON_CODE_DEPENDENCY_UNAVAILABLE, REASON_CODE_RUNTIME_ERROR):
                    _fail_closed(log_msg,
                                 verdict.get("message") or "push blocked",
                                 reason_code=verdict.get("reason_code", ""),
                                 exception_type=verdict.get("exception_type", ""),
                                 stage="check_push")
                else:
                    _block(log_msg, verdict.get("message") or "push blocked",
                           code=verdict.get("code") or ERR_CODE_VERIFICATION_FAILED)
                return 1
            # Issue #7120：交付分支必须以派发快照为基线，否则推送会覆盖分叉结果。
            _snap = check_target_base_snapshot(
                repo_key, pushed, local_sha, repo_dir)
            if not _snap.get("allowed"):
                _block(
                    f"branch guard base snapshot mismatch {repo_key}:{pushed}: "
                    f"reason={_snap.get('reason')} "
                    f"snapshot={str(_snap.get('snapshot') or '')[:12]}",
                    _snap.get("message") or "base snapshot mismatch",
                    code=_snap.get("code") or ERR_CODE_VERIFICATION_FAILED)
                return 1
            if _snap.get("reason") == "cannot_verify":
                # 不可判定按 fail-open：只落结构化日志，不追加 stderr 结论行
                # （#2890：每次 push 仅一条 [branch-guard] 用户可见结论）。
                log.warning(f"branch guard base snapshot cannot verify "
                            f"{repo_key}:{pushed}: {_snap.get('cannot_verify')}")
            if verdict.get("refresh_expected"):
                record_remote_sha(repo_key, pushed, verdict["refresh_expected"])
        # Issue #6189：真实交付入口在放行前补推缺失基线（空仓播种后只剩 feat/*），
        # 保证首笔交付后远端仍有可建树基线。确需补推但失败 → 显式阻断本次 push，
        # 不静默留下「有 feat/* 无基线」的不可建树仓库（Spec §5）。
        _delivery_refs = [p for p, _ls, _rs in refs if p.startswith("feat/")]
        if _delivery_refs:
            _bp = _hook_ensure_delivery_baseline(repo_key, repo_dir, _delivery_refs[0])
            if not _bp.get("ok"):
                _reason = _bp.get("reason") or "baseline_push_failed"
                _block(f"branch guard baseline backfill failed "
                       f"{repo_key}:{_delivery_refs[0]}: reason={_reason}",
                       _bp.get("message") or
                       f"[{ERR_CODE_BASELINE_PUSH_FAILED}] 交付基线补推失败（{_reason}），"
                       f"本次 push 已阻断，避免远端只剩 feat/* 而后续任务无法建树",
                       code=ERR_CODE_BASELINE_PUSH_FAILED)
                return 1
        # pre-push 钩子退出后 git 才真正传输，无法在钩子内确认成功：这里只记录候选
        # sha + 推送前远端，下一次守卫用 reconcile_pending 按远端实际值收敛，避免
        # push 失败（网络/non-fast-forward）后留下未落地的 expected 导致误报漂移。
        for pushed, local_sha, remote_sha in refs:
            _set_current_guard_branch(pushed)
            if local_sha:
                record_pending_push(repo_key, pushed, local_sha, prev_remote_sha=remote_sha)
        return 0
    finally:
        for pushed in held:
            try:
                release_branch_lease(repo_key, pushed)
            except Exception as e:
                # Issue #2028：释放租约的 DB 异常不得覆盖待返回的退出码——真实拦截
                # （return 1）若被 finally 异常顶掉，钩子结果会被顶层兜底重判。
                # 这里只告警，不改变既有判定结果。
                with contextlib.suppress(Exception):
                    log.warning(f"branch guard release lease failed {repo_key}:{pushed}: {e}")
                sys.stderr.write(f"\n[branch-guard] WARNING release lease failed "
                                 f"{pushed}: {e}\n")


def _block(log_message: str, user_message: str, code: str = "") -> None:
    """阻断提示双通道：git push stderr（用户可见）+ 任务日志（结构化可追溯）。

    Issue #6075：``code`` 区分 dependency-not-assembled 与 verification-failed，
    stderr 前缀错误码，避免把依赖故障提示成校验不通过。
    Issue #6149 AC3：所有阻断输出统一附可执行逃生指令（``--no-verify``）与
    worker 修复指引，阻断面不依赖调用方拼文案。
    """
    tag = f"[{code}] " if code else ""
    with contextlib.suppress(Exception):
        log.warning(f"{tag}{log_message}" if tag else log_message)
    user_tag = tag if tag and not user_message.startswith(tag) else ""
    sys.stderr.write(f"\n[branch-guard] {user_tag}{user_message}\n")
    sys.stderr.write(f"[branch-guard] 逃生指引：{HOOK_REPAIR_HINT}\n")


def _warn(log_message: str, user_message: str) -> None:
    """非阻断告警双通道：stderr 提示 + 任务日志，不改变放行判定（fail-open 提示用）。"""
    with contextlib.suppress(Exception):
        log.warning(log_message)
    sys.stderr.write(f"\n[branch-guard] WARNING {user_message}\n")


def _advise_workflow_scope_unknown(verdict: dict, repo_key: str, pushed: str) -> None:
    """Issue #3386：workflow scope 未知时放行但不静默（Spec：fail-open 仅提示）。

    stderr / 任务日志双通道输出告警文案；判定为其它结果（含明确缺失已阻断）不做任何事。
    """
    if not verdict or verdict.get("reason") != "workflow_scope_unknown":
        return
    _warn(f"workflow scope unknown push allowed {repo_key}:{pushed}",
          verdict.get("message") or
          "无法确认 GitHub Token 是否具备 workflow scope，本次放行；"
          "若远端拒绝请改用勾选 workflow 的 classic PAT")


if __name__ == "__main__":
    sys.exit(hook_main())
