"""反馈状态口径（Issue #673 落地，与 #22 通知机制共用同一映射）。

统一 user_feedback.status 与 issue（issue_state 阶段 stage / task status）的映射：
- 反馈状态枚举：open / in_progress / resolved / closed（前后端共用，#673 / #22 一套口径）
- issue.stage（vod/issue/coding/qa/sre/done）→ 反馈状态推导
- 联动同步只升不降（open < in_progress < resolved < closed）：
  admin 手工标记的 resolved/closed 不被自动同步回退覆盖。
"""
import re

from src.kernel.config import log

# 反馈状态枚举（与 routes/feedback.py update_feedback_status 白名单一致）
FEEDBACK_STATUS_OPEN = "open"
FEEDBACK_STATUS_IN_PROGRESS = "in_progress"
FEEDBACK_STATUS_RESOLVED = "resolved"
FEEDBACK_STATUS_CLOSED = "closed"

# 状态推进序（只升不降判断依据；closed 为人工终态）
FEEDBACK_STATUS_ORDER = {
    FEEDBACK_STATUS_OPEN: 0,
    FEEDBACK_STATUS_IN_PROGRESS: 1,
    FEEDBACK_STATUS_RESOLVED: 2,
    FEEDBACK_STATUS_CLOSED: 3,
}

# issue.stage（vod/issue/coding/qa/sre/done）→ 反馈状态
ISSUE_STAGE_TO_FEEDBACK_STATUS = {
    "vod": FEEDBACK_STATUS_OPEN,
    "issue": FEEDBACK_STATUS_OPEN,
    "coding": FEEDBACK_STATUS_IN_PROGRESS,
    "qa": FEEDBACK_STATUS_IN_PROGRESS,
    "sre": FEEDBACK_STATUS_IN_PROGRESS,
    "done": FEEDBACK_STATUS_RESOLVED,
}

# issue.status（任务态）→ 反馈状态（覆盖 stage 推导）
_ISSUE_TASK_STATUS_TO_FEEDBACK_STATUS = {
    "completed": FEEDBACK_STATUS_RESOLVED,
    "closed": FEEDBACK_STATUS_CLOSED,
    "cancelled": FEEDBACK_STATUS_CLOSED,
}

# Issue #5216：关联 Issue「真实达成终态」判定（用于 resolved 校验与待验证标注）。
# 与 derive_feedback_status 的终态口径一致：completed/closed/cancelled 任务态或 done 阶段。
# failed / processing / 未调度（events=0）都不是终态 —— 反馈不得直接展示为「已解决」。
_ISSUE_TERMINAL_TASK_STATUSES = frozenset(
    ("completed", "closed", "cancelled"))
_ISSUE_TERMINAL_STAGES = frozenset(("done",))


def issue_is_terminal(stage: str, task_status: str = "") -> bool:
    """关联 Issue 是否已达成终态（completed/closed/cancelled 或 stage=done）。"""
    ts = (task_status or "").strip().lower()
    if ts in _ISSUE_TERMINAL_TASK_STATUSES:
        return True
    return (stage or "").strip().lower() in _ISSUE_TERMINAL_STAGES


def feedback_needs_verification(status: str, stage: str, task_status: str) -> bool:
    """反馈已置 resolved 但关联 Issue 尚未终态 → 需标注「待验证」。"""
    return ((status or "").strip().lower() == FEEDBACK_STATUS_RESOLVED
            and not issue_is_terminal(stage, task_status))


def _is_manual(handler_name: str) -> bool:
    """人工标记识别（admin PUT /feedback/{fid}/status 会写 handler_name）。"""
    return bool(str(handler_name or "").strip())


def _should_change_status(cur: str, target: str, handler_name: str) -> bool:
    """是否把当前反馈状态改为 target。

    - 人工 resolved/closed 为运营终态，不被自动对账覆盖（既不升也不降）；
    - 人工 open/in_progress 只允许自动升级（不自动回退运营处置）；
    - 自动推导状态允许升/降（非终态回退，Issue #5216），但已 closed 保持不动。
    """
    cur = (cur or "").strip().lower() or FEEDBACK_STATUS_OPEN
    target = (target or "").strip().lower()
    if target == cur:
        return False
    manual = _is_manual(handler_name)
    if manual:
        if cur in (FEEDBACK_STATUS_RESOLVED, FEEDBACK_STATUS_CLOSED):
            return False
        return (FEEDBACK_STATUS_ORDER.get(target, 0)
                > FEEDBACK_STATUS_ORDER.get(cur, 0))
    if cur == FEEDBACK_STATUS_CLOSED:
        return False
    return True


def internal_issue_state_by_number(repo_key: str, issue_number) -> tuple | None:
    """按 repo_key+issue_number 查内部 Issue 卡的 `(stage, status)`（Issue #5214）。

    user_feedback 关联列缺 issue_id 时（repo_key+issue_number 关联），内部卡状态
    权威；无内部卡返回 None（调用方回落外部 issue_url 拉取口径）。
    """
    rk = (repo_key or "").strip()
    if not rk or not issue_number:
        return None
    try:
        from src.domains.runtime import public as _runtime_public
        brief = _runtime_public.issue_brief(rk, issue_number)
    except Exception:
        log.exception(f"feedback issue state: internal by-number lookup failed "
                      f"({rk}#{issue_number})")
        return None
    if not brief:
        return None
    return (str(brief.get("stage") or ""), str(brief.get("status") or ""))


def load_issue_state(issue_id=None, repo_key: str = "", issue_number: str = "",
                     issue_url: str = "") -> tuple:
    """关联 Issue 实时状态 `(stage, status, known)`。

    内部 issue_id → runtime 域 issue 表取 (stage, status)；
    否则按外部 issue_url/issue_number 拉取 VCS state（open/closed，无 stage）；
    无法确定（无关联 / 拉取失败）返回 `("", "", False)`，调用方不得据此回退。
    """
    if issue_id:
        try:
            from src.domains.runtime import public as _runtime_public
            rows = _runtime_public.issue_stage_status_rows([issue_id])
        except Exception:
            log.exception(f"feedback issue state: internal lookup failed (issue_id={issue_id})")
            return ("", "", False)
        if not rows:
            return ("", "", False)
        return (rows[0][1] or "", rows[0][2] or "", True)
    rk = (repo_key or "").strip() or _repo_key_from_issue_url(issue_url)
    number = issue_number or _issue_number_from_issue_url(issue_url)
    if not rk or not number:
        return ("", "", False)
    state = _fetch_external_issue_state(rk, number, _repo_bot_token(rk))
    if not state:
        return ("", "", False)
    return ("", state, True)


def derive_feedback_status(stage: str, task_status: str = "") -> str:
    """由 issue 的 (stage, task_status) 推导反馈状态（#673/#22 共用口径）。

    task_status 优先（completed/closed/cancelled 为终态）；
    否则按 stage：分析阶段（vod/issue）=open，执行阶段（coding/qa/sre）=in_progress，
    done=resolved（失败完成的卡片不视为 resolved，由 stage 兜底为 open）。
    """
    ts = (task_status or "").strip().lower()
    if ts in _ISSUE_TASK_STATUS_TO_FEEDBACK_STATUS:
        return _ISSUE_TASK_STATUS_TO_FEEDBACK_STATUS[ts]
    return ISSUE_STAGE_TO_FEEDBACK_STATUS.get((stage or "").strip().lower(),
                                              FEEDBACK_STATUS_OPEN)


# 外部 Issue URL 解析（Issue #673 QA S4：repo_key 为空的历史行按 issue_url 兜底推导）
# 域名白名单与 host→provider 一律从平台卡派生：原实现写死 github/gitcode/gitlab 三家，
# gitee.com 的 issue 链接 regex 直接不匹配 → 历史行 repo_key 推导为空；即便匹配，
# 未知 host 也会默认落 gitcode（错误前缀）。2026-11-14 深度检查修复。
_EXTERNAL_ISSUE_URL_RE = re.compile(
    r"^https?://(?:www\.)?([a-z0-9.-]+\.[a-z]{2,})"
    r"/([^/\s]+)/([^/\s]+)/(?:-/)?issues/(\d+)/?$")


def _host_to_provider() -> "dict[str, str]":
    """平台卡 host → provider（卡不可用时回落内建三家，仍优于默认 gitcode）。"""
    out: dict[str, str] = {}
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card, list_vcs_platforms

        for _p in list_vcs_platforms():
            _card = get_platform_card(_p)
            if _card is not None and _card.host:
                out[str(_card.host).lower()] = _p
    except Exception as e:  # 平台卡读失败 → 回落 host 表（调用方要的是 host→provider 映射）
        log.debug(f"feedback_status: platform card host map failed: {e}")
    for _p, _h in (("gitcode", "gitcode.com"), ("github", "github.com"), ("gitlab", "gitlab.com")):
        out.setdefault(_h, _p)
    return out


def _repo_key_from_issue_url(issue_url: str) -> str:
    """issue_url → repo_key（"<provider>:<owner>/<repo>"）；无法解析返回 ''。"""
    m = _EXTERNAL_ISSUE_URL_RE.match((issue_url or "").strip())
    if not m:
        return ""
    host, owner, repo, _num = m.groups()
    provider = _host_to_provider().get(host.lower(), "")
    if not provider:
        return ""
    return f"{provider}:{owner}/{repo}"


def _issue_number_from_issue_url(issue_url: str) -> str:
    """issue_url → issue number 字符串；无法解析返回 ''。"""
    m = _EXTERNAL_ISSUE_URL_RE.match((issue_url or "").strip())
    return m.group(4) if m else ""


def _provider_module(provider: str):
    """provider 模块解析（与 feedback_issue_converter 同源取 src.domains.runtime.vcs.providers，
    但不反向 import converter 私有实现，避免双向耦合，Issue #673 QA 判断项）。"""
    from src.domains.runtime.vcs.providers import _MODULES
    mod = _MODULES.get(provider)
    if mod is None:
        raise ValueError(f"Git provider 未支持: {provider}")
    return mod


def _repo_target(repo_key: str):
    """repo_key → (provider, owner, repo)。"""
    from src.kernel.repo_key import parse_repo_key
    provider, owner, repo = parse_repo_key(repo_key)
    return (provider or "gitcode", owner or "", repo or "")


def _repo_bot_token(repo_key: str):
    """repo_key → 仓库 bot token（provider 模块解析）。"""
    provider, _, _ = _repo_target(repo_key)
    try:
        return _provider_module(provider).bot_token(repo_key) or ""
    except Exception:
        return ""


def _fetch_external_issue_state(repo_key: str, issue_number, token: str) -> str:
    """拉取外部 VCS Issue 的 state（open/closed）；失败/不支持返回 ''（调用方跳过）。"""
    if not repo_key or not issue_number or not token:
        return ""
    import urllib.parse
    provider, owner, repo = _repo_target(repo_key)
    if not owner or not repo:
        return ""
    try:
        mod = _provider_module(provider)
        url = (f"{mod.API_BASE}/repos/{urllib.parse.quote(owner, safe='')}/"
               f"{urllib.parse.quote(repo, safe='')}/issues/{issue_number}")
        resp = mod.request("GET", url, token, None) or {}
        return (resp.get("state") or "").strip().lower()
    except Exception:
        log.exception(f"feedback status sync: fetch external issue failed "
                      f"({repo_key}#{issue_number})")
        return ""


# 外部同步游标（进程内轮转，Issue #673 QA S3：避免固定窗口下先到的外部 open 行
# 永久占位、后续反馈永不轮询）。取满一页则推进到本页最大 id，不足一页回绕到 0。
_external_sync_cursor = 0


def sync_external_feedback_statuses(limit: int = 200) -> int:
    """user 反馈状态联动（Issue #673 QA S1 修复）。

    user 反馈转换后指向外部 GitCode Issue，内部 issue 表无映射（issue_id 为空），
    `sync_feedback_statuses` 的内部 JOIN 无法覆盖 → 这里按 issue_url/issue_number
    拉取外部 Issue 状态联动（Issue #5216）：
    - closed → closed（升级，人工终态不覆盖）；
    - open → 非终态，自动 resolved 行回退为 open（人工 resolved/closed 保持不动）；
    - 拉取失败（state=''）→ 保留原状态，绝不默认已解决。
    limit 与 `sync_feedback_statuses` 对齐（默认 200）；按 id 游标轮转取窗，
    每轮覆盖全部待同步行的不同分段，避免外部 open 行永久占窗饿死新反馈。
    repo_key 为空的历史行按 issue_url 兜底推导（S4）。
    由 feedback reconcile 周期与内部同步一起调用。
    """
    global _external_sync_cursor
    updated = 0
    try:
        # user_feedback 归 mgmt：读页/回写都走 owner 域原语（任意拓扑，SQL 只留一份）
        from src.domains.mgmt import public as _mgmt_public

        rows = _mgmt_public.feedback_external_sync_page(_external_sync_cursor, limit)
        if not rows:
            _external_sync_cursor = 0
            return 0
        tokens = {}
        for fid, cur, repo_key, number, issue_url, handler_name in rows:
            repo_key = (repo_key or "").strip() or _repo_key_from_issue_url(issue_url)
            number = number or _issue_number_from_issue_url(issue_url)
            if not repo_key or not number:
                continue
            if repo_key not in tokens:
                tokens[repo_key] = _repo_bot_token(repo_key)
            state = _fetch_external_issue_state(repo_key, number, tokens[repo_key])
            if state == "closed":
                target = FEEDBACK_STATUS_CLOSED
            elif state == "open":
                target = FEEDBACK_STATUS_OPEN
            else:
                continue
            if not _should_change_status(cur, target, handler_name):
                continue
            # 原口径：逐行独立提交（不看 owner 是谁，只看 is_deleted=0 守卫）
            _mgmt_public.feedback_mark_status_if_live(fid, target)
            updated += 1
        if len(rows) < limit:
            _external_sync_cursor = 0
        else:
            _external_sync_cursor = rows[-1][0]
        if updated:
            log.info(f"feedback status sync (external): {updated} rows updated")
    except Exception:
        log.exception("feedback status sync (external) failed")
    return updated


def sync_feedback_statuses(limit: int = 200) -> int:
    """联动同步：user_feedback.status ← 关联 issue 的 (stage, status)。

    范围：带内部 issue_id 的反馈（`issue_url` 只用于外部支路，内部联动不需要）；
    规则（Issue #5216）：自动推导状态可升可降 —— 关联 Issue 回到非终态时把自动
    resolved/in_progress 回退；admin 手工 resolved/closed 不被覆盖（handler_name 非空）。
    返回更新条数。由 feedback reconcile 周期调用（#673），#22 通知机制复用本函数同一口径。

    边界：source='user' 反馈转换生成的是外部 GitCode Issue（无内部 issue 行），
    由 `sync_external_feedback_statuses` 拉取外部状态联动，不在本 JOIN 范围内。

    取数：原语句是 `user_feedback ⋈ issue` 跨域 JOIN（两表分属 mgmt / runtime），
    三库拓扑下必 1146。现拆成「mgmt 取左表页 + runtime 按 id 取右表列 + Python
    内连接」三段，均为 owner 域 public 原语；LIMIT 仍按**内连接后的行数**计
    （右表无行不计入窗口），只升不降与游标外的行集合口径不变。
    """
    updated = 0
    try:
        from src.domains.mgmt import public as _mgmt_public
        from src.domains.runtime import public as _runtime_public

        pairs: list[tuple] = []
        after_id = 0
        joined = 0
        while limit and joined < limit:
            rows = _mgmt_public.feedback_internal_sync_page(after_id, limit - joined)
            if not rows:
                break
            after_id = rows[-1][0]
            issue_map = {str(r[0]): (r[1], r[2]) for r in
                         _runtime_public.issue_stage_status_rows([r[2] for r in rows])}
            for fid, cur, issue_id, handler_name in rows:
                issue = issue_map.get(str(issue_id))
                if issue is None:
                    continue            # INNER JOIN：右表无行 → 该反馈不进结果集
                joined += 1
                derived = derive_feedback_status(issue[0] or "", issue[1] or "")
                if _should_change_status(cur, derived, handler_name):
                    pairs.append((derived, fid))
                if joined >= limit:
                    break
        if pairs:
            # 原实现逐行 UPDATE、末尾统一 commit：保持单事务原子回写
            updated = _mgmt_public.feedback_apply_statuses(pairs)
        if updated:
            log.info(f"feedback status sync: {updated} rows updated")
    except Exception:
        log.exception("feedback status sync failed")
    return updated
