"""Coding 交付核实统一入口（Issue #4440）。

背景：要求 PR 交付的 Coding 工作流（如 atomcode-bug-fix）以 ACP ``end_turn``
提前结束后，收尾链路会把任务/事件记录为成功，但可能没有任何可核实的交付物
（无提交/推送/关联 PR），QA 无法验证交付，错误的成功记录放行未交付任务进入
下游（QA/自动流转）。

本模块是唯一的「交付核实」校验入口（两条收尾路径共用，禁止各自分叉）：

- 远程 Worker 收尾：``service.complete_task()`` 成功记录前调用；
- direct 收尾：``direct_executor._execute_agent_inner`` 写成功终态前调用。

行为语义（fail-closed）：

- 对 A2A 派发进入（``event_type=a2a_event``）的 coding 任务一律核实：流水线
  已按节点派发 coding，交付目标就是可核实 PR，不受 skill 清单限制。A2A 进入
  但无关联 PR 记 ``zero_delivery``（零交付），不置 completed。
- 仅对配置了交付核实的 Coding 工作流生效（默认 ``atomcode-bug-fix``，可用环境
  变量 ``GRAPE_DELIVERY_VERIFY_SKILLS`` 覆盖，逗号分隔）；非 A2A 且未命中清单的
  Coding 工作流 ``applies=False`` 直接放行，行为零改动。
- 按原需求编号查询托管平台关联 PR（open/merged/closed 全量，PR↔Issue 关联
  判据与 IM 通知同源）。
- 核实通过（存在关联 PR）→ ``delivered=True``，正常记录成功并推进。
- 无关联 PR / 查询失败（网络/权限/平台异常/无 bot token/无需求编号）→
  ``delivered=False`` 并携带 ``code`` + ``reason``，调用方改记
  「Coding 未交付」非成功终态，停止成功路径自动推进。
- 查询超时 ≠ 无 PR：全量翻页在数万 PR 的仓库会拖到墙钟超时，把已关联 PR 漏成
  「无 PR」并误判 failed（Issue #6813）。反查按 Issue/head 定向命中即停，未命中
  再回退有界分页扫描（覆盖不低于全量列举）。查询在带超时的子线程执行
  （``GRAPE_DELIVERY_VERIFY_TIMEOUT_SECONDS``，默认 15s），超时后按
  ``GRAPE_DELIVERY_VERIFY_ATTEMPTS``（默认 2 次）重试；仍超时
  置 ``code=pr_query_pending`` + ``delivered=False`` + ``pending_recheck=True``：
  ``is_delivery_unverified`` 因 ``pending_recheck`` 返回 False，调用方据此不判失败。
  ``pending_recheck_entry`` 把 code/issue/next_step/repo_key 落 ``agent_tasks.errors``；
  ``recheck_pending_delivery`` 是读取该记录的复核钩子，清扫调度每轮用它重跑查询，
  命中关联 PR 即清除待复核项。
- PR 订阅伪 issue_id（``#pr_<n>_<scene>``）不是新需求交付目标，``applies=False``
  跳过核实：worker 与 direct 走同一判定，避免「worker 判未交付 / direct 豁免」的
  双路径不对称（direct 侧同时保留 ``evt._pr_sub_pr_number`` 显式守卫）。
"""
from __future__ import annotations

import logging
import os
import threading

log = logging.getLogger("devops-bot")

# 默认启用交付核实的工作流（skill 名，大小写不敏感）。
DEFAULT_DELIVERY_VERIFY_SKILLS = ("atomcode-bug-fix",)
# 环境变量：逗号分隔的 skill 清单，覆盖默认值（空/未设置 = 默认）。
ENV_DELIVERY_VERIFY_SKILLS = "GRAPE_DELIVERY_VERIFY_SKILLS"
# 环境变量：PR 查询墙钟超时（秒），默认 15，非法值回退默认。
ENV_DELIVERY_VERIFY_TIMEOUT = "GRAPE_DELIVERY_VERIFY_TIMEOUT_SECONDS"
# Policy bound（策略性数值，非实测推导）：PR 查询单次尝试的墙钟上限，目的是
# 不长时间占用收尾请求线程（docs/issue-4440/spec.md「瞬时故障降级」段的定性
# 要求）。env override: GRAPE_DELIVERY_VERIFY_TIMEOUT_SECONDS。
# <undecided: 需要托管平台大规模仓库的查询耗时分布，才能把该值从 policy bound
# 收敛为实测上界；待决策项已在 MR 正文登记>
DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS = 15.0

# 环境变量：PR 查询超时后的尝试次数，默认 2，非法值回退默认。
ENV_DELIVERY_VERIFY_ATTEMPTS = "GRAPE_DELIVERY_VERIFY_ATTEMPTS"
# 超时后的尝试次数（Policy bound，策略性数值，非实测推导）：超时是「查询未完成」
# 而非「无 PR」，一次重试给短暂网络抖动留余地；次数有界，避免长时间占用收尾线程
# （最坏耗时 ≈ 次数 × 超时）。env override: GRAPE_DELIVERY_VERIFY_ATTEMPTS。
# <undecided: 需要托管平台大规模仓库的查询耗时分布与重试命中收益，才能把该值收敛；
# 待决策项已在 docs/issue-6813/pending-values.md 登记>
DEFAULT_DELIVERY_VERIFY_ATTEMPTS = 2
# 超时错误前缀：find_delivery_prs 用它回传「待复核」语义，区别于真正的查询失败。
DELIVERY_QUERY_TIMEOUT_MARKER = "PR 查询超时"
# 定向反查的分页扫描上限：取值 20 页 × 100，使未命中时的回退扫描覆盖不低于全量
# 列举；head 命中时早停，避免分支已合并/删除或 head 非精确 feat/issue-N 的关联 PR
# 落在后页被漏判（Issue #6813）。
DELIVERY_VERIFY_ISSUE_LOOKUP_MAX_PAGES = 20

# 未通过核实的机器可读错误码（写 agent_tasks.errors / 事件 failure_info）。
DELIVERY_UNVERIFIED_ERROR_CODE = "CODING_DELIVERY_UNVERIFIED"

# 组织派发节点（org-dispatch-cli）的交付物是「子 Issue + dispatch 记录」，不产 PR；
# Issue #6390 的「A2A 零交付」只针对代码交付型 coding，不能把派发节点判失败。
DISPATCH_ONLY_SKILLS = frozenset({"org-dispatch-cli"})

# 未交付状态文案前缀（事件 result / result_text 展示用）。
DELIVERY_NOT_DELIVERED_PREFIX = "Coding 未交付"

# 核实结果 code 常量（调用方/测试统一引用，禁止散落硬编码字符串）。
DELIVERY_CODE_NO_ISSUE_NUMBER = "no_issue_number"
DELIVERY_CODE_PR_QUERY_FAILED = "pr_query_failed"
# Issue #6813：查询超时的中间态——待复核，不计失败（is_delivery_unverified 排除）。
DELIVERY_CODE_PR_QUERY_PENDING = "pr_query_pending"
# 待复核记录的结构化错误码（落 agent_tasks.errors，供复核钩子/人工检索）。
DELIVERY_PENDING_RECHECK_CODE = "CODING_DELIVERY_RECHECK_PENDING"
DELIVERY_CODE_NO_LINKED_PR = "no_linked_pr"
# Issue #6390：A2A 进入的 coding 任务以「产出可核实 PR」为交付目标；无关联 PR
# 即零交付——与通用「无关联 PR」区分开，给出独立的可操作下一步。
DELIVERY_CODE_ZERO_DELIVERY = "zero_delivery"
A2A_ENTRY_EVENT_TYPE = "a2a_event"
ZERO_DELIVERY_NEXT_STEP = (
    "确认本次改动已提交并推送，且已创建关联 Issue 的 PR；"
    "若工作区无任何提交，重新派发 coding 并核对交付物")
# Issue #6813：超时待复核的可执行下一步（落 agent_tasks.errors 的 next_step）。
PENDING_RECHECK_NEXT_STEP = (
    "稍后在托管平台复核该 Issue 是否已有开放/已合并 PR；确认存在后结案，"
    "仍超时则记录后择机重试")

# ===== Issue #5370：codearts 拒绝写 + 零产出（fail-closed，同 #4440 语义族）=====
# 缺陷：安装器 wrapper 覆盖 KERNEL_DATA_DIR → per-task 写权限白名单从未生效，无 TTY 下
# Write/Edit 一律被拒；bash 走 --auto 不受该闸门约束，于是「bash 一切正常、落盘全拒、
# 任务仍记 completed、exit=0」。判定证据 = 输出含拒绝写标记 ∧ 工作区无 git 改动/commit。
# 命中即不得记为纯成功：cause code = codearts_write_denied，结构化错误码 = CODEARTS_WRITE_DENIED。
CODEARTS_WRITE_DENIED_CODE = "codearts_write_denied"
CODEARTS_WRITE_DENIED_ERROR_CODE = "CODEARTS_WRITE_DENIED"
CODEARTS_WRITE_DENIED_PREFIX = "codearts 写权限被拒且零产出"
# 拒绝写证据标记（codearts/opencode 同源 permission 闸门的输出形态）；env 可覆盖，
# 便于灰度期按实测输出补齐标记而不改代码。
DEFAULT_WRITE_DENIED_MARKERS = (
    "permission requested:",
    "permission.asked",
    "permission denied:",
    "permission denied by policy",
)
ENV_WRITE_DENIED_MARKERS = "GRAPE_CODEARTS_WRITE_DENIED_MARKERS"
# git 探测墙钟上限（秒）：工作区可能在慢盘/大仓库上，但收尾线程不能被单次探测卡住。
# Policy 初值 10s（Issue #5370 Spec，未做最大工作区 P99 实测前不收紧）；env 可覆盖以便灰度期按实测调参。
CODEARTS_GIT_PROBE_TIMEOUT_SECONDS = 10.0
ENV_GIT_PROBE_TIMEOUT = "GRAPE_CODEARTS_GIT_PROBE_TIMEOUT_SECONDS"
# commit 判窗时钟容差（秒）：`git log -1 --format=%ct` 的 committer 时间戳按 worker 本地钟写入，
# 与任务 started_at（since_epoch）可能有节点间钟差；容差内（>= since_epoch - 本值）的 commit 仍算
# 本次执行窗口内产出。来源：Issue #5370 Spec 策略初值 60s（未实测 worker/git 服务器钟差分布，
# 实测后回填 Spec；收紧为 0 会把钟差场景误判零产出，故不默认取 0）。env 可覆盖。
COMMIT_CLOCK_SKEW_TOLERANCE_SECONDS = 60
ENV_COMMIT_CLOCK_TOLERANCE = "GRAPE_CODEARTS_COMMIT_CLOCK_TOLERANCE_SECONDS"

# prometheus 计数器（注册失败降级 None，不阻断收尾路径；模式与
# stale_uid.py 的 _stale_uid_total 一致：本模块是唯一定义点，tests 直接
# import 本模块，不经第二处注册）。
_delivery_verify_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    from prometheus_client import Counter as _PC
    from src.domains.insight import public as _obs_public
    _delivery_verify_total = _PC(
        "grape_runtime_delivery_verify_total",
        "coding delivery verification outcomes by result code (issue #4440)",
        ["outcome"], registry=_obs_public.prometheus_registry())
except Exception as _e:  # noqa: BLE001
    _delivery_verify_total = None
    log.warning(f"delivery verify counter unavailable: {type(_e).__name__}: {_e}")


_codearts_write_denied_total = None
try:  # pragma: no cover - worker 包无 prometheus_client，降级分支难在单测覆盖
    from prometheus_client import Counter as _PC2
    from src.domains.insight import public as _obs_public2
    _codearts_write_denied_total = _PC2(
        "grape_codearts_write_denied_total",
        "codearts tasks demoted from success because writes were denied and the "
        "worktree had no changes (issue #5370)",
        registry=_obs_public2.prometheus_registry())
except Exception as _e2:  # noqa: BLE001
    _codearts_write_denied_total = None
    log.warning(f"codearts write-denied counter unavailable: {type(_e2).__name__}: {_e2}")


def _bump_codearts_write_denied_metric() -> None:
    """命中判定单点埋点（注册降级时静默跳过，埋点失败不改判定）。"""
    if _codearts_write_denied_total is None:
        return
    try:
        _codearts_write_denied_total.inc()
    except Exception:  # noqa: BLE001
        log.warning("codearts write-denied metric bump failed")


def _bump_delivery_verify_metric(result) -> None:
    """核实结果单点埋点（A13）：只对 applies=True 的核实计数，未命中清单不计。

    outcome 取值 = delivered / no_issue_number / pr_query_failed /
    pr_query_pending / no_linked_pr / zero_delivery，与 DELIVERY_CODE_* 常量同源；
    注册降级时静默跳过（Metrics 不可用不影响判定）。
    """
    r = result or {}
    if not _delivery_verify_total or not r.get("applies"):
        return
    outcome = "delivered" if r.get("delivered") else (r.get("code") or "unknown")
    try:
        _delivery_verify_total.labels(outcome=outcome).inc()
    except Exception:  # noqa: BLE001 - 埋点失败不改变核实判定
        log.warning("delivery verify metric bump failed")


def _verify_timeout_seconds() -> float:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_TIMEOUT) or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS
    except ValueError:
        val = DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS
    return val if val > 0 else DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS


def _verify_attempts() -> int:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_ATTEMPTS) or "").strip()
    if not raw:
        return DEFAULT_DELIVERY_VERIFY_ATTEMPTS
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_DELIVERY_VERIFY_ATTEMPTS
    return val if val >= 1 else DEFAULT_DELIVERY_VERIFY_ATTEMPTS


def _pr_numbers(prs) -> list:
    """从关联 PR 列表提取正整数编号（number 缺省回退 iid，非法值跳过）。"""
    numbers = []
    for p in prs:
        try:
            n = int(p.get("number") or p.get("iid") or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            numbers.append(n)
    return numbers


def is_delivery_unverified(result) -> bool:
    """统一未交付判定（``delivered is False`` 且未标记待复核）。

    超时降级（``pending_recheck=True``）是中间态：查询未完成不等于未交付，
    不计入未交付，避免把已交付任务误判 failed（Issue #6813）。
    """
    return (bool(result) and result.get("delivered") is False
            and not result.get("pending_recheck"))


def delivery_unverified_error_entry(result, skill: str = "") -> dict:
    """统一构造 agent_tasks.errors 结构化错误项（错误码 + code + 原因 + 下一步 + skill）。"""
    r = result or {}
    return {"error_code": DELIVERY_UNVERIFIED_ERROR_CODE,
            "code": r.get("code") or "",
            "message": r.get("reason") or "",
            "next_step": r.get("next_step") or "",
            "skill": skill or ""}


def pending_recheck_entry(result, skill: str = "") -> dict:
    """构造待复核（pr_query_pending）的 agent_tasks.errors 结构化记录。

    超时不判失败，但「待复核」不能只剩一条日志：落库 code/issue/repo_key/next_step
    后，任务详情可检索，清扫调度经 ``recheck_pending_delivery`` 重跑查询。
    """
    r = result or {}
    return {"error_code": DELIVERY_PENDING_RECHECK_CODE,
            "code": r.get("code") or DELIVERY_CODE_PR_QUERY_PENDING,
            "issue": r.get("issue_number") or 0,
            "repo_key": r.get("repo_key") or "",
            "message": r.get("reason") or "",
            "next_step": r.get("next_step") or PENDING_RECHECK_NEXT_STEP,
            "skill": skill or ""}


def recheck_pending_delivery(entry) -> dict:
    """复核钩子：按落库的待复核记录重跑 PR 查询。

    ``entry`` 取自 ``agent_tasks.errors`` 中 ``error_code=CODING_DELIVERY_RECHECK_PENDING``
    的项，由清扫调度（``cleanup.sweep_pending_delivery_recheck_once``）逐轮调用，
    运维也可按记录手工重跑。返回 ``{"delivered", "code", "reason", "prs"}``：
    ``delivered=True`` 表示关联 PR 已可见、待复核可结案；仍 pending/失败则保留记录
    并给出原因。
    """
    r = entry or {}
    repo_key = str(r.get("repo_key") or "")
    num = _issue_number_of(r.get("issue"))
    if not repo_key or not num:
        return {"delivered": False, "code": DELIVERY_CODE_PR_QUERY_FAILED,
                "reason": "待复核记录缺少 repo_key/issue，无法复核", "prs": []}
    try:
        prs, err = find_delivery_prs(repo_key, num)
    except Exception as e:  # noqa: BLE001 - 复核失败按查询失败返回，不静默结案
        return {"delivered": False, "code": DELIVERY_CODE_PR_QUERY_FAILED,
                "reason": f"复核查询异常：{str(e)[:200]}", "prs": []}
    if err:
        code = (DELIVERY_CODE_PR_QUERY_PENDING
                if err.startswith(DELIVERY_QUERY_TIMEOUT_MARKER)
                else DELIVERY_CODE_PR_QUERY_FAILED)
        return {"delivered": False, "code": code, "reason": err, "prs": []}
    if not prs:
        return {"delivered": False, "code": DELIVERY_CODE_NO_LINKED_PR,
                "reason": f"Issue #{num} 复核仍无关联 PR", "prs": []}
    numbers = _pr_numbers(prs)
    return {"delivered": True, "code": "", "reason": "复核通过", "prs": numbers}


def not_delivered_message(result) -> str:
    """统一「Coding 未交付」展示文案（事件 result / result_text 前缀）。"""
    r = result or {}
    msg = f"⚠️ {DELIVERY_NOT_DELIVERED_PREFIX}：{r.get('reason') or ''}"
    next_step = str(r.get("next_step") or "").strip()
    if next_step:
        msg += f"（下一步：{next_step}）"
    return msg


def delivery_verify_skills() -> tuple:
    """返回启用交付核实的 skill 清单（小写）。env 覆盖默认；非法值回退默认。"""
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_SKILLS) or "").strip()
    if not raw:
        return DEFAULT_DELIVERY_VERIFY_SKILLS
    items = tuple(s.strip().lower() for s in raw.split(",") if s.strip())
    return items or DEFAULT_DELIVERY_VERIFY_SKILLS


def is_a2a_entered(event_type) -> bool:
    """任务是否由 A2A 派发进入（``a2a_event``）；A2A 进入的 coding 必须核实交付。"""
    return str(event_type or "").strip().lower() == A2A_ENTRY_EVENT_TYPE


def delivery_verify_applies(agent_type: str, skill: str,
                            entered_via_a2a: bool = False) -> bool:
    """判定该任务是否需要交付核实。

    coding agent 且满足以下任一：
    - A2A 进入：流水线已按节点派发 coding，交付目标就是可核实 PR，不受 skill 清单限制；
    - skill 命中核实清单（既有 #4440 口径）。
    非 coding / 非 A2A 且 skill 未命中清单 → 不核实（行为零改动）。
    """
    if (agent_type or "").strip().lower() != "coding":
        return False
    s = (skill or "").strip().lower()
    if s in DISPATCH_ONLY_SKILLS:
        return False
    if entered_via_a2a:
        return True
    if not s:
        # 显式留痕：skill 缺失时跳过核实（fail-open），避免「静默放行」不可观测。
        log.warning("delivery verify: empty skill for coding task; "
                    "skip verification (fail-open)")
        return False
    return s in delivery_verify_skills()


def _issue_text(issue_id) -> str:
    """规范化 issue_id 文本（去空白与前导 ``#``），供伪 id / 编号解析共用。"""
    return str(issue_id or "").strip().lstrip("#")


def is_pr_subscription_issue_id(issue_id) -> bool:
    """PR 订阅伪 issue_id（``#pr_123_scene``）——不是新需求交付目标。"""
    return _issue_text(issue_id).lower().startswith("pr")


def _issue_number_of(issue_id) -> int:
    """从 issue_id 解析原需求编号；PR 订阅伪 issue_id（#pr_123 等）返回 0。"""
    text = _issue_text(issue_id)
    if not text or is_pr_subscription_issue_id(issue_id):
        return 0
    digits = "".join(ch for ch in text if ch.isdigit())
    try:
        num = int(digits) if digits else 0
    except ValueError:
        num = 0
    return num if num > 0 else 0


def _find_delivery_prs_now(repo_key: str, issue_number: int):
    """实际执行 PR 查询（在带超时的子线程内调用）。返回 ``(prs, error)``。"""
    from src.domains.runtime.issues_center import _pr_related_issue_nums, _pr_vcs_client

    client = _pr_vcs_client(repo_key)
    if client is None:
        return [], "仓库未配置 bot token，无法查询托管平台 PR"
    # 定向反查优先（Issue #6813）：按 Issue/head 命中即停，避免全量翻页超时；
    # 客户端无该能力（老桩/降级实现）时回退全量路径，保持行为兼容。
    _lookup = getattr(client, "list_prs_for_issue", None)
    try:
        if callable(_lookup):
            resp = _lookup(issue_number, head=f"feat/issue-{issue_number}",
                           max_pages=DELIVERY_VERIFY_ISSUE_LOOKUP_MAX_PAGES)
        else:
            resp = client.list_prs(state="all")
    except Exception as e:  # 网络/平台异常：查询失败，不得静默放行
        return [], f"PR 查询异常：{str(e)[:200]}"
    if isinstance(resp, dict):
        # VcsApiClient 契约：查询失败返回 {"error": ...}
        return [], f"PR 查询失败：{str(resp.get('error') or resp)[:200]}"
    matched = []
    for pr in (resp or []):
        if isinstance(pr, dict) and issue_number in _pr_related_issue_nums(pr):
            matched.append(pr)
    return matched, ""


def find_delivery_prs(repo_key: str, issue_number: int):
    """按原需求编号查关联 PR（带墙钟超时 + 超时单次重试）。

    Returns:
        ``(prs, error)``：``error`` 非空 = 查询未成功；其中前缀为
        ``DELIVERY_QUERY_TIMEOUT_MARKER`` 表示「超时待复核」（查询未完成，
        不等于无 PR），其余为真正的查询失败。``prs`` 为关联 PR 列表（可核实）。
    """
    timeout = _verify_timeout_seconds()
    attempts = _verify_attempts()
    err = ""
    for attempt in range(1, attempts + 1):
        box = {}

        def _run(_box=box):
            try:
                _box["result"] = _find_delivery_prs_now(repo_key, issue_number)
            except Exception as e:  # noqa: BLE001 - 子线程异常转交给调用方 fail-closed
                _box["error"] = e

        t = threading.Thread(target=_run, name="delivery-verify-prs", daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            err = f"{DELIVERY_QUERY_TIMEOUT_MARKER}（>{timeout:g}s，第 {attempt} 次）"
            log.warning(f"delivery verify: pr lookup timeout repo={repo_key} "
                        f"issue=#{issue_number} attempt={attempt}/{attempts}")
            continue
        if "error" in box:
            return [], f"PR 查询异常：{str(box['error'])[:200]}"
        return box.get("result") or ([], "")
    return [], err


def write_denied_markers() -> tuple:
    """拒绝写证据标记清单（env 覆盖默认，空/非法回退默认）。"""
    raw = (os.environ.get(ENV_WRITE_DENIED_MARKERS) or "").strip()
    if not raw:
        return DEFAULT_WRITE_DENIED_MARKERS
    items = tuple(s.strip().lower() for s in raw.split(",") if s.strip())
    return items or DEFAULT_WRITE_DENIED_MARKERS


def _env_float(name: str, default: float, minimum: float) -> float:
    """读 env 浮点配置：缺失/非法/低于下限回退默认（fail-safe，不因配置笔误改变判定口径）。"""
    raw = (os.environ.get(name) or "").strip()
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if val >= minimum else default


def git_probe_timeout_seconds() -> float:
    """git 探测墙钟上限（env 覆盖；下限 1s 防误配为 0 导致探测形同虚设）。"""
    return _env_float(ENV_GIT_PROBE_TIMEOUT, CODEARTS_GIT_PROBE_TIMEOUT_SECONDS, 1.0)


def commit_clock_tolerance_seconds() -> int:
    """commit 判窗时钟容差（env 覆盖；允许 0=按纯窗口判，但不允许负值）。"""
    return int(_env_float(ENV_COMMIT_CLOCK_TOLERANCE, COMMIT_CLOCK_SKEW_TOLERANCE_SECONDS, 0.0))


def has_write_denied_evidence(result_text) -> bool:
    """输出中是否出现拒绝写标记（大小写不敏感）。"""
    text = str(result_text or "").lower()
    if not text:
        return False
    return any(marker in text for marker in write_denied_markers())


def _git_probe(workdir: str, *args) -> tuple:
    """在 workdir 跑只读 git 命令：``(returncode, stdout)``；异常返回 ``(-1, 原因)``。"""
    import subprocess
    try:
        p = subprocess.run(["git", "-C", workdir, *args], capture_output=True,
                           text=True, timeout=git_probe_timeout_seconds())
    except Exception as e:  # noqa: BLE001 - git 缺失/超时都算「探测不到改动」
        return -1, f"{type(e).__name__}: {e}"[:200]
    return p.returncode, (p.stdout or "").strip()


def _iso_to_epoch(value) -> float:
    """``started_at``（ISO 8601）→ epoch 秒；解析失败返回 0（调用方退化判据）。"""
    from datetime import datetime, timezone
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    # PR #2856 QA CS3：无时区裸串按 UTC 解析——按本地时区会在东八区主机把
    # since 窗口放宽 8h，窗口前的 commit 可能被算作本次交付证据。
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return 0.0


def _delivery_platform_dirt() -> tuple:
    """平台物化产物（不作为「交付证据」）的名字/前缀，复用 repogit 脏检测白名单单一真源。

    平台在任务执行期间会往工作区写自有辅助文件（租约标记、.skills/ 等物化目录、
    askpass 脚本），它们以未跟踪条目出现在 ``git status --porcelain`` 里——据此判
    「有交付」会把平台自产物当成交付证据，零产出门禁（#5370）因此漏判
    （第 4 轮复审 F2）。口径与 repogit 工作区脏检测完全一致，避免两处漂移。
    返回 ``(names, prefixes)``：names 为顶层文件精确匹配，prefixes 为目录/带后缀前缀。
    """
    from src.domains.runtime.engine import repogit as _rg
    return tuple(_rg._DIRT_IGNORE_NAMES), tuple(_rg._DIRT_IGNORE_PREFIXES)


def _porcelain_paths(line: str) -> list:
    """从 ``git status --porcelain`` 一行里提取涉及的路径（rename 两侧都返回）。

    格式：``XY PATH``（X/Y 为状态字母，空格占位），rename 为 ``R  ORIG -> DEST``，
    PATH 可能带引号（含空格/特殊字符时）。只做前缀判据所需的粗解析，不追求转义解码。
    """
    s = (line or "")[3:] if len(line or "") > 3 else ""
    out = []
    for part in s.split(" -> "):
        part = part.strip()
        if not part:
            continue
        if part.startswith('"') and part.endswith('"') and len(part) >= 2:
            part = part[1:-1]
        out.append(part)
    return out


def _filter_platform_artifacts(porcelain_lines) -> list:
    """过滤掉「平台物化产物」行，返回真实交付改动行。"""
    names, prefixes = _delivery_platform_dirt()
    kept = []
    for line in porcelain_lines or []:
        if not isinstance(line, str) or not line.strip():
            continue
        paths = _porcelain_paths(line)
        if not paths:
            kept.append(line)
            continue
        is_platform = False
        for p in paths:
            if p in names or any(p.startswith(pr) for pr in prefixes):
                is_platform = True
                break
        if not is_platform:
            kept.append(line)
    return kept


def workdir_has_delivery_evidence(workdir: str, since: str = "") -> tuple:
    """工作区是否已有交付证据（``(has_evidence, 依据)``，只读探测，不修改仓库）。

    判据（任一成立即有证据，任务不算零产出）：
    1. ``git status --porcelain`` 非空（未提交改动）；
    2. 本次执行窗口内产生过 commit（``since`` 来自任务 started_at）；
    3. 存在未推送到任何远端的分支 commit（``HEAD --not --remotes``）；
    4. 工作区不是 git 仓库 → 保守返回 ``(False, 原因)``（fail-closed）。
    5. 探测失败（git 缺失/超时等异常，returncode=-1）且未找到任何证据 → 返回
       ``(False, "git 探测失败…")``——第三态（PR #2879 QA CS3-08）：调用方须把
       「探测失败」与「工作区干净」区分开，不得把探测故障归因为白名单缺陷。
    """
    wd = str(workdir or "").strip()
    if not wd or not os.path.isdir(wd):
        return False, f"workdir 不可用（{wd or '<empty>'}）"
    _probe_failures = []
    rc, out = _git_probe(wd, "rev-parse", "--is-inside-work-tree")
    if rc == -1:
        _probe_failures.append(out)
    if rc != 0 or out != "true":
        if _probe_failures:
            return False, f"git 探测失败（{_probe_failures[0][:120]}），无法确认工作区交付状态"
        return False, f"workdir 非 git 仓库（{(out or '')[:80]}）"
    rc, out = _git_probe(wd, "status", "--porcelain")
    if rc == -1:
        _probe_failures.append(out)
    elif rc == 0 and out:
        # 第 4 轮复审 F2：平台物化产物（.grape-workspace-lease.json / .skills/ 等）
        # 不算交付证据——过滤后再判「有改动」，否则零产出门禁会把平台自产物误当交付。
        _real = _filter_platform_artifacts(out.splitlines())
        if _real:
            return True, f"git status 有 {len(_real)} 条改动（过滤平台物化产物后）"
    since_epoch = _iso_to_epoch(since)
    if since_epoch:
        # 用 commit 时间戳直接比较（不走 `git log --since`：未来时间戳会被 git 归一为
        # now，把窗口前的 commit 也判成窗口内，2026-12-03 单测实测）。
        rc, out = _git_probe(wd, "log", "-1", "--format=%H %ct")
        if rc == -1:
            _probe_failures.append(out)
        else:
            _parts = (out or "").split()
            if rc == 0 and len(_parts) >= 2 and _parts[1].isdigit():
                if int(_parts[1]) >= int(since_epoch) - commit_clock_tolerance_seconds():
                    return True, f"本次执行窗口内有 commit {_parts[0][:12]}"
    rc, out = _git_probe(wd, "rev-list", "--count", "HEAD", "--not", "--remotes")
    if rc == -1:
        _probe_failures.append(out)
    elif rc == 0 and out.isdigit() and int(out) > 0:
        return True, f"有 {out} 个未推送 commit"
    if _probe_failures:
        return False, (f"git 探测失败（{_probe_failures[0][:120]}），"
                       f"无法确认工作区交付状态")
    return False, "工作区干净且无本次执行产生的 commit"


def detect_codearts_write_denied(result_text, workdir: str = "", engine: str = "",
                                 since: str = "") -> dict:
    """Issue #5370：判定「拒绝写 ∧ 零产出」。

    Returns:
        ``{"applies", "denied", "code", "reason", "evidence"}``：
        - ``applies=False``：非 codearts 引擎或无拒绝写证据（零行为改动）；
        - ``applies=True, denied=True``：拒绝写证据成立且工作区无改动/commit；
        - ``applies=True, denied=False``：有拒绝写证据但工作区已有改动（不判零产出，
          ``reason`` 记录「已产生改动」依据，供日志核对）。
    """
    result = {"applies": False, "denied": False, "code": "", "reason": "", "evidence": ""}
    eng = str(engine or "").strip().lower()
    # PR #2856 QA Optional：要求**显式** codearts 引擎。引擎标签缺失时不得参与判定——
    # 否则其它引擎的输出若含通用 permission 文案会被误判零产出（空引擎 → 零行为改动）。
    if "codearts" not in eng:
        return result
    if "acp" in eng:
        # ACP 模式刻意不重定向 KERNEL_DATA_DIR（codearts_acp.prepare_env，重定向会触发
        # 空库 migration 等已知问题），per-task 白名单缺陷不适用 → 本单范围外，零行为改动。
        return result
    if not has_write_denied_evidence(result_text):
        return result
    result["applies"] = True
    result["evidence"] = "permission-denied marker in agent output"
    has_evidence, why = workdir_has_delivery_evidence(workdir, since)
    if has_evidence:
        result["reason"] = f"拒绝写证据存在但工作区已有交付（{why}），不判零产出"
        log.info(f"codearts write-denied: not demoting, worktree has evidence ({why})")
        return result
    if why.startswith("git 探测失败"):
        # PR #2879 QA CS3-08：探测失败 ≠ 工作区干净。git 缺失/超时/大仓慢盘时
        # 无法核实零产出，改判 failed 会把探测故障误归因为白名单缺陷——
        # 本态不降级（denied=False），reason 显式标注探测失败供日志/复盘核对。
        result["denied"] = False
        result["reason"] = f"拒绝写证据存在但 {why}，不降级（避免把探测故障误归因为白名单缺陷）"
        log.warning(f"codearts write-denied: probe failed, not demoting ({why})")
        return result
    result.update(denied=True, code=CODEARTS_WRITE_DENIED_CODE,
                  reason=("输出含拒绝写证据且工作区无 git 改动/commit"
                          f"（{why}）：per-task 写权限白名单未生效，任务零产出"))
    log.warning(f"codearts write-denied detected: {result['reason']}")
    _bump_codearts_write_denied_metric()
    return result


def codearts_write_denied_result(reason: str = "") -> dict:
    """服务端按 worker 上报的 write_denied 证据构造判定结果（不重复探测工作区）。

    worker 与工作区在同一节点，证据（拒绝写标记 ∧ 无 git 改动/commit）已在
    ``detect_codearts_write_denied`` 中核实；服务端只做终态改判，故这里直接给出
    ``denied=True`` 的判定结果，字段与 detect 的返回同形（便于复用错误码/文案构造）。
    """
    # F1②（PR #2851 架构第 4 轮，#2879 未随迁）：worker 上报 write_denied 的主要
    # 路径（complete_task 改判）此前不产生计数——master 侧按判定单点自增，灰度期
    # 才能量化止损效果。
    _bump_codearts_write_denied_metric()
    return {
        "applies": True,
        "denied": True,
        "code": CODEARTS_WRITE_DENIED_CODE,
        "reason": reason or (
            "codearts 写权限被拒（permission requested）且工作区无 git 改动/commit"
            "（worker 侧核实）：per-task 写权限白名单未生效，任务零产出"),
        "evidence": "worker-reported write_denied",
    }


def is_codearts_write_denied(result) -> bool:
    """统一零产出判定（``denied=True`` 才降级，``applies=False`` 不算）。"""
    return bool(result) and result.get("denied") is True


def codearts_write_denied_error_entry(result, skill: str = "") -> dict:
    """统一构造 agent_tasks.errors 结构化错误项（错误码 + code + 原因 + skill）。"""
    r = result or {}
    return {"error_code": CODEARTS_WRITE_DENIED_ERROR_CODE,
            "code": r.get("code") or CODEARTS_WRITE_DENIED_CODE,
            "message": r.get("reason") or "",
            "skill": skill or ""}


def codearts_write_denied_message(result) -> str:
    """统一「codearts 写权限被拒且零产出」展示文案（事件 result / result_text 前缀）。"""
    r = result or {}
    return f"⚠️ {CODEARTS_WRITE_DENIED_PREFIX}（{r.get('code') or CODEARTS_WRITE_DENIED_CODE}）：{r.get('reason') or ''}"


def verify_coding_delivery(repo_key: str, issue_id, agent_type: str, skill: str,
                           entered_via_a2a: bool = False) -> dict:
    """统一交付核实入口（远程 Worker / direct 两条收尾路径共用）。

    Args:
        repo_key: 仓库键（如 ``gitcode:owner/repo``）。
        issue_id: 原需求编号（``#1842`` / ``1842``；PR 订阅伪 id 无法核实）。
        agent_type: 任务 agent 类型（仅 ``coding`` 生效）。
        skill: 任务绑定的 skill/工作流名（命中核实清单才生效）。
        entered_via_a2a: 任务是否由 A2A 派发进入；是则不受 skill 清单限制。

    Returns:
        ``{"applies": bool, "delivered": bool, "code": str, "reason": str,
        "next_step": str, "prs": list}``；``delivered=False`` 时 ``code`` ∈
        ``no_issue_number`` / ``pr_query_failed`` / ``no_linked_pr`` /
        ``zero_delivery``（A2A 进入但无关联 PR）。查询超时返回
        ``code=pr_query_pending`` + ``pending_recheck=True``（待复核，不计失败）。
        非核实工作流返回 ``applies=False, delivered=True``（零行为改动）。
    """
    result = {"applies": False, "delivered": True, "code": "", "reason": "",
              "next_step": "", "prs": []}
    if not delivery_verify_applies(agent_type, skill, entered_via_a2a):
        return result
    if is_pr_subscription_issue_id(issue_id):
        # PR 订阅任务是对既有 PR 的跟进，不要求新交付 PR；worker/direct 同口径跳过。
        log.info(f"delivery verify: skip PR-subscription pseudo issue_id={issue_id!r}")
        return result
    result["applies"] = True
    result["repo_key"] = repo_key
    num = _issue_number_of(issue_id)
    result["issue_number"] = num
    if not num:
        result.update(delivered=False, code=DELIVERY_CODE_NO_ISSUE_NUMBER,
                      reason="无关联需求编号，无法核实关联 PR")
        log.info(f"delivery verify: no issue number for skill={skill} issue_id={issue_id!r}")
        return result
    try:
        prs, err = find_delivery_prs(repo_key, num)
    except Exception as e:
        # fail-closed：核实链路自身异常同样按未交付处理，不静默放行
        result.update(delivered=False, code=DELIVERY_CODE_PR_QUERY_FAILED,
                      reason=f"交付核实异常：{str(e)[:200]}")
        log.warning(f"delivery verify: query error repo={repo_key} issue=#{num}: {e}")
        return result
    if err:
        if err.startswith(DELIVERY_QUERY_TIMEOUT_MARKER):
            # 超时 ≠ 无 PR（Issue #6813）：置 delivered=False + pending_recheck=True，
            # is_delivery_unverified 因 pending_recheck 返回 False，调用方据此不判失败；
            # next_step + pending_recheck_entry 让该中间态落库可检索、可复核。
            result.update(delivered=False, pending_recheck=True,
                          code=DELIVERY_CODE_PR_QUERY_PENDING,
                          next_step=PENDING_RECHECK_NEXT_STEP,
                          reason=f"{err}，已重试并转待复核（不计失败），请复核 Issue #{num} 关联 PR")
            log.error(f"delivery verify: query timeout repo={repo_key} issue=#{num} "
                      f"skill={skill} -> pending recheck: {err}")
            return result
        result.update(delivered=False, code=DELIVERY_CODE_PR_QUERY_FAILED, reason=err)
        log.error(f"delivery verify: query failed repo={repo_key} issue=#{num}: {err}")
        return result
    if not prs:
        if entered_via_a2a:
            # Issue #6390：A2A 进入的 coding 以产出 PR 为交付目标，无 PR 即零交付。
            result.update(delivered=False, code=DELIVERY_CODE_ZERO_DELIVERY,
                          reason=f"A2A 进入的 coding 任务在 Issue #{num} 无关联 PR（零交付）",
                          next_step=ZERO_DELIVERY_NEXT_STEP)
            log.warning(f"delivery verify: zero delivery (A2A) repo={repo_key} "
                        f"issue=#{num} skill={skill}")
            return result
        result.update(delivered=False, code=DELIVERY_CODE_NO_LINKED_PR,
                      reason=f"Issue #{num} 在托管平台无关联 PR")
        log.warning(f"delivery verify: no linked PR repo={repo_key} issue=#{num} skill={skill}")
        return result
    numbers = _pr_numbers(prs)
    result["prs"] = numbers
    log.info(f"delivery verify: delivered repo={repo_key} issue=#{num} "
             f"prs={numbers} skill={skill}")
    return result


def verify_coding_delivery_safe(repo_key: str, issue_id, agent_type: str, skill: str,
                                entered_via_a2a: bool = False) -> dict:
    """带异常兜底的统一核实入口（两条收尾路径统一调用，禁止各自 try/except）。

    关键约束：兜底只对**命中核实清单**（含 A2A 进入）的工作流按未交付处理；
    未命中清单且非 A2A 进入的 coding 工作流即便核实链路异常也必须
    ``applies=False, delivered=True``，不得因兜底误杀（#4440 复审 Standards 判断项）。
    """
    if not delivery_verify_applies(agent_type, skill, entered_via_a2a):
        return {"applies": False, "delivered": True, "code": "", "reason": "",
                "next_step": "", "prs": []}
    try:
        result = verify_coding_delivery(repo_key, issue_id, agent_type, skill,
                                        entered_via_a2a)
    except Exception as e:  # fail-closed：仅命中清单的工作流按未交付处理
        log.warning(f"delivery verify: crashed repo={repo_key} issue={issue_id!r} "
                    f"skill={skill} a2a={entered_via_a2a}: {e}")
        result = {"applies": True, "delivered": False,
                  "code": DELIVERY_CODE_PR_QUERY_FAILED,
                  "reason": f"交付核实异常：{str(e)[:200]}",
                  "next_step": "", "prs": []}
    _bump_delivery_verify_metric(result)
    return result


def verify_task_delivery(task_id) -> dict | None:
    """按 agent_tasks 行字段执行交付核实（供无 repo_key/skill 入参的收尾链路复用）。

    Returns:
        核实结果 dict；任务不存在 / 非 coding 时返回 ``None``（调用方按不适用处理）。
        读取失败同样返回 ``None``（不阻断既有收尾路径）；行内确认 coding 后走
        ``verify_coding_delivery_safe``，核实链路异常按 fail-closed 未交付处理。
    """
    if not task_id:
        return None
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT repo_key, issue_id, agent_type, skill, event_type "
                "FROM agent_tasks WHERE id=?",
                (task_id,)).fetchone()
        if not row:
            return None
        repo_key, issue_id, agent_type, skill, event_type = row
        if (agent_type or "").strip().lower() != "coding":
            return None
        return verify_coding_delivery_safe(
            repo_key or "", issue_id or "", agent_type, skill or "",
            is_a2a_entered(event_type))
    except Exception as e:
        log.warning(f"delivery verify: load task {task_id} failed: {e}")
        return None
