"""Issue #2225：发布前 Issue/PR 号一致性断言。

背景：共享 worker 上并发会话的固定名暂存文件互相覆写，存在「把其他 Issue 的正文
写进线上 Issue/PR」的真实路径。本模块在写操作落上游前做一次一致性校验：

- 仅对 `tk_` 会话 token（agent 会话）生效；用户 JWT / `grape_` API Key 放行。
- 只锚定正文的「主语」Issue 号：Issue #4335 将主语位置收窄为「开头行（首个非空、
  非引用行）」与「markdown 标题行」，正文段落内出现的 `Issue #N` 样例引用一律视为
  样例引用（白名单），不计入主语判定——用户反馈类正文合法引用其他 Issue 编号不再被
  409 误伤；真实主语不一致（开头行/标题行指向其他 Issue）仍拦截，409 保留不降级。
- update 侧（issues create/update）与评论侧（comments create/update）共用
  `first_issue_anchor` 同一「主语提取器 + 样例白名单」实现，不复制两份逻辑。
- 校验不一致时由调用方抛 409（CLI 非零退出），不产生任何线上写入。
- `allow_cross_issue=True` 为显式覆盖语义（Issue #4446 起真正可达）：请求体字段透传，
  跨单写入时收敛为「本仓会话 scope + 目标 Issue 在本仓存在，探测失败即 fail-closed」，
  放行落审计表 `grape_t_release_guard_cross_issue_audit` + INFO 日志。
- 跨仓写入（Issue #4844）：`allow_cross_issue` 只覆盖「同仓不同单」。源仓会话写目标仓
  Issue 属**跨仓**，必须走受控入口（`cross_link` / `source_repo`+`source_issue`），由服务端
  以会话 token 的 repo_key 作来源仓身份判定（不接受客户端自称别的仓），目标仓 Issue
  存在性在**目标仓**探测；未授权跨仓返回独立因由 `cross_repo`（HTTP 403
  `CROSS_REPO_DENIED`），与跨单一致性冲突的 409 `ISSUE_ASSERT_MISMATCH` 区分开。
  审计行同时记 `source_repo_key` / `target_repo_key`。
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

from src.kernel.config import log

# 显式主语锚点：Issue #N / Issue N / Spec: Issue #N（大小写不敏感，允许复数 issues）。
# 不用 \b：中文紧邻（如「实现Issue #2225」）时中文字符也属 \w，边界不成立会漏判。
# Issue #4257：`Issue` 与编号之间必须至少有一个空白——`issue#25107` 这类紧邻形态
# 是 A2A 链路顺序的「段名#序号」引用（如 `vod#25105 → issue#25107 → coding#25108`），
# 不是正文主语；此前 `\s*#?` 允许零空白，把它当主语而误判为其它 Issue 并 409。
# Issue #4329（对齐在途 PR #2150，两侧共用同一正则，不复制两份边界逻辑）：
# 主语锚点加「词元/路径边界」双重约束，样例标识符与测试文件名不再误判：
# - 前置断言用显式 ASCII 字符集 `(?<![A-Za-z0-9_/.])`（不用 `\w`，`\w` 含中文会漏判
#   「实现Issue #2225」类中文紧邻合法主语），排除 `test_issue456`、`x/issue456` 等
#   标识符/路径前缀形态；
# - 编号后负向前瞻 `(?![A-Za-z0-9_])` 排除续写——`Issue 456_*`、`Issue 456abc`
#   是样例前缀/文件名片段，不是完整词元，不作主语。
# 裸 `#N`（如 `PR #83`、`commit #123`）不命中本锚点，不提升为正文主语。
_ANCHOR_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_/.])issues?\s+(?:#\s*)?(\d+)(?![A-Za-z0-9_])"
)
# 「段名#序号」链路引用（vod#25105 / issue#25107 / coding#25108 等）：搜索主语锚点前
# 先剔除，避免链路里的编号被当成正文主语（Issue #4257）。
_CHAIN_REF_RE = re.compile(r"\w+#\d+")
# markdown 标题行（`#` 开头）：Issue #4335 主语位置之一（「引用作为标题行主要陈述对象」）。
_HEADING_RE = re.compile(r"^\s*#+(?:\s|$)")
# 标题/正文通用引用：#N
_REF_RE = re.compile(r"#(\d+)")

# fail-open 计数：守卫因查询失败而静默放行时累加，便于从业务侧/日志观测失效。
# 写路径运行在多线程（请求工作线程）下，`+=` 非原子，必须加锁避免并发少记。
_FAIL_OPEN_STATS = {"count": 0}
_FAIL_OPEN_LOCK = threading.Lock()


def _record_fail_open(session_key: str, exc: Exception, mysql_backend: bool) -> None:
    """记录一次 fail-open（守卫未生效），保留 fail-open 语义不阻断写操作。"""
    with _FAIL_OPEN_LOCK:
        _FAIL_OPEN_STATS["count"] += 1
        count = _FAIL_OPEN_STATS["count"]
    backend = "mysql" if mysql_backend else "sqlite"
    log.warning(
        f"release guard: task issue lookup fail-open (guard disabled) "
        f"count={count} backend={backend} "
        f"session_key={session_key}: {exc}"
    )


# 校验因由（Issue #4446）：与 `src/kernel/release_guard_metrics.py` 的 branch 标签一一对应，
# 409 detail 里回给调用方，agent 据此自行决定是否显式放行。
REASON_TARGET = "target"
REASON_ANCHOR = "anchor"
REASON_TITLE = "title"
REASON_RELATED = "related"
# Issue #4844：跨仓写入未获授权（会话 token 的仓库作用域与目标仓不一致，且未走受控入口）。
# 与上面四种「跨单一致性冲突」不同——它是授权拒绝，HTTP 层映射为 403 CROSS_REPO_DENIED。
REASON_CROSS_REPO = "cross_repo"

# 409/403 detail 的 hint：按因由给出「下一步怎么做」，避免 agent 把正常跨单协同当成并发串稿。
REASON_HINTS = {
    REASON_TARGET: "目标 Issue 与当前任务不一致。如确需给父子/姊妹/关联单做协同写入，"
                   "请在同一请求体显式传 allow_cross_issue=true（要求目标单在本仓存在，"
                   "且 token 属本仓会话）；不改用开关时请只写当前任务的单。",
    REASON_ANCHOR: "正文首个锚点 Issue 与当前任务不一致。如为引用他单原文/回填元数据，"
                   "请改写正文主语或在确认内容归属后显式传 allow_cross_issue=true。",
    REASON_TITLE: "标题首个 #N 与当前任务不一致。请核对标题归属后重发，"
                  "或在确认后显式传 allow_cross_issue=true。",
    REASON_RELATED: "关联 Issue 列表未包含当前任务。请核对关联口径，"
                    "或在确认后显式传 allow_cross_issue=true。",
    REASON_CROSS_REPO: "目标 Issue 属于另一个仓库，allow_cross_issue 只对本仓会话生效。"
                       "跨仓归并/转交留痕请走受控入口：同一请求体传 cross_link=true"
                       "（服务端按会话 token 的仓库作用域派生来源仓与本任务 Issue 号），"
                       "或传 source_repo=本任务仓 owner/repo 与 source_issue=本任务 Issue 号；"
                       "服务端核验来源身份并在目标仓探测 Issue 存在性后才放行，"
                       "放行记 grape_t_release_guard_cross_issue_audit。",
}


def reason_hint(reason: str) -> str:
    """409 detail 用 hint（未知因由返回空串，不编造指引）。"""
    return REASON_HINTS.get(str(reason or "").strip().lower(), "")


def _as_int(value):
    try:
        return int(str(value).strip().lstrip("#"))
    except (TypeError, ValueError):
        return None


def _strip_chain_refs(text: str) -> str:
    """剔除 `段名#序号` 链路引用，仅保留真正的主语候选（Issue #4257）。"""
    return _CHAIN_REF_RE.sub(" ", text)


def first_issue_anchor(text: str) -> int | None:
    """正文主语锚点（Issue #4335 收窄）：仅「开头行 / markdown 标题行」内的 Issue 引用。

    主语位置规则（收窄后）：
    - 开头行：首个非空、非引用行（正文的主题句/标题）——行内首个锚点即主语；
    - 标题行：markdown 标题行（`#` 开头，含后文各节标题）——「引用作为标题行主要
      陈述对象」。
    正文段落内出现的 `Issue #N` 引用一律视为**样例引用**（白名单，不计入主语判定）
    ——用户反馈类正文合法引用其他 Issue 编号（含「」内错误消息引用）不再被 409 误伤。
    残余风险（Spec 已按 Med 接受）：真实他号正文仅当主语落在开头行/标题行才被拦截，
    409 拦截能力保留、不降级放行。

    既有防线保留：
    - 引用行（`>` / `>>` 开头的行，含嵌套）是他号正文的原文摘录，不是本正文的
      主语——QA 报告等以 `> Issue #N` 引用开头是合法形态（F4）。
    - 链路顺序引用（`vod#25105 → issue#25107 → coding#25108`）是 A2A 事件序号，
      先剔除再找锚点（Issue #4257）。
    - 锚点正则带词元/路径边界（Issue #4329，与评论侧 PR #2150 共用），样例前缀
      `issueNNN_*`、测试文件名 `test_issueN_*.py` 不作主语。
    """
    body = text or ""
    opening_seen = False
    for line in body.splitlines():
        if line.lstrip().startswith(">"):
            continue
        if not line.strip():
            continue
        is_opening = not opening_seen
        opening_seen = True
        if not (is_opening or _HEADING_RE.match(line)):
            # 正文段落行：样例引用白名单，不参与主语判定（Issue #4335）。
            continue
        m = _ANCHOR_RE.search(_strip_chain_refs(line))
        if m:
            return int(m.group(1))
    return None


def first_issue_ref(text: str) -> int | None:
    """首个 Issue 引用：优先显式 `Issue #N`，否则首个 `#N`。"""
    m = _ANCHOR_RE.search(text or "")
    if m:
        return int(m.group(1))
    m = _REF_RE.search(text or "")
    return int(m.group(1)) if m else None


def _read_task_issue_id(session_key: str) -> str | None:
    """读取 `agent_tasks.issue_id` 原始值（查不到返回 None）。

    QA 复审 Nice-to-have：原实现每个写请求都在全局 `db_lock` 内 SELECT，写路径互相
    排队。改用只读连接（`mode=ro`）查询，不参与写锁；只读连接不可用时才退回共享
    连接 + `db_lock` 兜底。
    QA round-2 F5：只读快路径仅限 SQLite 后端——MySQL 后端下真实数据在 MySQL，
    `_db_path` 仍会拼出 sqlite 文件路径，若机器上残留旧 sessions.db 会读到陈旧库
    （误拦或守卫形同虚设）。
    Issue #3811：`agent_tasks` 属 runtime 域表，三库拓扑下进程主库是 mgmt，裸 SQL 恒
    1146。MySQL 分支改为按域路由（`domain_db/domain_lock/t_runtime`），无自有 DSN 回落
    进程库时告警；查询失败记录 fail-open 计数/告警，仍放行不阻断。
    """
    try:
        from src.kernel import session_manager as sm
    except Exception as e:
        log.warning(f"release guard: session_manager unavailable: {e}")
        return None
    mysql_backend = False
    try:
        mysql_backend = bool(sm._is_mysql_backend())
    except Exception as e:
        log.warning(f"release guard: db backend probe failed, assume sqlite: {e}")
    db_path = "" if mysql_backend else str(getattr(sm, "_db_path", "") or "")
    if db_path and os.path.exists(db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
            try:
                row = conn.execute(
                    "SELECT issue_id FROM agent_tasks WHERE id=?", (session_key,)
                ).fetchone()
            finally:
                conn.close()
            return None if not row else str(row[0] or "")
        except Exception as e:
            log.warning(f"release guard: read-only issue lookup failed ({session_key}): {e}")
    try:
        from src.kernel import db_registry
        from src.kernel.db import t_runtime

        own_dsn = db_registry.uses_own_dsn("runtime")
        # 二次探测与 own 联合判定：`uses_own_dsn()` 内部已探过一次 `domain_db()`，
        # 此处再取连接可能命中瞬时不可用窗口（探活失败/退避重试）返回 None。
        # 若此时仍按 own=True 走裸表名，会拿进程库 `sm.db` 读 runtime 表（1146），
        # 且回落告警与跨域告警都不触发。二次探测失败即视为回落，显式告警并改用
        # 进程库限定表名。
        domain_conn = db_registry.domain_db("runtime")
        own = own_dsn and domain_conn is not None
        if own:
            db = domain_conn
            lock = db_registry.domain_lock("runtime")
            table = "agent_tasks"
        else:
            if own_dsn:
                log.warning(
                    f"release guard: runtime domain dsn configured but "
                    f"domain_db() unavailable, fall back to process db "
                    f"(session_key={session_key})"
                )
            db = domain_conn or sm.db
            db_registry.warn_if_cross_domain_fallback("runtime")
            lock = sm.db_lock
            table = t_runtime("agent_tasks")
        with lock:
            row = db.cursor().execute(
                f"SELECT issue_id FROM {table} WHERE id=?", (session_key,)
            ).fetchone()
    except Exception as e:
        _record_fail_open(session_key, e, mysql_backend)
        return None
    return None if not row else str(row[0] or "")


def resolve_session_task_issue(user: dict) -> int | None:
    """从会话 token 解析当前任务 Issue 号（session_key = agent_tasks.id）。

    非会话 token / chat 会话 / 伪 Issue id / 缺省占位 `#0`·`0` / 查不到任务
    → None（fail-open，不阻断）。
    """
    if not user or user.get("auth_type") != "session_token":
        return None
    if (user.get("agent_type") or "") == "chat":
        return None
    session_key = str(user.get("session_key") or "").strip()
    if not session_key:
        return None
    raw = str(_read_task_issue_id(session_key) or "").strip()
    if not raw or raw.startswith("#pr_") or raw.startswith("autopilot-") or "pr_" in raw:
        return None
    m = re.search(r"(\d+)", raw)
    if not m:
        return None
    issue_id = int(m.group(1))
    # QA 复审 R2：`#0`/`0` 是「无 Issue 上下文」的缺省占位，必须按 None（不校验）处理；
    # 若当作 0 参与断言，该会话所有正文写入/PR 标题引用都会被 409 拦死。
    return issue_id if issue_id > 0 else None


_AUDIT_TABLE = "grape_t_release_guard_cross_issue_audit"


def _audit_db_target():
    """跨单放行审计的写入目标：(db, lock, table)。

    Issue #3811 口径：审计表属 runtime 域表，三库拓扑下进程主库是 mgmt，裸表名恒
    1146。有自有 runtime DSN 时按域路由，否则退回进程库并限定表名（t_runtime）。
    """
    from src.kernel import db_registry
    from src.kernel import session_manager as sm
    from src.kernel.db import t_runtime

    domain_conn = None
    own_dsn = False
    try:
        domain_conn = db_registry.domain_db("runtime")
        own_dsn = db_registry.uses_own_dsn("runtime")
    except Exception as e:  # noqa: BLE001 - 路由不可用即回落进程库
        log.warning(f"release guard audit: runtime domain route probe failed: {e}")
    if own_dsn and domain_conn is not None:
        return domain_conn, db_registry.domain_lock("runtime"), _AUDIT_TABLE
    if own_dsn:
        log.warning("release guard audit: runtime domain dsn configured but "
                    "domain_db() unavailable, fall back to process db")
    return sm.db, sm.db_lock, t_runtime(_AUDIT_TABLE)


def _audit_cross_issue(*, session_key: str, task_issue: int, target_issue: int,
                       operation: str, repo_key: str,
                       source_repo_key: str = "", target_repo_key: str = "") -> bool:
    """跨单/跨仓放行审计：一行 DB 行 + 一条 INFO 日志双写。

    审计是「谁在何时跨单写入」的追溯依据，但它不是写入的前置条件——落库失败只降级
    为 WARNING（INFO 允许行已先行打出），绝不因审计表不可用而阻断已获准的写入。

    Issue #4844：追加 `source_repo_key` / `target_repo_key` 两列（迁移 202611260012）。
    存量库尚未迁移时整行插入会因缺列失败——此处退回旧列插入并按 WARNING 留痕，
    跨单放行语义不因审计表形态变化而中断。
    """
    log.info(
        f"release guard cross-issue allow session_key={session_key or '-'} "
        f"task=#{task_issue} target=#{target_issue} "
        f"operation={operation} repo_key={repo_key or '-'} "
        f"source_repo_key={source_repo_key or '-'} target_repo_key={target_repo_key or '-'}")
    try:
        db, lock, table = _audit_db_target()
        _created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _row = (uuid.uuid4().hex, str(session_key or ""), str(task_issue),
                str(target_issue), str(operation or ""), str(repo_key or ""),
                str(source_repo_key or ""), str(target_repo_key or ""), _created)
        with lock:
            try:
                db.cursor().execute(
                    f"INSERT INTO {table} (id, session_key, task_issue, target_issue, "
                    f"operation, repo_key, source_repo_key, target_repo_key, created_at) "
                    f"VALUES (?,?,?,?,?,?,?,?,?)", _row)
            except Exception as _ce:  # noqa: BLE001 - 缺列（未迁移库）退回旧列插入
                log.warning(
                    f"release guard cross-issue audit: new columns unavailable "
                    f"({_ce}); falling back to legacy columns")
                db.cursor().execute(
                    f"INSERT INTO {table} (id, session_key, task_issue, target_issue, "
                    f"operation, repo_key, created_at) VALUES (?,?,?,?,?,?,?)",
                    _row[:6] + (_created,))
            db.commit()
        return True
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断写入
        log.warning(
            f"release guard cross-issue audit write failed "
            f"(task=#{task_issue} target=#{target_issue} operation={operation}): {e}")
        return False


def authorize_cross_issue(*, task_issue, target_issue, scope_ok=None, issue_exists=None,
                          session_key: str = "", repo_key: str = "",
                          operation: str = "write", cross_repo: dict | None = None,
                          source_repo_key: str = "", target_repo_key: str = "") -> tuple[bool, str, str]:
    """跨 Issue / 跨仓显式放行的授权闸（Issue #4446 / #4844）：返回 (allow, message, reason)。

    `check_issue_consistency(allow_cross_issue=True)` 是库级「显式覆盖」原语，只要调用方
    声明就放行；本闸是它上面的一层——HTTP 写路径（`_release_guard_reject`）先过这里，
    才允许把开关交给断言。**同仓跨单**只有三条同时成立才放行：

    1. token 属本仓会话（`scope_ok=True`）——「同仓」的判据是会话 token 的 repo_key，
       不是请求里的 owner/repo 字面量；
    2. 目标 Issue 在本仓存在（`issue_exists(target)` 为真）；
    3. 上述探测本身成功——探测抛异常一律 fail-closed（无法核验就不放行）。

    **跨仓**（Issue #4844）走 `cross_repo` 受控入口：`cross_repo` 是服务端判定的授权结论
    （`{"granted": bool, "source_repo_key": ..., "target_repo_key": ...}`，由调用方按
    会话 token 的仓库作用域核验请求声明的来源仓后给出，客户端不能自称别的仓）。
    跨仓放行同样要求目标仓 Issue 存在性与探测成功，且目标号与任务号相等也**不算**同单
    （不同仓库的同号 Issue 是两张单）；未授权跨仓返回 `reason=cross_repo`（HTTP 层
    403 `CROSS_REPO_DENIED`），与跨单一致性冲突的 `reason=target`（409）区分开。

    目标即当前任务（`target == task_issue` 且同仓）时不是跨单写入，直接放行（如「回填本单
    正文，正文里引用了别的单」）；任务 Issue 不可确定（None/0）时维持 #2225 的 fail-open。
    放行后落审计（DB 行 + INFO 日志，含来源仓/目标仓），审计写失败只降级 WARNING，
    不阻断写入。
    """
    expected = _as_int(task_issue)
    if expected is None or expected <= 0:
        return True, "", ""
    target = _as_int(target_issue)
    _cross = bool(cross_repo and cross_repo.get("granted"))
    if not _cross and (target is None or target == expected):
        return True, "", ""

    if scope_ok is False and not _cross:
        return False, (
            f"发布前一致性断言失败：{operation} 目标 Issue #{target} 与当前任务 "
            f"Issue #{expected} 不一致，且当前 token 的会话作用域不属于本仓库，"
            f"已拒绝跨单写入（allow_cross_issue 只对本仓会话生效；跨仓归并/转交请走"
            f"受控入口 cross_link=true 或 source_repo+source_issue）"), REASON_CROSS_REPO
    if _cross and not (source_repo_key or (cross_repo or {}).get("source_repo_key")):
        # 服务端没能拿到来源仓身份（会话 token 的 repo_key 缺失）：无法核验即不放行。
        return False, (
            f"发布前一致性断言失败：{operation} 跨仓写入目标 Issue #{target} 缺少可核验的"
            f"来源仓身份（会话 token 的仓库作用域不可用），已按 fail-closed 中止"
            f"（未写入线上）"), REASON_CROSS_REPO
    if target is None:
        return False, (
            f"发布前一致性断言失败：{operation} 跨仓写入缺少目标 Issue 号，"
            f"已中止（未写入线上）"), REASON_CROSS_REPO
    if issue_exists is None:
        return False, (
            f"发布前一致性断言失败：{operation} 目标 Issue #{target} 与当前任务 "
            f"Issue #{expected} 不一致；跨单放行需要核验目标 Issue 存在性，"
            f"但当前请求未提供探测通道，已按 fail-closed 中止（未写入线上）"), REASON_TARGET
    try:
        exists = bool(issue_exists(target))
    except Exception as e:  # noqa: BLE001 - 探测异常即 fail-closed（不放行）
        log.warning(f"release guard cross-issue probe failed "
                    f"(operation={operation} target=#{target} task=#{expected}): {e}")
        return False, (
            f"发布前一致性断言失败：{operation} 目标 Issue #{target} 与当前任务 "
            f"Issue #{expected} 不一致，且探测目标 Issue 是否存在时失败"
            f"（{str(e)[:120]}），已按 fail-closed 中止（未写入线上）"), REASON_TARGET
    if not exists:
        _where = "目标仓" if _cross else "本仓"
        return False, (
            f"发布前一致性断言失败：{operation} 目标 Issue #{target} 在{_where}不存在，"
            f"跨单放行被拒绝（allow_cross_issue 只允许写入已存在的 Issue）"), REASON_TARGET

    _audit_cross_issue(session_key=session_key, task_issue=expected, target_issue=target,
                       operation=operation, repo_key=repo_key,
                       source_repo_key=source_repo_key or (cross_repo or {}).get("source_repo_key", ""),
                       target_repo_key=target_repo_key or (cross_repo or {}).get("target_repo_key", ""))
    return True, "", ""


def check_issue_consistency(*, task_issue, target_issue=None, title: str = "", body: str = "",
                            related_issue_nums=None, allow_cross_issue: bool = False,
                            operation: str = "write", with_reason: bool = False) -> tuple:
    """发布前一致性断言：返回 (ok, message) 或 (ok, message, reason)。

    - `with_reason=False`（缺省）保持 #2225 的两元组返回，既有调用方零改动；
      传 True 时第三元给出因由（target/anchor/title/related），供 409 detail 与
      指标 `grape_release_guard_blocked_total{branch}` 共用。
    - `allow_cross_issue=True` 是「本请求不校验」的显式覆盖（#2225 原语语义）。跨单写入的
      授权（本仓 scope + 目标单存在 + 审计）由 `authorize_cross_issue` 把关，
      HTTP 写路径必须先过闸再把开关传进来。
    - 仅在任务 Issue 可确定（正整数）时校验；非会话 token / `#0` 占位一律 fail-open。
    """
    def _out(ok: bool, message: str = "", reason: str = ""):
        return (ok, message, reason) if with_reason else (ok, message)

    expected = _as_int(task_issue)
    # QA 复审 R2：缺省占位 0（`#0`/`0`）与无法解析同义——无 Issue 上下文，直接放行。
    if expected is None or expected <= 0:
        return _out(True)
    if allow_cross_issue:
        # 显式覆盖：放行（跨界授权由 authorize_cross_issue 负责，见 docstring）。
        return _out(True)

    target = _as_int(target_issue)

    # 写正文到其他 Issue（元数据类更新不拦截，正文写入才拦截）
    if target is not None and (body or "").strip() and target != expected:
        return _out(False, (
            f"发布前一致性断言失败：{operation} 目标 Issue #{target} 与当前任务 "
            f"Issue #{expected} 不一致，已中止且未写入线上（目标 Issue 与当前任务不是同一个；"
            f"如为跨单协同请显式传 allow_cross_issue=true）"), REASON_TARGET)

    if (title or "").strip():
        ref = first_issue_ref(title)
        if ref is not None and ref != expected:
            return _out(False, (
                f"发布前一致性断言失败：{operation} 标题引用 #{ref} 与当前任务 "
                f"Issue #{expected} 不一致，已中止且未写入线上（疑似暂存内容来自其他会话，"
                f"请核对当前任务的暂存标题后再发布）"), REASON_TITLE)

    if (body or "").strip():
        anchor = first_issue_anchor(body)
        if anchor is not None and anchor != expected:
            return _out(False, (
                f"发布前一致性断言失败：{operation} 正文主语为 Issue #{anchor}，与当前任务 "
                f"Issue #{expected} 不一致（疑似暂存文件被其他会话覆写），已中止且未写入线上"),
                REASON_ANCHOR)

    if related_issue_nums:
        nums = [n for n in (_as_int(x) for x in related_issue_nums) if n is not None]
        if nums and expected not in nums:
            return _out(False, (
                f"发布前一致性断言失败：{operation} 关联 Issue {nums} 未包含当前任务 "
                f"Issue #{expected}，已中止且未写入线上（疑似关联列表来自其他会话，"
                f"如为跨单协同请显式传 allow_cross_issue=true）"), REASON_RELATED)

    return _out(True)
