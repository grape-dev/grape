"""Dashboard 路由：仓库概览、指标、Agent 状态、运维可观察性"""

import os

from fastapi import APIRouter, Depends

from src.kernel.host_identity import engine_host  # Issue #2094: 引擎/设备身份（GRAPE_HOSTNAME 可覆盖）
# 托管仓库列表走 owner 域 public（原 import mgmt.user.db 内部函数）

from src.api.deps import require_no_session_token, require_org_member

from src.api.time_utils import normalize_event_time
from src.domains.insight.observability.engine_probe import get_probe_results
from src.kernel.config import log
from src.domains.runtime.agents.failure_info import parse_failure_info

# 看板是跨域只读聚合：SQL 在 runtime / mgmt 的 public，本模块不再持有其他域表名
from src.domains.runtime import public as _rt_dash
from src.domains.mgmt import public as _mgmt_dash

_LOCAL_HOSTNAME_CACHE = {"v": None}


def _parse_role_tags(raw: str) -> list:
    """把 agent_runtimes.role_tags（JSON 数组字符串）解析成 list。

    #1208 前端角色分层/建议值消费；历史脏值（非 JSON）回退逗号分隔。
    """
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        import json as _json
        v = _json.loads(raw)
        if isinstance(v, list):
            return [str(t).strip() for t in v if str(t).strip()]
        if isinstance(v, str):
            raw = v
    except Exception:
        pass
    return [t.strip() for t in raw.split(",") if t.strip()]


def _local_hostname() -> str:
    """本机 hostname（进程内缓存）。

    用途：本机直连引擎（credential_id=0）无凭据 device_name，展示名用 host_name 兜底；
    host_name 为空的历史行回落本机 hostname——与 settings 引擎列表（_hn = host_name or
    本机hostname）同口径，保证 dashboard 引擎选择弹窗与引擎页面展示名逐字对齐。
    """
    if _LOCAL_HOSTNAME_CACHE["v"] is None:
        try:
            import socket as _socket
            _LOCAL_HOSTNAME_CACHE["v"] = _socket.gethostname() or ""
        except Exception:
            _LOCAL_HOSTNAME_CACHE["v"] = ""
    return _LOCAL_HOSTNAME_CACHE["v"]


router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


def _ops_mock_enabled() -> bool:
    """临时演示 mock：GRAPE_MOCK=1 时返回模拟数据，供前端展示回归，不落库。"""
    return os.environ.get("GRAPE_MOCK") == "1"


def _mock_ops_overview(repo: str = "") -> dict:
    """临时演示 mock：任务/worker/引擎模拟数据（GRAPE_MOCK=1）。"""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    def _iso(min_ago=0):
        return (now - timedelta(minutes=min_ago)).isoformat()
    issue_stats = {"total": 12, "completed": 7, "in_progress": 3, "failed": 2, "blocked": 0}
    status_counts = {"queued": 1, "dispatched": 2, "running": 3, "completed": 7,
                     "failed": 2, "blocked": 0, "cancelled": 0}
    workers = [
        {"id": 1, "name": "worker-mac-01", "device_name": "mac-01", "status": "online",
         "health": "online", "metrics_age_seconds": 3, "metrics_stale": False,
         "last_seen_at": _iso(0), "last_ip": "10.0.0.11", "cpu_percent": 38.5,
         "memory_percent": 61.2, "disk_percent": 44.0, "tmp_percent": 12.0,
         "bandwidth_percent": 22.0, "bandwidth_mbps": 96.0, "cpu_cores": 8,
         "memory_total_mb": 32768, "memory_used_mb": 20055, "spec": "",
         "load_avg": "1.2,1.4,1.5", "owner_name": "adminhappy"},
        {"id": 2, "name": "worker-linux-02", "device_name": "linux-02", "status": "online",
         "health": "online", "metrics_age_seconds": 5, "metrics_stale": False,
         "last_seen_at": _iso(0), "last_ip": "10.0.0.12", "cpu_percent": 22.1,
         "memory_percent": 48.9, "disk_percent": 31.0, "tmp_percent": 8.0,
         "bandwidth_percent": 15.0, "bandwidth_mbps": 40.0, "cpu_cores": 4,
         "memory_total_mb": 16384, "memory_used_mb": 8012, "spec": "",
         "load_avg": "0.8,0.9,1.0", "owner_name": "adminhappy"},
        {"id": 3, "name": "worker-win-03", "device_name": "win-03", "status": "offline",
         "health": "offline", "metrics_age_seconds": 3600, "metrics_stale": True,
         "last_seen_at": _iso(60), "last_ip": "10.0.0.13", "cpu_percent": 0,
         "memory_percent": 0, "disk_percent": 0, "tmp_percent": 0,
         "bandwidth_percent": 0, "bandwidth_mbps": 0, "cpu_cores": 8,
         "memory_total_mb": 32768, "memory_used_mb": None, "spec": "",
         "load_avg": "", "owner_name": "adminhappy"},
    ]
    runtimes = [
        {"id": 11, "name": "coding", "status": "online", "health": "online", "mode": "remote",
         "provider": "gitcode", "last_seen_at": _iso(0), "healthy": True, "busy_slots": 2,
         "max_concurrent": 4, "running": 2, "avg_duration": 42.5, "version": "v1.8.2",
         "device_name": "mac-01", "probe_status": "ok", "probe_latency": 12,
         "probe_last": _iso(0), "probe_error": "", "probe_reason": "", "health_score": 96,
         "health_consecutive_failures": 0, "health_heartbeat_alive": True},
        {"id": 12, "name": "qa", "status": "online", "health": "online", "mode": "remote",
         "provider": "gitcode", "last_seen_at": _iso(0), "healthy": True, "busy_slots": 1,
         "max_concurrent": 3, "running": 1, "avg_duration": 28.0, "version": "v1.8.1",
         "device_name": "linux-02", "probe_status": "ok", "probe_latency": 9,
         "probe_last": _iso(0), "probe_error": "", "probe_reason": "", "health_score": 91,
         "health_consecutive_failures": 0, "health_heartbeat_alive": True},
        {"id": 13, "name": "sre", "status": "offline", "health": "offline", "mode": "remote",
         "provider": "gitcode", "last_seen_at": _iso(60), "healthy": False, "busy_slots": 0,
         "max_concurrent": 2, "running": 0, "avg_duration": 0, "version": "v1.7.9",
         "device_name": "win-03", "probe_status": "fail", "probe_latency": 0,
         "probe_last": _iso(55), "probe_error": "connection refused", "probe_reason": "",
         "health_score": 0, "health_consecutive_failures": 4, "health_heartbeat_alive": False},
        {"id": 14, "name": "vod", "status": "online", "health": "online", "mode": "local",
         "provider": "local", "last_seen_at": _iso(0), "healthy": True, "busy_slots": 0,
         "max_concurrent": 2, "running": 0, "avg_duration": 0, "version": "v1.8.2",
         "device_name": "本机直连", "probe_status": "ok", "probe_latency": 3,
         "probe_last": _iso(0), "probe_error": "", "probe_reason": "", "health_score": 99,
         "health_consecutive_failures": 0, "health_heartbeat_alive": True},
    ]
    return {
        "timestamp": now.isoformat(),
        "tasks": {
            "status_counts": status_counts, "issue_stats": issue_stats,
            "in_progress": 5, "stuck_count": 1,
            "stuck_tasks": [{"id": "t_8f3a", "agent_type": "coding", "runtime_id": 11,
                             "started_at": _iso(42),
                             "repo_key": "gitcode:grape-local-demo/developer-portal",
                             "issue_id": "#1024", "event_seq": 1}],
            "failed_tasks": [{"id": "t_2c11", "agent_type": "qa", "runtime_id": 12,
                              "started_at": _iso(130), "completed_at": _iso(128),
                              "repo_key": "gitcode:grape-local-demo/developer-portal",
                              "issue_id": "#1021", "event_seq": 3, "result_text": "测试断言失败",
                              "exit_code": 1,
                              "errors": [{"error_code": "E_TEST_FAILED", "message": "assertion failed"}],
                              "failure_info": {}}],
            "error_code_counts": {"E_TEST_FAILED": 1, "E_TIMEOUT": 1},
            "by_source": {"coding": {"queued": 1, "running": 2}, "qa": {"queued": 0, "running": 1}},
            "today": {},
        },
        "runtimes": {
            "total": len(runtimes), "online": 3, "offline": 1,
            "by_mode": {"remote": 2, "local": 1, "unknown": 0}, "list": runtimes,
        },
        "workers": {
            "total": len(workers), "online": 2, "offline": 1, "list": workers,
        },
        "degraded": [],
    }


def _mock_ops_timeline(repo: str = "") -> dict:
    """临时演示 mock：任务时序（按 issue 分组的事件链，GRAPE_MOCK=1）。"""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    def _iso(min_ago=0):
        return (now - timedelta(minutes=min_ago)).isoformat()
    repo_key = repo or "gitcode:grape-local-demo/developer-portal"
    def _ev(seq, event_type, agent, skill, status, dur, min_ago, task_id, engine):
        return {"seq": seq, "eventType": event_type, "agentType": agent, "skill": skill,
                "status": status, "duration": dur, "createdAt": _iso(min_ago),
                "actor": "adminhappy", "title": "", "taskId": task_id, "engine": engine}
    def _mk(issue_id, title, events):
        return {"issueId": issue_id, "title": title, "repoKey": repo_key,
                "eventCount": len(events),
                "firstAt": events[0]["createdAt"] if events else "",
                "lastAt": events[-1]["createdAt"] if events else "", "events": events}
    issues = [
        _mk("#1024", "修复计费服务支付回调超时", [
            _ev(1, "issue_opened", "vod", "需求理解", "completed", 12, 300, "t_vod1", "vod-本机直连"),
            _ev(2, "issue_comment", "coding", "编码", "completed", 180, 260, "t_8f3a", "coding-mac-01"),
            _ev(3, "issue_updated", "coding", "代码审查", "failed", 90, 130, "t_8f3a", "coding-mac-01"),
        ]),
        _mk("#1023", "新增用户导出报表接口", [
            _ev(1, "issue_opened", "vod", "需求理解", "completed", 10, 240, "t_vod2", "vod-本机直连"),
            _ev(2, "issue_comment", "coding", "编码", "completed", 240, 200, "t_c12", "coding-mac-01"),
            _ev(3, "issue_comment", "qa", "测试", "completed", 60, 120, "t_qa2", "qa-linux-02"),
        ]),
        _mk("#1021", "部署失败：数据库迁移脚本冲突", [
            _ev(1, "issue_opened", "vod", "需求理解", "completed", 8, 200, "t_vod3", "vod-本机直连"),
            _ev(2, "issue_comment", "sre", "部署", "failed", 45, 150, "t_2c11", "sre-win-03"),
        ]),
        _mk("#1019", "优化慢查询：订单列表分页", [
            _ev(1, "issue_opened", "vod", "需求理解", "completed", 9, 90, "t_vod4", "vod-本机直连"),
            _ev(2, "issue_comment", "coding", "编码", "completed", 150, 60, "t_c13", "coding-mac-01"),
        ]),
    ]
    return {"repoKey": repo_key, "issues": issues}


def _stuck_minutes() -> int:
    """stuck 预警阈值（分钟，Issue #470：随统一超时配置派生，默认超时 3600s → 22min）。"""
    from src.kernel.config import get_stuck_threshold_minutes
    return get_stuck_threshold_minutes()

# ===== Issue #180: 本机带宽占用率差分采样缓存 =====
_BW_SNAPSHOT = {"ts": 0.0, "bytes": 0}

# R16.2.2: error_code → 本地化文案映射
# 从 i18n locales 文件加载，dashboard API 返回时映射到前端可读文案
_ERROR_CODE_I18N_CACHE: dict | None = None

def _load_error_code_i18n() -> dict:
    """加载 error_code 的 i18n 映射（zh/en 双语）。"""
    global _ERROR_CODE_I18N_CACHE
    if _ERROR_CODE_I18N_CACHE is not None:
        return _ERROR_CODE_I18N_CACHE
    import json as _json, os
    _result = {}
    # 兼容源码树（src/domains/insight/routes → 3 级到 src）与安装布局（多一级），
    # 逐个候选目录探测，避免路径差一级导致映射恒空。
    _here = os.path.dirname(__file__)
    _locales_dir = ""
    for _ups in (("..", "..", ".."), ("..", "..", "..", "..")):
        _api_root = os.path.join(_here, *_ups, "api")
        for _sub in (("frontend", "shell", "locales"), ("static", "locales")):
            _cand = os.path.join(_api_root, *_sub)
            if os.path.isdir(_cand):
                _locales_dir = _cand
                break
        if _locales_dir:
            break
    for _lang in ("zh", "en"):
        _path = os.path.join(_locales_dir, _lang, "app.json")
        try:
            with open(_path, "r", encoding="utf-8") as _f:
                _data = _json.loads(_f.read())
                # 既有多语言文件使用单数 "error" 键，新增文案也可能落复数 "errors"。
                # 两个键必须**合并**（而非 else 回退）：复数键非空会短路单数键，
                # 导致既有约 20 个错误码读不到（Issue #6026 QA Standards 2）。
                _singular = _data.get("error", {})
                _plural = _data.get("errors", {})
                _merged = {}
                if isinstance(_singular, dict):
                    _merged.update(_singular)
                if isinstance(_plural, dict):
                    _merged.update(_plural)
                _result[_lang] = _merged
        except Exception:
            _result[_lang] = {}
    _ERROR_CODE_I18N_CACHE = _result
    return _result

def _resolve_error_messages(errors: list, lang: str = "zh") -> list:
    """R16.2.2: 遍历 errors 数组，将 error_code 映射为本地化文案。

    每个 error 对象如果含 error_code 字段，附加 localized_message（按 lang 查 i18n 映射）。
    保留原始 message 字段（英文，供 console/debug 用）。
    """
    if not errors:
        return errors
    _i18n = _load_error_code_i18n()
    _lang_map = _i18n.get(lang, {})
    _result = []
    for _e in errors:
        if isinstance(_e, dict):
            _code = _e.get("error_code", "")
            if _code and _code in _lang_map:
                _e["localized_message"] = _lang_map[_code]
            _result.append(_e)
        else:
            _result.append(_e)
    return _result

def _local_bandwidth() -> tuple:
    """psutil.net_io_counters() 汇总非 loopback 网卡吞吐，两次调用差分算速率。
    返回 (percent, mbps)：percent 基于 RUNTIME_BANDWIDTH_THRESHOLD_MBPS（默认 10）。
    首次调用无基准返回 (0.0, 0.0)。"""
    global _BW_SNAPSHOT
    try:
        import os as _os
        import time as _t
        import psutil as _ps
        _per = _ps.net_io_counters(pernic=True)
        _cur_bytes = 0
        for _name, _cnt in _per.items():
            if _name == "lo":
                continue
            _cur_bytes += _cnt.bytes_recv + _cnt.bytes_sent
        _now = _t.time()
        _prev_ts = _BW_SNAPSHOT["ts"]
        _prev_bytes = _BW_SNAPSHOT["bytes"]
        _BW_SNAPSHOT["ts"] = _now
        _BW_SNAPSHOT["bytes"] = _cur_bytes
        if _prev_ts <= 0 or _prev_bytes <= 0:
            return 0.0, 0.0
        _dt = _now - _prev_ts
        _db = _cur_bytes - _prev_bytes
        if _dt <= 0 or _db < 0:
            return 0.0, 0.0
        _mbps = _db * 8 / _dt / 1e6
        _thr = float(_os.environ.get("RUNTIME_BANDWIDTH_THRESHOLD_MBPS", "10"))
        if _thr <= 0:
            return 0.0, round(_mbps, 1)
        _pct = round(min(_mbps / _thr * 100, 100.0), 1)
        return _pct, round(_mbps, 1)
    except Exception:
        return 0.0, 0.0

# ===== 能效看板（Issue #1229，由 weekly-10 迁入）：必须在 /{owner}/{repo} 之前注册 =====
import re

def _efficiency_bot_usernames() -> set:
    """bot 用户名集合（bot 是执行方不是需求方，不计入协作者）。失败按空集合降级。"""
    try:
        from src.domains.mgmt.public import get_all_bot_usernames  # 跨域走 owner public
        return {u for u in (get_all_bot_usernames() or []) if u}
    except Exception as e:
        log.warning(f"Dashboard efficiency: bot usernames load failed: {e}")
        return set()

_UNASSIGNED_LABEL = "(未归属)"

# bot 名形态（Issue #1337）：必须带分隔符或整名就是 bot，避免把真人 login 误杀。
# 反例（实测）：abbot / robot / talbot 都以 "bot" 结尾但都是真人账号。
_BOT_NAME_RE = re.compile(r"(?:^|[-_])bot$", re.IGNORECASE)

def _is_bot_name(name: str) -> bool:
    """bot 规则识别（Issue #1337）：`bot` / `*_bot` / `*-bot`，大小写不敏感。

    不能用裸 `endswith('bot')`：abbot / robot / talbot 这类真人账号会被当成 bot
    从看板里静默丢掉（与 issue 抱怨的「数据不全」同一性质）。已知 bot 名单
    （managed_repos.bot_username / 全局 bot 配置）仍由调用方 `_bots` 兜底，
    svc-bot-account 这类非 `*bot` 形态的机器人靠名单命中。
    """
    n = (name or "").strip()
    return bool(n) and bool(_BOT_NAME_RE.search(n))

def _efficiency_uid_name_loader(c):
    """批量加载 user_id → 用户名映射（账号域 grape_accounts.username，平台无关。

    合并重同步：weekly-10 版查 unified_user_mapping 的 gitcode_user/github_login
    双列——多平台解耦后归属展示统一走账号域名。

    分块查询规避 SQLite 变量上限；返回 {user_id: name}（仅含有名字的行）。
    """
    cache: dict = {}

    def _load(uids) -> dict:
        todo = sorted({u for u in uids if u and u not in cache})
        for i in range(0, len(todo), 500):
            part = todo[i:i + 500]
            _ph = ",".join("?" * len(part))
            # 账号名读归 mgmt 域（分块原语）
            for uid, name in _mgmt_dash.account_names_by_ids(part).items():
                cache[uid] = name
        return cache

    return _load

@router.get("/efficiency", operation_id="dashboard_efficiency", summary="Efficiency board (deprecated)",
            deprecated=True,
            description="**Deprecated（2026-11-09）**：由 `GET /efficiency/board`（flow efficiency 10 卡）"
                        "取代，前端已切换；本端点保留 6 个月兼容期，仅返回旧的按协作者表。\n\n"
                        "Issue #1229: per-contributor aggregation for the current repo — "
            "issues opened / completed (issue table, creator with assignee fallback) "
            "plus LLM token usage attributed via task->issue creator chain "
            "(obs_llm_usage run_kind='task'; total = input+output+cache_read+cache_write). "
            "Bots and subtask rows are excluded; empty contributors = empty state.")
def get_efficiency_board(repo: str = "", limit: int = 50,
                         user: dict = Depends(require_org_member)):
    """能效看板聚合端点：按当前仓库、按协作者输出提需求/完成/token 统计。

    - 提需求/完成：`issue` 单表（Phase C3 权威，get_issue_stage 同源）；
      归属人 = COALESCE(NULLIF(created_by,''), assignee)；完成 = status='completed'；
      排除 bot 创建人与子任务行（is_subtask_mode=1，归属父需求）。
    - token：`obs_llm_usage`（run_kind='task'）按 task_id SUM（五项 token 与
      src/domains/insight/observability/tokens.py 同口径：total 不含 reasoning），经
      `agent_tasks.issue_id` 回链 issue 创建人；孤儿任务（无 issue 行/归属 bot）丢弃。
    - 仓库隔离：repo 支持 owner/repo 与 platform:owner/repo 两种入参，
      前缀按平台卡目录派生（repo_key_candidates），不再写死双平台；空 repo 返回空态。
    - 任何查询异常降级为该路径空结果（统计不拖垮页面），绝不向上抛。
    """
    from src.kernel.repo_key import to_repo_key, repo_key_candidates
    from src.kernel.session_manager import db, db_lock

    # repo 归一化：入参可带或不带平台前缀；统一双前缀候选（与 get_dashboard 口径一致）
    repo_keys = []
    repo_key_out = ""
    if repo and repo.strip():
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        repo_keys = repo_key_candidates(_base)
        # 出参前缀必须沿用入参的平台（原来一律 to_repo_key(_base) → 裸前缀默认 gitcode，
        # gitee/gitlab 仓的仪表盘会被标成 gitcode，链接/缓存键全错；2026-11-14 深度检查）
        _prov_in = repo.split(":", 1)[0] if ":" in repo else ""
        repo_key_out = to_repo_key(_base, provider=_prov_in) if _prov_in else to_repo_key(_base)

    out = {
        "repo": repo_key_out,
        "total_issues": 0,
        "completed_issues": 0,
        "total_tokens": 0,
        "contributors": [],
    }
    if not repo_keys:
        return out  # 未指定仓库：空态（不做全库聚合）

    try:
        from src.api.deps import check_repo_access
        check_repo_access(user, repo_key_out)
    except Exception as e:
        log.warning(f"Dashboard efficiency: repo access check failed: {e}")
        raise

    _rk_ph = ",".join("?" * len(repo_keys))
    _bots = _efficiency_bot_usernames()

    def _is_contributor(name: str) -> bool:
        return (bool(name) and name != "unknown" and not _is_bot_name(name)
                and name not in _bots)

    # --- ① 提需求/完成数（issue 单表） ---
    contrib: dict = {}   # user -> {issues, completed, input, output}
    load_uid_names = None
    try:
        with db_lock:
            c = db.cursor()
            load_uid_names = _efficiency_uid_name_loader(c)
            _rows = _rt_dash.dashboard_issue_contrib(repo_keys)
            _uid_names = load_uid_names(r[2] for r in _rows)
            for creator, assignee, uid, cnt, done in _rows:
                name = creator.strip() or assignee.strip() or _uid_names.get(uid, "")
                if not name:
                    # 双空且 user_id 无映射 → 「未归属」档，计数可对账不丢数（Issue #1337 B）
                    name = _UNASSIGNED_LABEL
                elif not _is_contributor(name):
                    continue
                slot = contrib.setdefault(
                    name, {"issues": 0, "completed": 0, "input": 0, "output": 0, "cache": 0})
                slot["issues"] += int(cnt or 0)
                slot["completed"] += int(done or 0)
    except Exception as e:
        log.warning(f"Dashboard efficiency: issue aggregate failed: {e}")

    # --- ② token 归属链：obs_llm_usage → agent_tasks.issue_id → issue 创建人 ---
    try:
        with db_lock:
            c = db.cursor()
            if load_uid_names is None:
                load_uid_names = _efficiency_uid_name_loader(c)
            # 先按任务聚合（行数=任务数，可控），task 行上带仓库与 issue_id
            c.execute(
                "SELECT u.task_id, SUM(u.input_tokens), SUM(u.output_tokens),"
                " SUM(u.cache_read_tokens), SUM(u.cache_write_tokens)"
                " FROM obs_llm_usage u WHERE u.run_kind='task'"
                f" AND u.repo_key IN ({_rk_ph}) GROUP BY u.task_id",
                tuple(repo_keys))
            task_tokens = {
                r[0]: (int(r[1] or 0), int(r[2] or 0), int(r[3] or 0), int(r[4] or 0))
                for r in c.fetchall()
            }
            # 回链分块查询：SQLite 变量上限 999/32766 视版本，大仓库任务数可能超限
            _task_items = list(task_tokens.items())
            # 回链（agent_tasks ⋈ issue，两表都在运行域）：分块与 JOIN 都下沉到 owner 域
            _task_rows = _rt_dash.dashboard_task_issue_rows([tid for tid, _ in _task_items])
            _uid_names = load_uid_names(r[3] for r in _task_rows)
            for task_id, created_by, assignee, uid, is_sub, issue_id in _task_rows:
                name = ((created_by or "").strip() or (assignee or "").strip()
                        or _uid_names.get(uid or 0, ""))
                if is_sub:
                    continue  # 子任务行归属父需求
                if not name:
                    # 孤儿任务（LEFT JOIN 未命中、无 issue 行）→ 用量丢弃；
                    # 命中行但归属全空（user_id NULL/0 无映射）→ 「未归属」档，
                    # 口径同 issue 链 COALESCE(user_id,0)（Issue #1337 B）。
                    if issue_id is None:
                        continue
                    name = _UNASSIGNED_LABEL
                elif not _is_contributor(name):
                    continue  # bot 的 issue：命中 issue 行但被 bot 规则排除 → 用量丢弃
                slot = contrib.setdefault(
                    name, {"issues": 0, "completed": 0, "input": 0, "output": 0, "cache": 0})
                it, ot, cr, cw = task_tokens.get(task_id, (0, 0, 0, 0))
                slot["input"] += it
                # cache 读写计入 total（同 tokens.py 口径），保留独立缓存桶：
                # 并入 output 桶会导致 output 列失真，故 total=input+output+cache。
                slot["output"] += ot
                slot["cache"] += cr + cw
    except Exception as e:
        log.warning(f"Dashboard efficiency: token aggregate failed: {e}")

    # --- ③ 汇总排序（issues DESC, tokens DESC, user ASC）+ 截断 ---
    rows = []
    for name, d in contrib.items():
        total = int(d["input"]) + int(d["output"]) + int(d.get("cache", 0))
        rows.append({
            "user": name,
            "issues": int(d["issues"]),
            "completed": int(d["completed"]),
            "input_tokens": int(d["input"]),
            "output_tokens": int(d["output"]),
            "total_tokens": total,
        })
    rows.sort(key=lambda r: (-r["issues"], -r["total_tokens"], r["user"]))
    try:
        _limit = max(1, min(int(limit or 50), 200))
    except (TypeError, ValueError):
        _limit = 50
    out["contributors"] = rows[:_limit]
    out["total_issues"] = sum(r["issues"] for r in rows)
    out["completed_issues"] = sum(r["completed"] for r in rows)
    out["total_tokens"] = sum(r["total_tokens"] for r in rows)
    return out


# ---- 能效看板 mock（GRAPE_MOCK=1，与 /efficiency/board 同结构，不落库）----

_EFF_MOCK_TITLES = [
    "登录态失效后未自动跳转登录页",
    "流水线重派失败缺少错误归因",
    "事件详情 agent_logs 过大拖慢首屏",
    "沙箱创建超时未回收僵尸行",
    "知识库分类树展开状态不保留",
    "IM 渠道消息发送偶发丢字符",
    "场景市场搜索命中率偏低",
    "需求看板筛选条件重置丢失",
    "PR 订阅通知延迟超过 10 分钟",
    "运行时健康分刷新卡顿",
    "插件市场安装态缓存不一致",
    "任务派发详情缺少组织归属",
    "API Token 过期无刷新提示",
    "webhook 签名校验失败重试",
    "对话流式输出中断未续传",
    "自动化任务触发条件配置丢失",
    "观测指标大盘时区偏差",
    "技能体检报告无法导出",
    "仓库授权行同步大小写漂移",
    "多语言文案键缺失回退英文",
]


def _eff_mock_week_labels(now, weeks):
    """当前周往前 weeks 周的 ISO 周标签（短/全两种），与 build_throughput 同口径。"""
    from datetime import timedelta
    cur = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)
    starts = [cur - timedelta(weeks=weeks - 1 - i) for i in range(weeks)]
    labels = ["W%02d" % s.isocalendar()[1] for s in starts]
    full = ["%d-W%02d" % (s.isocalendar()[0], s.isocalendar()[1]) for s in starts]
    return labels, full


def _eff_mock_delivery(p50, p90, p99, n):
    """⑩ 任务交付的单个分组切片（分钟原始单位 + 分桶）。"""
    return {
        "p50_min": p50, "p90_min": p90, "p99_min": p99, "sample": n,
        "buckets": [
            {"label": "<1分钟", "count": int(n * 0.19)},
            {"label": "1-5分钟", "count": int(n * 0.33)},
            {"label": "5-15分钟", "count": int(n * 0.21)},
            {"label": "15-60分钟", "count": int(n * 0.14)},
            {"label": "1-3小时", "count": int(n * 0.09)},
            {"label": ">3小时", "count": int(n * 0.04)},
        ],
    }


def _mock_efficiency_board(repo: str = "", weeks: int = 12) -> dict:
    """能效看板 10 段模拟数据（与 build_board 同结构）。"""
    from datetime import datetime, timedelta
    now = datetime.now()
    weeks = max(4, min(int(weeks or 12), 26))
    labels, full = _eff_mock_week_labels(now, weeks)
    created, completed, backlog = [], [], []
    running = 9
    for i in range(weeks):
        c = 6 + (i % 3)
        d = 5
        created.append(c)
        completed.append(d)
        running += c - d
        backlog.append(max(0, running))
    last_sync = (now - timedelta(minutes=26)).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "repo": repo,
        "empty": False,
        "range": {
            "week": full[-1] if full else "",
            "weeks_back": weeks,
            "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "timezone": "Asia/Shanghai",
        },
        "summary": {
            "created_total": 87, "completed_total": 63, "open_total": 24,
            "unassigned": 3, "last_issue_at": last_sync,
            "stale_days": 0.2, "stale": False,
        },
        "net_flow": {
            "week": full[-1] if full else "",
            "week_created": created[-1], "week_completed": completed[-1],
            "week_net": created[-1] - completed[-1],
            "last4_weeks_net": sum(created[-4:]) - sum(completed[-4:]),
            "backlog": backlog[-1],
            "backlog_trend": "up" if backlog[-1] >= backlog[-5] else "down",
        },
        "throughput": {
            "weeks": labels, "week_labels_full": full,
            "created": created, "completed": completed, "backlog": backlog,
        },
        "aging": {
            "open": 24, "threshold_days": 7, "over_threshold": 5,
            "p50_days": 2.3, "p90_days": 9.5, "sample": 24,
            "buckets": [
                {"label": "<1小时", "count": 3},
                {"label": "1-4小时", "count": 4},
                {"label": "4-8小时", "count": 2},
                {"label": "8-24小时", "count": 4},
                {"label": "1-3天", "count": 3},
                {"label": "3-7天", "count": 3},
                {"label": "1-2周", "count": 3},
                {"label": ">2周", "count": 2},
            ],
        },
        "cycle_time": {
            "unit": "days", "p50": 1.2, "p75": 3.4, "p90": 6.8,
            "sample": 63, "dirty_skipped": 1,
            "buckets": [
                {"label": "<1天", "count": 18},
                {"label": "1-3天", "count": 22},
                {"label": "3-7天", "count": 12},
                {"label": "1-2周", "count": 7},
                {"label": "2-4周", "count": 3},
                {"label": ">4周", "count": 1},
            ],
        },
        "wip_by_assignee": {
            "items": [
                {"name": "adminhappy", "count": 8, "open": 8, "completed": 22,
                 "total": 30, "kind": "human", "share": 0.33},
                {"name": "happy", "count": 6, "open": 6, "completed": 18,
                 "total": 24, "kind": "human", "share": 0.25},
                {"name": "zhangsan", "count": 4, "open": 4, "completed": 12,
                 "total": 16, "kind": "human", "share": 0.17},
                {"name": "svc-bot-account", "count": 3, "open": 3, "completed": 11,
                 "total": 14, "kind": "bot", "share": 0.12},
                {"name": "未分配", "count": 3, "open": 3, "completed": 0,
                 "total": 3, "kind": "unassigned", "share": 0.12},
            ],
            "total": 24, "human_total": 18, "completed_total": 63,
            "bot_total": 3, "unassigned_total": 3,
            "human_share": 0.75, "top2_share": 0.58,
        },
        "task_delivery": {
            "p50_min": 3.2, "p90_min": 42.0, "p99_min": 128.5,
            "sample": 210, "total_tasks": 215, "dirty_skipped": 3,
            "group_by": "all",
            "buckets": [
                {"label": "<1分钟", "count": 40},
                {"label": "1-5分钟", "count": 70},
                {"label": "5-15分钟", "count": 45},
                {"label": "15-60分钟", "count": 30},
                {"label": "1-3小时", "count": 18},
                {"label": ">3小时", "count": 7},
            ],
            "by_status": {
                "completed": _eff_mock_delivery(4.5, 55.0, 145.0, 150),
                "failed": _eff_mock_delivery(0.8, 6.0, 20.0, 45),
                "cancelled": _eff_mock_delivery(2.0, 12.0, 30.0, 15),
            },
            "by_agent_type": {
                "coding": _eff_mock_delivery(5.0, 60.0, 160.0, 90),
                "qa": _eff_mock_delivery(2.5, 30.0, 90.0, 60),
                "sre": _eff_mock_delivery(3.0, 25.0, 70.0, 40),
                "vod": _eff_mock_delivery(1.5, 18.0, 50.0, 20),
            },
        },
        "data_quality": {
            "issue_last_sync": last_sync, "stale": False, "stale_days": 0.2,
        },
    }


def _mock_efficiency_daily(repo: str = "", week: str = "") -> dict:
    """某周每日拆解模拟数据（与 build_daily 同结构）。"""
    from datetime import datetime, timedelta
    from src.domains.insight.observability.efficiency import parse_week_label
    now = datetime.now()
    monday = parse_week_label(week) or (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)
    wd = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    days = []
    for i in range(7):
        start = monday + timedelta(days=i)
        days.append({
            "date": start.strftime("%Y-%m-%d"),
            "label": start.strftime("%m-%d"),
            "weekday": wd[i],
            "created": 1 + (i % 2),
            "completed": i % 2,
            "backlog": 20 + i,
        })
    iso = monday.isocalendar()
    return {
        "repo": repo,
        "empty": False,
        "week": "%d-W%02d" % (iso[0], iso[1]),
        "week_start": monday.strftime("%Y-%m-%d"),
        "days": days,
        "totals": {
            "created": sum(d["created"] for d in days),
            "completed": sum(d["completed"] for d in days),
        },
    }


def _mock_efficiency_issues(repo: str = "", kind: str = "aging", bucket: str = "",
                            threshold_days: int = 7, limit: int = 20, offset: int = 0) -> dict:
    """某桶 issue 列表模拟数据（与 build_issue_list 同结构）。"""
    from datetime import datetime, timedelta
    now = datetime.now()
    owners = ["adminhappy", "happy", "zhangsan", "svc-bot-account"]
    pool = []
    for i in range(28):
        is_cycle = kind == "cycle"
        rec = {
            "number": 1020 + i,
            "title": _EFF_MOCK_TITLES[i % len(_EFF_MOCK_TITLES)],
            "status": "completed" if is_cycle else ("in_progress" if i % 3 == 0 else "open"),
            "stage": "done" if is_cycle else "dev",
            "scene": ("场景-%02d" % (i % 6 + 1)) if i % 4 else "",
            "created_by": owners[i % 4],
            "created_at": (now - timedelta(days=i % 20, hours=i % 24)).strftime("%Y-%m-%d %H:%M"),
            "metric": round(1.0 + (i * 3) % 20, 1) if is_cycle else round(0.5 + (i * 5) % 15, 1),
            "metric_unit": "hours" if is_cycle else "days",
        }
        if is_cycle:
            rec["completed_at"] = (now - timedelta(days=i % 10)).strftime("%Y-%m-%d %H:%M")
        pool.append(rec)
    total = len(pool)
    off = max(0, int(offset or 0))
    lim = max(1, min(int(limit or 20), 200))
    return {"repo": repo, "kind": kind, "bucket": bucket, "total": total,
            "offset": off, "limit": lim, "items": pool[off:off + lim], "empty": total == 0}


@router.get("/ops/engine-select-explain", operation_id="dashboard_ops_engine_select_explain",
            summary="Engine selection explain", description="Issue #605: explain engine dispatch candidates "
            "for a (repo, agent_type, scene) — bound engines, per-candidate filter reasons, "
            "broadcast pool and legacy selection result. Read-only.")
def get_engine_select_explain(repo: str = "", agent_type: str = "vod", scene_id: str = "",
                              user: dict = Depends(require_org_member)):
    """主控侧取证接口（Issue #605）：解释引擎派发候选与过滤原因（只读）。

    - repo：仓库 repo_key（如 gitcode:owner/repo 或 owner/repo）
    - agent_type：agent 角色（vod/coding/qa/sre/issue）
    - scene_id：场景 ID（空则无场景绑定口径）
    返回 explain_engine_selection 结果：bound_engine_ids / candidates（含 reasons）/
    pool_engine_ids / selected。库内字段（healthy/online/last_seen）与 console 展示
    不一致的核对可由 candidates 字段直接完成。
    """
    from src.domains.runtime.public import explain_engine_selection
    try:
        return {"ok": True, **explain_engine_selection(repo, agent_type, scene_id=scene_id)}
    except Exception as e:
        log.warning(f"Dashboard: engine-select-explain failed: {e}")
        return {"ok": False, "error": str(e)[:200]}

@router.get("/efficiency/board", operation_id="dashboard_efficiency_board",
            summary="Efficiency flow board",
            description="能效看板 2.0（flow efficiency）：净流入 / 总工作量 / 在制工作项 / "
                        "本周完成 / 超龄未关 / 周吞吐与累计积压 / 周期时间，单请求一次返回。"
                        "口径见 docs/weekly-10/efficiency-board-redesign-2026-11-09.md。")
def get_efficiency_flow_board(repo: str = "", weeks: int = 12,
                              age_threshold_days: int = 7,
                              group_by: str = "all",
                              user: dict = Depends(require_org_member)):
    """能效看板 2.0 聚合端点（P1 六段）。

    - 净流入 / 吞吐：按 ISO 周（周一起算，CST）分桶，累计积压用 created/completed 回算，
      不需要历史快照表。
    - 在制 / 超龄：未关闭 = status 不在 (completed, cancelled)；「超龄」按龄期阈值，
      **不是期限**——grape 没有 due date（payload 有字段但实测全空且未落库）。
    - 周期时间：仅 completed 且有 completed_at 的样本，响应用 sample 暴露样本量。
    - 任务交付：agent_tasks started_at→completed_at；group_by 切 all/completed/failed/
      cancelled，非法值回退 all；by_status / by_agent_type 始终给全量拆分。
    - 仓库隔离：repo 空 → 空态（不做全库聚合）；越权 → 沿用 check_repo_access 的 403/404。
    - 任何查询异常不外抛，按段降级为空结果（与 /efficiency 同策略），不拖垮页面。
    """
    if _ops_mock_enabled():
        return _mock_efficiency_board(repo, weeks)
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import db, db_lock
    from src.domains.insight.observability.efficiency import build_board

    repo_keys = []
    repo_key_out = ""
    if repo and repo.strip():
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        repo_keys = repo_key_candidates(_base)
        # 出参前缀必须沿用入参的平台（原来一律 to_repo_key(_base) → 裸前缀默认 gitcode，
        # gitee/gitlab 仓的仪表盘会被标成 gitcode，链接/缓存键全错；2026-11-14 深度检查）
        _prov_in = repo.split(":", 1)[0] if ":" in repo else ""
        repo_key_out = to_repo_key(_base, provider=_prov_in) if _prov_in else to_repo_key(_base)

    if not repo_keys:
        return build_board(None, [], repo_label="", weeks=weeks,
                           age_threshold_days=age_threshold_days,
                           delivery_group="all")

    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key_out)

    try:
        _weeks = max(4, min(int(weeks or 12), 26))
    except (TypeError, ValueError):
        _weeks = 12
    try:
        _threshold = max(1, min(int(age_threshold_days or 7), 90))
    except (TypeError, ValueError):
        _threshold = 7
    _group = (group_by or "all").strip().lower()
    if _group not in ("all", "completed", "failed", "cancelled"):
        _group = "all"

    try:
        with db_lock:
            return build_board(db.cursor(), repo_keys, repo_label=repo_key_out,
                               weeks=_weeks, age_threshold_days=_threshold,
                               bot_names=_efficiency_bot_usernames(),
                               delivery_group=_group)
    except Exception as e:
        log.warning(f"Dashboard efficiency board failed: {e}")
        return {
            "repo": repo_key_out, "empty": True, "error": "aggregation_failed",
            "summary": {}, "net_flow": {}, "throughput": {},
            "aging": {}, "cycle_time": {},
        }

def _eff_repo_keys(repo: str):
    """repo 入参归一化 → (repo_keys, repo_key_out)。空入参返回空（仓库维度视图）。"""
    from src.kernel.repo_key import to_repo_key
    if not (repo and repo.strip()):
        return [], ""
    base = repo.split(":", 1)[1] if ":" in repo else repo
    _prov_in2 = base.split(":", 1)[0] if ":" in base else ""
    return repo_key_candidates(base), (to_repo_key(base.split(":", 1)[-1], provider=_prov_in2)
                                      if _prov_in2 else to_repo_key(base))

@router.get("/efficiency/daily", operation_id="dashboard_efficiency_daily",
            summary="Efficiency board daily drill-down",
            description="某周按天拆解（新建/关闭/当日累计积压）：④本周完成、⑥周吞吐的点击下钻。"
                        "week 为空取当前周；与看板同源回算，周值 = 该周 7 天之和。")
def get_efficiency_daily(repo: str = "", week: str = "",
                         user: dict = Depends(require_org_member)):
    if _ops_mock_enabled():
        return _mock_efficiency_daily(repo, week)
    from datetime import datetime as _dt
    from src.kernel.session_manager import db, db_lock
    from src.domains.insight.observability.efficiency import (build_daily, parse_week_label,
                                              _fetch_issue_rows, iso_week_label)

    repo_keys, repo_key_out = _eff_repo_keys(repo)
    if not repo_keys:
        return {"repo": "", "empty": True, "message": "no_repo_selected", "days": []}
    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key_out)

    monday = parse_week_label(week) or parse_week_label(iso_week_label(_dt.now()))
    if monday is None:
        return {"repo": repo_key_out, "empty": True, "error": "invalid_week", "days": []}
    try:
        with db_lock:
            out = build_daily(_fetch_issue_rows(db.cursor(), repo_keys), monday)
        out["repo"] = repo_key_out
        out["empty"] = False
        return out
    except Exception as e:
        log.warning(f"Dashboard efficiency daily failed: {e}")
        return {"repo": repo_key_out, "empty": True, "error": "aggregation_failed", "days": []}

@router.get("/efficiency/issues", operation_id="dashboard_efficiency_issues",
            summary="Efficiency board issue drill-down",
            description="某卡片某一行对应的 issue 列表（含场景）：超龄未关/周期时间/积压龄期的点击下钻。"
                        "kind=aging(按龄期桶) | overdue(超阈值) | cycle(按周期桶)；"
                        "limit/offset 分页，total 为全量条数。")
def get_efficiency_issues(repo: str = "", kind: str = "aging", bucket: str = "",
                          threshold_days: int = 7, limit: int = 20, offset: int = 0,
                          user: dict = Depends(require_org_member)):
    if _ops_mock_enabled():
        return _mock_efficiency_issues(repo, kind, bucket, threshold_days, limit, offset)
    from src.kernel.session_manager import db, db_lock
    from src.domains.insight.observability.efficiency import build_issue_list

    repo_keys, repo_key_out = _eff_repo_keys(repo)
    if not repo_keys:
        return {"repo": "", "empty": True, "message": "no_repo_selected", "items": []}
    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key_out)

    try:
        _threshold = max(1, min(int(threshold_days or 7), 90))
    except (TypeError, ValueError):
        _threshold = 7
    try:
        _limit = max(1, min(int(limit or 20), 200))
    except (TypeError, ValueError):
        _limit = 20
    try:
        _offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        _offset = 0
    try:
        with db_lock:
            out = build_issue_list(db.cursor(), repo_keys, kind=(kind or "aging"),
                                   bucket=bucket or "", threshold_days=_threshold,
                                   limit=_limit, offset=_offset)
        out["repo"] = repo_key_out
        return out
    except Exception as e:
        log.warning(f"Dashboard efficiency issues failed: {e}")
        return {"repo": repo_key_out, "items": [], "total": 0, "empty": True,
                "error": "aggregation_failed"}

def _metrics_age_seconds(last_seen_at) -> int | None:
    """last_seen_at → 距现在的秒数；解析不出返回 None（调用方按「未知」处理）。"""
    raw = str(last_seen_at or "").strip()
    if not raw:
        return None
    try:
        from datetime import datetime as _dt, timezone as _tz
        d = _dt.fromisoformat(raw.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=_tz.utc)
        return max(0, int((_dt.now(_tz.utc) - d).total_seconds()))
    except Exception:
        return None


_SPEC_RE = None


def _spec_cpu_mem(spec) -> tuple[int | None, int | None]:
    """把凭据上的 spec 串（如 "8C14G"）解析成 (CPU 核数, 内存总量 MB)。

    worker 心跳只上报**百分比**（cpu_percent / memory_percent），库里没有绝对值。
    spec 是心跳一起上报的机型串，解析后就能把百分比还原成「已用 / 总量」给看板用。
    解析不出（空串、非 "NC MG" 形态、Windows 桌面机）一律返回 (None, None)：调用方
    退回只显示百分比，不编造分母。
    """
    global _SPEC_RE
    if _SPEC_RE is None:
        import re
        _SPEC_RE = re.compile(r"^\s*(\d+)\s*C\s*(\d+(?:\.\d+)?)\s*G\s*$", re.I)
    m = _SPEC_RE.match(str(spec or ""))
    if not m:
        return None, None
    try:
        cores = int(m.group(1)) or None
        mem_gb = float(m.group(2))
    except Exception:
        return None, None
    if not mem_gb or mem_gb <= 0:
        return cores, None
    return cores, int(round(mem_gb * 1024))


@router.get("/ops/overview", operation_id="dashboard_ops_overview", summary="Ops overview", description="Real-time ops overview: task queue depth, running count, stuck detection and runtime online status.")
def get_ops_overview(repo: str = "", user: dict = Depends(require_org_member)):
    """实时运维概览：任务队列深度、运行数、卡住检测、runtime 在线状态。

    参考 multica BusinessSampler（metrics/business_sampler.go）的实时采样设计，
    但通过 Dashboard API 暴露给前端看板，无需 Prometheus 基础设施。

    需登录：user scope worker 按当前用户过滤（与 Agent 运行时页面可见性一致）。
    数据全部来自 agent_tasks / agent_runtimes 表的实时 SQL 查询。
    repo 参数：仓库名（requiredsa/hello-flask），过滤仅该仓库的任务。
    """
    if _ops_mock_enabled():
        return _mock_ops_overview(repo)
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.public import derive_runtime_health
    from datetime import datetime, timezone, timedelta
    import time as _time

    now_ts = _time.time()
    now_iso = datetime.now(timezone.utc).isoformat()

    # repo 过滤条件
    _repo_filter = ""
    _repo_params = []
    repo_key = ""
    if repo:
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        _repo_keys = repo_key_candidates(_base)
        repo_key = _repo_keys[0]
        _repo_filter = f" AND repo_key IN ({','.join('?' * len(_repo_keys))})"
        _repo_params = _repo_keys
    # stuck 阈值：running 超过统一超时配置的派生预警窗口（默认超时 3600s → 22min，
    # 超时前预警；Issue #470 起随 RUNTIME_TASK_TIMEOUT 配置派生，不再写死 22min）
    stuck_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=_stuck_minutes())).isoformat()

    # 组织隔离：非个人组织只显示该组织的引擎/凭据
    from src.domains.mgmt.public import is_org_personal
    _org_id = user.get("org_id", 0)
    _is_personal_org = is_org_personal(_org_id) if _org_id else True
    _filter_org_id = 0 if _is_personal_org else _org_id

    # 组织级任务过滤条件
    _task_org_filter = ""
    _task_org_params = []
    if _filter_org_id:
        _task_org_filter = " AND org_id=?"
        _task_org_params = [_filter_org_id]

    _degraded: list[str] = []

    def _note(_section: str, _exc: Exception) -> None:
        """记录本次响应里哪一段被降级成 0。

        原来各段是 `except Exception: pass`：查询失败时计数器保持 0，而且一条
        日志都不留。前端拿到的就是「全 0」，用户既分不清「这台机器真的没有
        worker」还是「这次查询失败」，事后也查不到。这里一次响应只记一条
        warning，并把段名放进返回体的 degraded 字段，让前端能显示「未知」。
        """
        if _section not in _degraded:
            _degraded.append(_section)
        try:
            import logging as _logging

            _logging.getLogger("devops-bot").warning(
                "ops/overview section %s degraded to empty: %s: %s",
                _section, type(_exc).__name__, _exc)
        except Exception:  # noqa: BLE001 - 日志本身不能拖垮响应
            pass


    with db_lock:
        c = db.cursor()

        # --- 任务队列状态分布（task 级别）---
        # Issue #6026：blocked（需人工处理）是失败终态之一，必须纳入看板统计，
        # 否则账号安全拦截等阻塞任务在状态分布里「凭空消失」。
        task_status_counts = {"queued": 0, "dispatched": 0, "running": 0,
                              "completed": 0, "failed": 0, "blocked": 0,
                              "cancelled": 0}
        try:
            for status, count in _rt_dash.dashboard_task_status_counts(_repo_params, _filter_org_id):
                if status in task_status_counts:
                    task_status_counts[status] = count
        except Exception as _e:
            _note("tasks", _e)

        # --- Issue 级别统计（一个 issue = 一个任务）---
        issue_stats = {"total": 0, "completed": 0, "in_progress": 0,
                       "failed": 0, "blocked": 0}
        try:
            # 每个 issue 取最新 task 的状态作为该 issue 的状态
            _issue_status_map = {}
            for status, count in _rt_dash.dashboard_issue_latest_status_counts(
                    _repo_params, _filter_org_id):
                _issue_status_map[status] = count
            issue_stats["total"] = sum(_issue_status_map.values())
            issue_stats["completed"] = _issue_status_map.get("completed", 0)
            # Issue #6026：blocked 与 failed 同为失败终态，KPI「failed」须合并两者。
            issue_stats["blocked"] = _issue_status_map.get("blocked", 0)
            issue_stats["failed"] = (_issue_status_map.get("failed", 0) +
                                     issue_stats["blocked"])
            issue_stats["in_progress"] = (_issue_status_map.get("running", 0) +
                                          _issue_status_map.get("dispatched", 0) +
                                          _issue_status_map.get("queued", 0))
        except Exception as _e:
            _note("tasks", _e)

        # --- in_progress（dispatched + running）---
        in_progress = task_status_counts["dispatched"] + task_status_counts["running"]

        # --- stuck 检测：running 且 started_at < 30 分钟前 ---
        stuck_tasks = []
        try:
            for r in _rt_dash.dashboard_stuck_tasks(stuck_cutoff, _repo_params, _filter_org_id):
                stuck_tasks.append({
                    "id": r[0], "agent_type": r[1] or "", "runtime_id": r[2],
                    "started_at": normalize_event_time(r[3]), "repo_key": r[4] or "",
                    "issue_id": r[5] or "", "event_seq": r[6] or 0,
                })
        except Exception as _e:
            _note("tasks", _e)

        # --- 最近 failed 任务（最近 20 条）---
        failed_tasks = []
        try:
            for r in _rt_dash.dashboard_failed_tasks(_repo_params, _filter_org_id):
                # errors 字段是 JSON 数组字符串，解析后取前 3 条
                import json as _json
                _errors = []
                try:
                    _errors = _json.loads(r[10]) if r[10] else []
                except Exception:
                    _errors = [r[10]] if r[10] else []
                # R16.2.2: error_code 映射本地化文案
                _errors = _resolve_error_messages(_errors[:3])
                _failure_info = parse_failure_info(r[11]) if len(r) > 11 else {}
                failed_tasks.append({
                    "id": r[0], "agent_type": r[1] or "", "runtime_id": r[2],
                    "started_at": normalize_event_time(r[3]), "completed_at": normalize_event_time(r[4]),
                    "repo_key": r[5] or "", "issue_id": r[6] or "", "event_seq": r[7] or 0,
                    "result_text": (r[8] or "")[:200],
                    "exit_code": r[9],
                    "errors": _errors,
                    "failure_info": _failure_info,
                })
        except Exception as _e:
            _note("tasks", _e)

        # --- Issue #6026：失败任务按 error_code 聚合（任务表/看板直接统计，
        # 无需解析自由文本）。只统计近端失败明细，标签基数受错误码枚举约束。
        error_code_counts = {}
        try:
            for _t in failed_tasks:
                for _err in (_t.get("errors") or []):
                    if isinstance(_err, dict) and _err.get("error_code"):
                        _code = str(_err["error_code"])
                        error_code_counts[_code] = error_code_counts.get(_code, 0) + 1
        except Exception as _e:
            _note("tasks", _e)

        # --- 按来源（agent_type）分组排队/运行数 ---
        task_by_source = {}
        try:
            for atype, status, count in _rt_dash.dashboard_task_by_source(
                    _repo_params, _filter_org_id):
                key = atype or "unknown"
                if key not in task_by_source:
                    task_by_source[key] = {"queued": 0, "running": 0}
                if status == "queued":
                    task_by_source[key]["queued"] += count
                elif status in ("dispatched", "running"):
                    task_by_source[key]["running"] += count
        except Exception as _e:
            _note("tasks", _e)

        # --- worker（凭据）列表 + 资源指标 ---
        # 本机直连引擎（credential_id=0）用 psutil 采集本机资源
        # interval=None 非阻塞：返回自上次调用以来的平均值（10s 刷新间隔内的 CPU 均值）
        # 首次调用返回 0.0（无基准），后续调用返回真实值
        _local_cpu = _local_mem = _local_disk = _local_tmp = 0.0
        _local_bw_pct = 0.0
        _local_bw_mbps = 0.0
        _local_load = ""
        try:
            import psutil as _ps
            _local_cpu = _ps.cpu_percent(interval=None)
            _local_bw_pct, _local_bw_mbps = _local_bandwidth()
            # MEM 用 /proc/meminfo 读取实际进程占用（total - free - buffers - cached，不含缓存）
            try:
                with open("/proc/meminfo") as _mf:
                    _mi = {}
                    for _line in _mf:
                        _p = _line.split(":")
                        if len(_p) == 2:
                            _mi[_p[0]] = int(_p[1].strip().split()[0]) * 1024
                    _total = _mi["MemTotal"]
                    _free = _mi.get("MemFree", 0)
                    _buffers = _mi.get("Buffers", 0)
                    _cached = _mi.get("Cached", 0)
                    _used = _total - _free - _buffers - _cached
                    if _total > 0:
                        _local_mem = round(_used / _total * 100, 1)
                    else:
                        _local_mem = _ps.virtual_memory().percent
            except Exception:
                _local_mem = _ps.virtual_memory().percent
            _local_disk = _ps.disk_usage("/").percent
            # TMP: /tmp 目录使用率（tmpfs 内存文件系统，独立于根分区）
            try:
                _local_tmp = _ps.disk_usage("/tmp").percent
            except Exception:
                _local_tmp = 0.0
            _local_load = ",".join(f"{x:.2f}" for x in _ps.getloadavg())
        except Exception as _e:
            _note("workers", _e)

        worker_list = []
        worker_online = 0
        worker_total = 0

        # 主控机指标由后台定时任务（_server_metrics_loop）每 15 秒写入 DB，
        # dashboard 不再采集/写入本机指标，改为纯读取。

        # 查 worker（凭据），排除已注销（revoked）
        # worker 可见性：非个人组织严格按 org_id 隔离；个人组织 global + user scope
        _uname = user.get("username") or ""
        try:
            _stale_cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
            # 三种可见性口径（组织隔离 / 仓库级 / 个人组织全局）在 owner 域原语里分支
            for w in _rt_dash.dashboard_worker_rows(
                    _stale_cutoff, _filter_org_id, _uname, repo_key, repo):
                # 兼容 14 列（旧 provider / 灰度期远端实现）与 15 列（含 spec）
                _row = tuple(w)
                (wid, wname, wdevice, wstatus, wlast_seen, wip, wcpu, wmem,
                 wdisk, wtmp, wbw, wbm, wload, wowner) = _row[:14]
                wspec = _row[14] if len(_row) > 14 else ""
                worker_total += 1
                w_health = derive_runtime_health(wstatus or "offline", wlast_seen, now_ts)
                w_online = w_health == "online"
                if w_online:
                    worker_online += 1
                _cores, _mem_total_mb = _spec_cpu_mem(wspec)
                _mem_used_mb = None
                if _mem_total_mb and wmem:
                    _mem_used_mb = int(round(_mem_total_mb * float(wmem) / 100.0))
                _m_age = _metrics_age_seconds(wlast_seen)
                worker_list.append({
                    "id": wid, "name": wname or "", "device_name": wdevice or "",
                    "status": wstatus or "offline", "health": w_health,
                    # 心跳断了以后 cpu/mem 等是最后一次采样值（很多是 0）——前端据此显示「无采样」
                    "metrics_age_seconds": _m_age,
                    # 过期判据复用健康态派生（derive_runtime_health，阈值 RUNTIME_STALE_SECONDS
                    # 默认 100s，env 可调）：卡片圆点显示「失联」时指标就不再按实时渲染，
                    # 不再自造第二个新鲜度阈值（架构守护 B2）。
                    "metrics_stale": w_health != "online",
                    "last_seen_at": normalize_event_time(wlast_seen), "last_ip": wip or "",
                    "cpu_percent": wcpu or 0, "memory_percent": wmem or 0,
                    "disk_percent": wdisk or 0, "tmp_percent": wtmp or 0,
                    "bandwidth_percent": wbw or 0,
                    "bandwidth_mbps": wbm or 0,
                    # 「已用 / 总量」的绝对量：只有 spec 解析成功才有分母
                    "cpu_cores": _cores, "memory_total_mb": _mem_total_mb,
                    "memory_used_mb": _mem_used_mb,
                    "spec": wspec or "",
                    "load_avg": wload or "",
                    "owner_name": wowner or "",
                })
        except Exception as _e:
            _note("workers", _e)

        # 补充本机直连设备（credential_id=0 的引擎不在 runtime_credentials 表中）
        try:
            _local_hostname = ""
            try:
                _local_hostname = engine_host()
            except Exception:
                pass
            _local_rts = _rt_dash.dashboard_local_runtimes(_filter_org_id)
            if _local_rts:
                _has_local_worker = any(w.get("device_name") == (_local_hostname or "本机直连") for w in worker_list)
                if not _has_local_worker:
                    _lc_cores = None
                    _lc_mem_total = None
                    try:
                        _lc_cores = _ps.cpu_count() or None
                        _lc_mem_total = int(_ps.virtual_memory().total // (1024 * 1024)) or None
                    except Exception:
                        pass
                    worker_list.append({
                        "id": 0, "name": _local_hostname or "本机直连",
                        "device_name": _local_hostname or "本机直连",
                        "status": "online", "health": "online",
                        "metrics_age_seconds": 0, "metrics_stale": False,
                        "last_seen_at": "", "last_ip": "127.0.0.1",
                        "cpu_percent": _local_cpu, "memory_percent": _local_mem,
                        "disk_percent": _local_disk, "tmp_percent": _local_tmp,
                        "bandwidth_percent": _local_bw_pct,
                        "bandwidth_mbps": _local_bw_mbps,
                        "cpu_cores": _lc_cores, "memory_total_mb": _lc_mem_total,
                        "memory_used_mb": (
                            int(round(_lc_mem_total * float(_local_mem) / 100.0))
                            if (_lc_mem_total and _local_mem) else None),
                        "spec": "",
                        "load_avg": _local_load, "owner_name": "",
                    })
                    worker_total += 1
                    worker_online += 1
                else:
                    # 本机直连设备已在 worker_list 中（hostname 匹配），更新实时指标
                    _g_cores = None
                    _g_mem_total = None
                    try:
                        _g_cores = _ps.cpu_count() or None
                        _g_mem_total = int(_ps.virtual_memory().total // (1024 * 1024)) or None
                    except Exception:
                        pass
                    for w in worker_list:
                        if w.get("device_name") == (_local_hostname or "本机直连"):
                            w["cpu_percent"] = _local_cpu
                            w["memory_percent"] = _local_mem
                            w["disk_percent"] = _local_disk
                            w["tmp_percent"] = _local_tmp
                            w["bandwidth_percent"] = _local_bw_pct
                            w["bandwidth_mbps"] = _local_bw_mbps
                            w["metrics_age_seconds"] = 0
                            w["metrics_stale"] = False
                            # 本机是当前进程自己的机器：核数/内存总量直接用 psutil，
                            # 不依赖凭据行上的 spec（root 安装形态常上报空 spec）。
                            if _g_cores:
                                w["cpu_cores"] = _g_cores
                            if _g_mem_total:
                                w["memory_total_mb"] = _g_mem_total
                                w["memory_used_mb"] = (
                                    int(round(_g_mem_total * float(_local_mem) / 100.0))
                                    if _local_mem else None)
                            w["load_avg"] = _local_load
                            break
        except Exception as _e:
            _note("workers", _e)

        # 查所有 runtime（引擎），关联 worker 信息
        runtimes_online = 0
        runtimes_total = 0
        runtime_by_mode = {"local": 0, "remote": 0, "unknown": 0}
        # 上面三个计数是「runtimes 段整体失败」时的兜底默认值；正常路径在 runtimes
        # 段末尾按已交付的 list 重新派生（Issue #4228：汇总计数与明细同判据）。
        runtime_list = []
        # 查每个 runtime 当前 running 任务数（实时负载）
        _running_counts = {}
        try:
            for row in _rt_dash.dashboard_running_counts(_filter_org_id):
                _running_counts[row[0]] = row[1]
        except Exception as _e:
            _note("runtimes", _e)
        # 查每个引擎已完成任务的平均耗时（秒）
        _avg_durations = {}
        # 引擎探测结果（每 10 分钟 CLI 测试对话）
        _probe_results = get_probe_results()
        try:
            # sqlite strftime / MySQL TIMESTAMPDIFF 的方言回落留在 owner 域
            for row in _rt_dash.dashboard_avg_durations(_filter_org_id):
                _avg_durations[row[0]] = round(row[1] or 0, 1) if row[1] else 0
        except Exception as _e:
            _note("runtimes", _e)
        try:
            for r in _rt_dash.dashboard_runtime_rows(_filter_org_id):
                rid, rname, cid, rstatus, rlast_seen, rprovider, rhealthy, rbusy, rmax, rver, rc_name, rdev, rcred_status, cred_pk, rhost, rprobe_status, rprobe_latency, rprobe_last, rprobe_error, _rt_org_id, rinstalled, rprobe_reason = r
                # 跳过已注销（revoked）凭据绑定的远端引擎（与 Workers 视图一致）。
                # Issue #417：吊销=物理删除凭据行，LEFT JOIN 得 NULL（cred_pk 为 None）
                # 的孤儿 agent_runtimes 行同样跳过——否则已吊销设备在 runtime 表残留显示
                # （凭据行存在但 status 为 NULL 的历史合法行不误伤，与 instances.py 语义一致）。
                if (cid or 0) > 0 and (rcred_status == 'revoked' or cred_pk is None):
                    continue
                # 跳过从未连接或长期失联(>7天)的远端引擎（与 Workers 视图过滤一致）
                if (cid or 0) > 0:
                    if not rlast_seen:
                        continue
                    try:
                        _seen_ts = datetime.fromisoformat(rlast_seen.replace('Z', '+00:00')).timestamp() if rlast_seen else 0
                    except Exception:
                        _seen_ts = 0
                    if _seen_ts and (now_ts - _seen_ts) > 7 * 86400:
                        continue
                # 远端引擎跟随 Worker scope 过滤（与 Workers 视图一致）
                if (cid or 0) > 0 and repo:
                    # 仓库级看板：global + 自己的 user + 该 repo 的 worker
                    pass  # repo 级过滤由前端按需处理，后端不过滤
                elif (cid or 0) > 0:
                    # 全局看板：global scope worker 的引擎才展示给所有用户
                    # user scope worker 的引擎只展示给 owner
                    _cred_scope = ''
                    _cred_owner = ''
                    try:
                        _cr = _rt_dash.dashboard_credential_scope_owner(cid)
                        if _cr:
                            _cred_scope, _cred_owner = _cr[0] or '', _cr[1] or ''
                    except Exception:
                        pass
                    if _cred_scope == 'user' and _cred_owner != _uname:
                        continue
                base_health = derive_runtime_health(rstatus or "offline", rlast_seen, now_ts)
                mode = "remote" if (cid or 0) > 0 else "local"
                # 引擎探测结果：本机用内存（engine_probe），远端用 DB（心跳上报）
                if (cid or 0) == 0:
                    _probe = _probe_results.get(rname or "", {})
                else:
                    _probe = {
                        "status": rprobe_status or "pending",
                        "latency": rprobe_latency or 0,
                        "last_probe": rprobe_last or "",
                        "error": rprobe_error or "",
                        "reason": rprobe_reason or "",
                    }
                # 探活失败 = 引擎跑不了活（#3928 四态 degraded/unavailable），判据单一
                # 来源在 runtime 域；探针自身异常 / 从未探过不判死（不把「没探过」画成离线）。
                try:
                    _probe_blocked = bool(_rt_dash.probe_blocks_backend(
                        rname, _probe.get("status"), _probe.get("error", "")))
                except Exception as _e:
                    _probe_blocked = False
                    log.warning(f"ops/overview probe gate failed for {rname}: {_e}")
                # Issue #4228：本机直连引擎不再无条件在线。汇总计数与明细 status 由
                # 同一判据派生——installed && healthy（engine_health_ok 唯一真源）且探活
                # 未失败；远端另需 status 在线 + 心跳新鲜（已在 engine_health_ok 内判定）。
                _installed = True if rinstalled is None else bool(rinstalled)
                available = (not _probe_blocked) and bool(_rt_dash.engine_health_ok(
                    cid or 0, rstatus, rhealthy, _installed, rlast_seen))
                # running 任务数（实时负载）
                running = _running_counts.get(rid, 0)
                max_conc = rmax or 0
                # 负载态只对可用引擎有意义；不可用引擎的 health 与 status 同口径，否则
                # 明细列会再制造一次「status=offline 但 health=idle/online」的矛盾。
                if not available:
                    health = "offline" if (mode == "local" or base_health == "online") else base_health
                elif running == 0:
                    health = "idle"
                elif running < max_conc:
                    health = "normal"
                elif running < max_conc * 2:
                    health = "busy"
                else:
                    health = "overload"
                # 本机直连引擎的 device_name 用 host_name（区分多台主控机）
                # 远端引擎 device_name = 凭据自定义名 rc.name 唯一来源（Issue #701 收口）：
                # 为空下发空值，前端统一占位「未命名设备」，不回退边端自报 device_name
                if (cid or 0) == 0:
                    _dev_name = rhost or "本机直连"
                else:
                    _dev_name = (rc_name or "").strip()
                from src.domains.runtime.public import to_display as _td
                runtime_list.append({
                    "id": rid, "name": _td(rname or ""), "status": "online" if available else "offline",
                    "health": health, "mode": mode,
                    "provider": rprovider or "", "last_seen_at": normalize_event_time(rlast_seen),
                    "healthy": bool(rhealthy), "busy_slots": rbusy or 0, "max_concurrent": max_conc,
                    "running": running, "avg_duration": _avg_durations.get(rid, 0),
                    "version": rver or "", "device_name": _dev_name,
                    "probe_status": _probe.get("status", "pending"),
                    "probe_latency": _probe.get("latency", 0),
                    "probe_last": _probe.get("last_probe", ""),
                    "probe_error": _probe.get("error", ""),
                    "probe_reason": _probe.get("reason", ""),
                })
                # 引擎健康分（Issue #134 展示增强）
                try:
                    from src.domains.runtime.public import get_health_score
                    _hd = get_health_score(rid)
                    runtime_list[-1]["health_score"] = _hd.get("health_score")
                    runtime_list[-1]["health_consecutive_failures"] = _hd.get("consecutive_failures", 0)
                    runtime_list[-1]["health_heartbeat_alive"] = _hd.get("heartbeat_alive")
                except Exception:
                    runtime_list[-1]["health_score"] = None
        except Exception as _e:
            _note("runtimes", _e)

        # Issue #4228：汇总计数一律由已交付的明细派生（同判据、同数据源），
        # 因此同响应内 online/offline 与 list[].status 不可能再自相矛盾，
        # 且 online + offline == total == len(list) 恒成立。
        runtimes_total = len(runtime_list)
        runtimes_online = sum(1 for _rt in runtime_list if _rt.get("status") == "online")
        for _rt in runtime_list:
            if _rt.get("status") == "online":
                _m = _rt.get("mode") or "unknown"
                runtime_by_mode[_m] = runtime_by_mode.get(_m, 0) + 1

        # --- provider 沙箱容量（Issue #4814 D）---
        # Issue #4888 审查 F1（A9，2026-12-02）：原 sandbox_providers 段对任意登录
        # 用户可见且前端零消费者（Vue 无渲染点），属越权暴露面——按运维视角收窄
        # 移除；容量排障走 admin 管理接口（provider-configs / capacity snapshot）。
        # 拒绝次数走 Prometheus grape_claim_rejected_total{reason="sandbox_capacity"}。

        # --- 今日任务统计（UTC 日期前缀匹配 created_at ISO 时间戳）---
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        today_stats = {"created": 0, "completed": 0, "failed": 0, "blocked": 0}
        try:
            for status, count in _rt_dash.dashboard_today_status_counts(
                    today_prefix, _repo_params, _filter_org_id):
                if status in today_stats:
                    today_stats[status] = count
        except Exception as _e:
            _note("tasks", _e)

    return {
        "timestamp": now_iso,
        "tasks": {
            "status_counts": task_status_counts,
            "issue_stats": issue_stats,
            "in_progress": in_progress,
            "stuck_count": len(stuck_tasks),
            "stuck_tasks": stuck_tasks,
            "failed_tasks": failed_tasks,
            "error_code_counts": error_code_counts,
            "by_source": task_by_source,
            "today": today_stats,
        },
        "runtimes": {
            "total": runtimes_total,
            "online": runtimes_online,
            "offline": runtimes_total - runtimes_online,
            "by_mode": runtime_by_mode,
            "list": runtime_list,
            # Issue #4888 审查 F1：原 sandbox_providers 段已移除（越权暴露面，
            # 前端零消费者）；响应键不再下发，前端无渲染点故零破坏。
        },
        "workers": {
            "total": worker_total,
            "online": worker_online,
            "offline": worker_total - worker_online,
            "list": worker_list,
        },
        # 本次响应里哪些段被降级成 0（查询失败）。前端据此区分「真的没有」
        # 与「没拿到」，不再把失败画成 0。
        "degraded": list(_degraded),
    }


@router.get("/ops/probe-now", operation_id="dashboard_ops_probe_now")
def probe_engines_now(user: dict = Depends(require_org_member)):
    """需登录：组织成员可见。手动触发引擎探测（60s 防抖：窗口内重复请求返回上次结果，不重新探测）。"""
    from src.domains.insight.observability.engine_probe import get_probe_results, _last_probe_time
    import time, threading
    now = time.time()
    last = _last_probe_time if _last_probe_time else 0
    if now - last < 300:
        # 防抖窗口内（5分钟），返回上次结果
        return {"status": "throttled", "wait": int(300 - (now - last)), "results": get_probe_results()}
    # 防抖窗口外：后台线程异步执行探测，立即返回（不阻塞当前请求）
    def _bg_probe():
        try:
            from src.domains.insight.observability.engine_probe import probe_all_now
            probe_all_now()
        except Exception as e:
            import logging
            logging.getLogger("devops-bot").warning(f"bg probe error: {e}")
    threading.Thread(target=_bg_probe, daemon=True).start()
    return {"status": "accepted", "results": get_probe_results()}

@router.get("/ops/error-logs/sources", operation_id="dashboard_ops_error_log_sources")
def get_error_log_sources(user: dict = Depends(require_org_member)):
    """需登录：组织成员可见。返回可用的日志来源列表（主控 + 各 worker）。"""
    import os as _os, glob as _glob2
    from src.kernel.config import LOG_DIR
    from src.kernel.session_manager import db, db_lock

    sources = [{"source": "主控", "id": 0}]
    _worker_dir = _os.path.join(LOG_DIR, "workers")
    for _wf in sorted(_glob2.glob(_os.path.join(_worker_dir, "*.log"))):
        _cred_id = _os.path.splitext(_os.path.basename(_wf))[0]
        _wname = f"worker-{_cred_id}"
        try:
            with db_lock:
                c = db.cursor()
                row = _rt_dash.dashboard_credential_name_device(_cred_id)
                if row:
                    _wname = row[1] or row[0] or _wname
        except Exception:
            pass
        sources.append({"source": _wname, "id": int(_cred_id) if _cred_id.isdigit() else 0})
    return {"sources": sources}

@router.get("/ops/error-logs", operation_id="dashboard_ops_error_logs")
async def get_error_logs(limit: int = 100, level: str = "", repo: str = "", user_id: str = "", source: str = "", user: dict = Depends(require_org_member)):
    """最近错误/警告日志。

    同时读取新旧两个日志文件：
    - data/logs/devops-bot.log（新 JSON 结构化日志）
    - data/devops-bot.log（旧纯文本日志 + 轮转文件）

    参数：
    - limit: 最多返回条数（默认 100）
    - level: 过滤级别 — ""（ERROR+WARNING）/"ERROR"/"WARNING"
    - repo: 仓库名（requiredsa/hello-flask），过滤仅该仓库的日志
    - user_id: 用户 ID，过滤仅该用户的日志

    需登录：组织成员可见。运维诊断数据。
    """
    import os, json as _json, glob as _glob, re as _re
    from src.kernel.config import LOG_DIR

    allowed_levels = {"ERROR", "WARNING"}
    if level and level.upper() in allowed_levels:
        allowed_levels = {level.upper()}

    # repo/user_id 过滤条件
    _repo_filter = ""
    _repo_filter_list = []
    _base = ""
    if repo:
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        _repo_filter_list = repo_key_candidates(_base)
        _repo_filter = _repo_filter_list[0]

    entries = []
    files_read = []

    def _match_repo(entry):
        """检查日志条目是否匹配指定的 repo。
        - 无 repo 过滤条件：全部返回
        - 日志有 repo_key：必须精确匹配（支持跨平台前缀）
        - 日志无 repo_key 但 message 含 owner/repo 格式仓库名：
          匹配当前仓库则展示，含其他仓库则不展示
        - 日志不含任何仓库名：始终展示（系统级日志）"""
        if not _repo_filter_list:
            return True
        entry_repo = entry.get("repo_key", "")
        if entry_repo:
            return entry_repo in _repo_filter_list
        msg = entry.get("message", "")
        repo_short = _base
        if repo_short in msg:
            return True
        # 检查 message 中是否含其他仓库名（owner/repo 格式，排除路径段如 api/v5）
        import re as _re2
        _repo_pattern = _re2.compile(r'\b([a-zA-Z0-9_-]+)/([a-zA-Z0-9_.-]+)\b')
        for m in _repo_pattern.finditer(msg):
            candidate = f"{m.group(1)}/{m.group(2)}"
            if candidate != repo_short and not m.group(1).startswith("api"):
                return False  # 含其他仓库名，不展示
        # 不含任何仓库名，系统级日志，始终展示
        return True

    def _match_user(entry):
        """检查日志条目是否匹配指定的 user_id"""
        if not user_id:
            return True
        entry_uid = str(entry.get("user_id", ""))
        if entry_uid and entry_uid == str(user_id):
            return True
        return False

    def _parse_json_log(filepath):
        """解析 JSON 行格式日志"""
        nonlocal entries
        if not os.path.exists(filepath):
            return
        files_read.append(filepath)
        try:
            with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = _json.loads(line)
                    if entry.get("level", "") in allowed_levels and _match_repo(entry) and _match_user(entry) and not _is_http_noise(entry):
                        entries.append(entry)
                        if len(entries) >= limit:
                            return
                except (_json.JSONDecodeError, ValueError):
                    continue
        except Exception:
            pass

    def _is_http_noise(entry):
        """过滤掉正常行为的 HTTP 请求日志（非真正错误）。
        保留 runtime/worker 凭据失败的 401（运维需感知 worker 掉线）。"""
        msg = entry.get("message", "")
        path = entry.get("path", "")
        status = entry.get("status")
        # 401：非 runtime 的是 token 过期刷新，过滤
        if status == 401 or "status=401" in msg:
            if "/api/runtime/" in path or "/api/runtime/" in msg:
                return False  # runtime 401 保留
            return True
        # 403/404：health 限制、favicon、SPA 路由等，过滤
        if status in (403, 404) or "status=403" in msg or "status=404" in msg:
            return True
        return False

    def _parse_text_log(filepath):
        """解析旧纯文本格式日志（正则提取 level + message）"""
        nonlocal entries
        if not os.path.exists(filepath):
            return
        files_read.append(filepath)
        # 旧格式: "2026-08-26T10:30:00.000Z - ERROR - devops-bot - message..."
        # 或: "ERROR:devops-bot:message"
        _re_json = _re.compile(r'^\s*\{.*\}\s*$')
        _re_text = _re.compile(
            r'(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[.\dZ]*)\s*[-_]\s*'
            r'(ERROR|WARNING|WARN)\s*[-_]\s*'
            r'(\S+)\s*[-_]\s*(.*)',
            _re.IGNORECASE
        )
        _re_simple = _re.compile(r'^(ERROR|WARNING|WARN)[:\s]+(.+)', _re.IGNORECASE)
        try:
            with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                # 跳过 JSON 行（已由 _parse_json_log 处理）
                if _re_json.match(line):
                    try:
                        entry = _json.loads(line)
                        if entry.get("level", "") in allowed_levels and _match_repo(entry) and _match_user(entry) and not _is_http_noise(entry):
                            entries.append(entry)
                            if len(entries) >= limit:
                                return
                    except Exception:
                        pass
                    continue
                # 纯文本格式
                m = _re_text.match(line)
                if m:
                    lvl = m.group(2).upper()
                    if lvl == "WARN":
                        lvl = "WARNING"
                    if lvl in allowed_levels:
                        _e = {"ts": m.group(1), "level": lvl,
                            "component": m.group(3), "request_id": "-",
                            "message": m.group(4)[:500]}
                        if _match_repo(_e) and _match_user(_e) and not _is_http_noise(_e):
                            entries.append(_e)
                            if len(entries) >= limit:
                                return
                    continue
                m2 = _re_simple.match(line)
                if m2:
                    lvl = m2.group(1).upper()
                    if lvl == "WARN":
                        lvl = "WARNING"
                    if lvl in allowed_levels:
                        _e = {"ts": "", "level": lvl, "component": "",
                            "request_id": "-", "message": m2.group(2)[:500]}
                        if _match_repo(_e) and _match_user(_e) and not _is_http_noise(_e):
                            entries.append(_e)
                        if len(entries) >= limit:
                            return
        except Exception:
            pass

    # 1. 新日志（JSON 格式）
    _parse_json_log(os.path.join(LOG_DIR, "devops-bot.log"))

    # 2. 旧日志（纯文本格式）+ 轮转文件
    old_log_dir = os.path.dirname(LOG_DIR)  # data/
    _parse_text_log(os.path.join(old_log_dir, "devops-bot.log"))
    for rotated in sorted(_glob.glob(os.path.join(old_log_dir, "devops-bot.log.*")), reverse=True):
        if len(entries) >= limit:
            break
        _parse_text_log(rotated)

    # 3. Worker 日志（data/logs/workers/*.log，JSON 格式，含 worker_id/worker_name）
    _worker_dir = os.path.join(LOG_DIR, "workers")
    for _wf in sorted(_glob.glob(os.path.join(_worker_dir, "*.log")), reverse=True):
        if len(entries) >= limit:
            break
        _parse_json_log(_wf)

    # 给主控日志加 source="主控"，worker 日志已有 worker_name
    for e in entries:
        if "source" not in e:
            e["source"] = e.get("worker_name") or "主控"

    # source 过滤
    if source:
        entries = [e for e in entries if e.get("source") == source or (source == "主控" and (e.get("source") == "主控"))]

    return {"entries": entries, "files": files_read, "count": len(entries)}

@router.get("/ops/timeline", operation_id="dashboard_ops_timeline")
async def get_ops_timeline(repo: str = "", user: dict = Depends(require_org_member)):
    """任务时序图数据：按 issue 分组的事件链（参考 admin RepoService.timeline）。

    需登录：组织成员可见。运维只读数据。
    返回 {repoKey, issues: [{issueId, title, eventCount, firstAt, lastAt, events: [...]}]}
    """
    if _ops_mock_enabled():
        return _mock_ops_timeline(repo)
    import json as _json

    repo_key = ""
    _repo_keys = []
    if repo:
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        _repo_keys = repo_key_candidates(_base)
        repo_key = _repo_keys[0]

    # 该端点只读 runtime 归属表（events / agent_tasks / agent_runtimes）：三张表都归
    # runtime 域，取数一律走 runtime public 聚合原语（单库与三库独立拓扑同源）。
    from src.domains.runtime import public as runtime_public
    from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES

    _COLS_A = ("seq, event_type, issue_id, title, actor, agent_type, skill, status, "
               "duration, created_at, payload, repo_key")
    # 时间线留痕（重派/停滞/阻塞）不是执行事件（system_trace_events.SYSTEM_TRACE_EVENT_TYPES）：
    # 不携带任务、终态由原事件收敛，出现在时序图/事件表/时长聚里都会扭曲口径，
    # 在取数处一次排除，让表格、时序图、失败/时长聚合共用同一份事件集。
    _trace_ph = ",".join("?" * len(SYSTEM_TRACE_EVENT_TYPES))
    _no_trace = f"event_type NOT IN ({_trace_ph})"
    if _repo_keys:
        _where_A = ("repo_key IN (" + ",".join("?" * len(_repo_keys)) +
                    f") AND issue_id IS NOT NULL AND issue_id <> '' AND {_no_trace}")
        _params_A = tuple(_repo_keys) + tuple(SYSTEM_TRACE_EVENT_TYPES)
    else:
        _where_A = f"issue_id IS NOT NULL AND issue_id <> '' AND {_no_trace}"
        _params_A = tuple(SYSTEM_TRACE_EVENT_TYPES)
    rows = runtime_public.query_events_any(_COLS_A, _where_A, _params_A, "created_at")

    # (issue_id, event_seq) → (task_id, runtime_id) 映射（原语内部承载 agent_tasks 查询）
    task_map = {}
    runtime_map = {}
    for row in runtime_public.task_event_map():
        task_map[(row[0], row[1])] = row[2]
        runtime_map[(row[0], row[1])] = row[3] or 0

    # runtime_id → 引擎实例名映射（type-device_name 格式）
    from src.domains.runtime.public import instance_name as _inst_name
    _local_hostname = ""
    try:
        _local_hostname = engine_host()
    except Exception:
        pass
    rt_name_map = {}
    for r in runtime_public.runtime_device_map():
        _rid, _name, _cid, _dev, _host = r
        # 本机引擎（cid=0）：优先用 host_name，其次用本机 hostname
        if (_cid or 0) == 0:
            _dev = _host or _local_hostname or ""
        rt_name_map[_rid] = _inst_name(_name, _dev, _cid)

    # 按 issue_id 分组（同时记录每个 issue 的 repo_key）
    group = {}
    issue_repo = {}
    for row in rows:
        seq, event_type, issue_id, title, actor, agent_type, skill, status, duration, created_at, payload, ev_repo_key = row
        if issue_id not in group:
            group[issue_id] = []
            if ev_repo_key:
                issue_repo[issue_id] = ev_repo_key
        _rt_id = runtime_map.get((issue_id, seq), 0)
        group[issue_id].append({
            "seq": seq, "eventType": event_type, "agentType": agent_type or "",
            "skill": skill or "", "status": status or "",
            "duration": duration or 0, "createdAt": normalize_event_time(created_at),
            "actor": actor or "", "title": title or "",
            "taskId": task_map.get((issue_id, seq), ""),
            "engine": rt_name_map.get(_rt_id, "") if _rt_id else "",
            "_payload": payload or "",
        })

    issues = []
    for issue_id, evs in group.items():
        # 从 payload 提取 issue 标题
        issue_title = ""
        for ev in evs:
            if ev["_payload"]:
                try:
                    attrs = _json.loads(ev["_payload"])
                    oa = attrs.get("object_attributes", {})
                    issue_title = oa.get("title", "")
                    if issue_title:
                        break
                except Exception:
                    pass
        # 清理 _payload 字段
        for ev in evs:
            del ev["_payload"]
        issues.append({
            "issueId": issue_id, "title": issue_title,
            "repoKey": issue_repo.get(issue_id, repo_key),
            "eventCount": len(evs),
            "firstAt": evs[0]["createdAt"] if evs else "",
            "lastAt": evs[-1]["createdAt"] if evs else "",
            "events": evs,
        })

    return {"repoKey": repo_key, "issues": issues}

_A2A_PROBE_CACHE: dict = {"ts": 0.0, "payload": None}


@router.get("/ops/a2a-health", operation_id="dashboard_ops_a2a_health")
async def get_a2a_health(user: dict = Depends(require_org_member)):
    """A2A 健康检查：server_base_url 可达性 + 最近 A2A 调用记录。

    需登录：组织成员可见。运维诊断数据。

    探测是「经 server_base_url 打自己」的外网 HTTP，同步 requests 放在 async 函数里会把
    事件循环阻塞到超时（实测 5s：期间该进程所有请求排队，页面表现为断断续续）。这里改为
    线程池执行 + 2s 超时 + 30s 结果缓存——驾驶舱轮询不再拖慢整进程。
    """
    import asyncio as _asyncio
    import time as _time
    import requests as _requests
    from src.domains.mgmt.public import get_server_base_url  # 跨域走 owner public

    base_url = get_server_base_url()

    _cached = _A2A_PROBE_CACHE.get("payload")
    if _cached and (_time.time() - _A2A_PROBE_CACHE.get("ts", 0.0)) < 30:
        return _cached

    result = {
        "server_base_url": base_url,
        "reachable": False,
        "health_status": None,
        "latency_ms": None,
        "error": None,
        "recent_a2a": [],
    }

    # 检查可达性（线程池 + 短超时，别把事件循环卡住）
    try:
        def _probe():
            return _requests.get(base_url.rstrip("/") + "/health", timeout=2)

        t0 = _time.time()
        r = await _asyncio.to_thread(_probe)
        result["latency_ms"] = round((_time.time() - t0) * 1000)
        result["reachable"] = r.status_code == 200
        result["health_status"] = r.status_code
    except Exception as e:
        result["error"] = str(e)[:200]

    # 最近 A2A 调用记录（从 events 表查 agent_type=A2A 的最近记录）
    try:
        from src.domains.runtime import public as runtime_public

        _COLS_B = "seq, event_type, repo_key, issue_id, status, created_at, payload"
        _where_B = "(event_type LIKE ? OR event_type LIKE ?)"
        _params_B = ("%a2a%", "%A2A%")
        _rows_B = runtime_public.query_events_any(
            _COLS_B, _where_B, _params_B, "created_at DESC", 10)
        for row in _rows_B:
            result["recent_a2a"].append({
                "seq": row[0], "event_type": row[1] or "", "repo_key": row[2] or "",
                "issue_id": row[3] or "", "status": row[4] or "",
                "created_at": normalize_event_time(row[5]),
            })
    except Exception:
        pass

    _A2A_PROBE_CACHE["ts"] = _time.time()
    _A2A_PROBE_CACHE["payload"] = result
    return result

def _check_host_status(owner: str, repo: str, repo_key: str,
                       webhook_state: str = None) -> str:
    """方案 X（F-2 落地）：纯本地判定托管状态，零 GitCode API 调用。

    - webhook 检测：读本地 managed_repos.webhook_id，>0 即视为存在；Issue #4241 起
      再按「落盘注册地址 vs 当前权威 webhook_url 前缀」判三态，地址漂移输出
      webhook_stale（同样零远程比对 URL，只比本地落盘事实，杜绝 429）。
    - bot 检测：读本地已落库的 host_status；仅当原值为 bot_missing/partial 且 bot 实际应存在时
      维持原值（不额外远程查权限，避免限流）。
    - Issue #2126: partial 超过 30 分钟仍在复查时按诊断步骤重新判定——bot 相关步骤收敛为 bot_missing，
      仅 webhook 相关步骤且 webhook 已存在才收敛为完整；空/未知时间不做回收（视为未知）。
    - 不调用任何远程 API，避免 429；真实"webhook 被手动删除"的漏报由 repair-host 手动确认兜底。
    - `webhook_state` 由调用方传入时复用（同一请求只读一次三态，QA Notice）；None 时自行读取。
    """
    from src.kernel.config import log as _log
    try:
        from src.domains.mgmt.public import get_host_detail, set_host_status, _get_managed_webhook_id
        webhook_id = _get_managed_webhook_id(repo_key)
        detail = get_host_detail(repo_key)
        cur = detail.get("status", "")
        # Issue #6677：推送凭据失效/无权限是本请求无法自动收敛的实测结论，
        # 只能由重新绑定或下一次成功使用清除（此处保留，不得被"正常"分支冲掉）。
        if cur in ("credential_expired", "credential_denied"):
            return cur
        if not webhook_id:
            # webhook 从未建立 → webhook_missing
            if cur != "webhook_missing":
                set_host_status(repo_key, "webhook_missing", "create_webhook",
                                detail.get("error") or "webhook 未创建")
            return "webhook_missing"
        # webhook 存在：
        # Issue #4241：地址漂移三态——落盘注册地址与当前权威 webhook_url 前缀不一致
        # → webhook_stale（前端显示「需修复托管」，复用 repair-host 回写后自愈）。
        # 仅在本状态无更具体的失败诊断（partial/bot_missing）时接管，避免覆盖 #2126 诊断。
        if cur not in ("partial", "bot_missing"):
            _ws = webhook_state
            if _ws is None:
                from src.domains.mgmt.public import webhook_state as _webhook_state
                _ws = _webhook_state(repo_key)
            if _ws == "stale":
                if cur != "webhook_stale":
                    _log.info(f"Dashboard: webhook address drifted for {repo_key}")
                    set_host_status(repo_key, "webhook_stale", "configure_webhook_url",
                                    "webhook 地址已漂移（与实际注册地址不一致），需修复托管")
                return "webhook_stale"
        if cur == "partial":
            if _host_partial_stale(detail.get("updated_at", "")):
                step = detail.get("step", "") or ""
                kind = _host_partial_step_kind(step)
                if kind == "webhook":
                    # 失败步骤仅涉及 webhook，且 webhook 已存在 → 可判定收尾成功
                    _log.info(f"Dashboard: recover stale partial hosting for {repo_key} (step={step})")
                    set_host_status(repo_key, "")
                    return ""
                if kind == "token":
                    # 用户 token 缺失需重新登录，不可自动判定完整，保留诊断供修复
                    _log.info(f"Dashboard: stale partial needs user token for {repo_key} (step={step})")
                    return cur
                # bot 相关步骤（含未知/github_host/host_setup）webhook 存在不代表 bot 已加入
                # → 收敛为 bot_missing，保留诊断供修复，避免误报完整
                _log.info(f"Dashboard: stale partial -> bot_missing for {repo_key} (step={step or 'unknown'})")
                set_host_status(repo_key, "bot_missing", step or "verify_bot",
                                detail.get("error") or "bot 未确认加入")
                return "bot_missing"
            # 刚失败不久的部分完成，保留原状态与诊断（不远程复查）
            return cur
        if cur == "bot_missing":
            # bot 缺失是托管时落库的明确标记，保留（不远程复查）
            return cur
        # 正常（含曾误标 webhook_missing → 现在 webhook_id>0 存在 → 清掉误报）
        if cur != "":
            set_host_status(repo_key, "")
        return ""
    except Exception as e:
        _log.warning(f"Dashboard: host status check failed: {e}")
        return ""


@router.get("/{owner}/{repo}", operation_id="dashboard_repo", summary="Repository dashboard", description="Repository-scoped dashboard panel data for the current user.")
def get_dashboard(owner: str, repo: str, user: dict = Depends(require_org_member)):
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(f"{owner}/{repo}")

    # 权限校验：用户必须有权访问该仓库
    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key)

    # 跨平台 repo_key 候选：DB 中可能是 gitcode: 或 github: 前缀
    _owner_repo = f"{owner}/{repo}"
    _repo_keys = repo_key_candidates(_owner_repo)
    _rk_placeholders = ",".join("?" * len(_repo_keys))

    # events / agent_tasks / agent_runtimes / devops_agent_session 都归 runtime 域，
    # 取数统一走 runtime public 聚合原语（单库与三库独立拓扑同源，无需本地 SQL 兜底）。
    from src.domains.runtime import public as runtime_public

    recent_events = []
    try:
        _rows_d1 = runtime_public.query_events_any(
            "seq, event_type, agent_type, title, summary, status, created_at",
            f"repo_key IN ({_rk_placeholders})", tuple(_repo_keys), "seq DESC", 5)
        recent_events = [
            {"seq": r[0], "event_type": r[1], "agent_type": r[2] or "", "title": r[3] or r[1],
             "summary": r[4] or r[3] or r[1], "status": r[5], "created_at": normalize_event_time(r[6])}
            for r in _rows_d1
        ]
    except Exception:
        pass

    agent_sessions = []
    try:
        agent_sessions = []
        for r in runtime_public.agent_sessions_with_runtime(_repo_keys):
            _backend = r[1] or ""
            # 凭据已吊销的引擎视为不可用（revoke 后旧行保留但实际无法执行）：
            # 本机直连（rc.status=''，无凭据行）与 active 正常显示，revoked 置空走前端红字
            if _backend and r[5] not in ("", "active"):
                _backend = ""
            agent_sessions.append({
                "agent_type": r[0], "backend": _backend, "status": r[2], "last_active_at": normalize_event_time(r[3]),
                "enable": bool(r[4]) if r[4] is not None else True})
    except Exception:
        pass

    # 每个 Agent 的最近 2 个事件（供 Dashboard Agent 卡片展示，替代假数据）
    agent_recent_events = {}
    try:
        for atype in ["vod", "issue", "coding", "qa", "sre"]:
            _rows_C = runtime_public.query_events_any(
                "seq, event_type, agent_type, title, summary, status, created_at",
                f"repo_key IN ({_rk_placeholders}) AND agent_type=?",
                tuple(_repo_keys) + (atype,), "seq DESC", 2)
            agent_recent_events[atype] = [
                {"seq": r[0], "event_type": r[1], "agent_type": r[2] or "", "title": r[3] or r[1],
                 "summary": r[4] or r[3] or r[1], "status": r[5], "created_at": normalize_event_time(r[6])}
                for r in _rows_C
            ]
    except Exception:
        pass

    agent_types_present = {a["agent_type"] for a in agent_sessions}
    all_types = ["vod", "issue", "coding", "qa", "sre"]
    for atype in all_types:
        if atype not in agent_types_present:
            from src.api.session_store import get_agent_type_enable
            agent_sessions.append({
                "agent_type": atype,
                "backend": "",  # 无绑定/未建会话：不写硬编码默认（engine-selection-design.md v2）
                "status": "",
                "last_active_at": "",
                "enable": bool(get_agent_type_enable(atype)),
            })

    # 计算每个 Agent 的事件统计
    agent_event_counts = {}
    for ev in recent_events:
        at = ev["agent_type"]
        if at:
            agent_event_counts[at] = agent_event_counts.get(at, 0) + 1

    for atype in all_types:
        if atype not in agent_event_counts:
            agent_event_counts[atype] = 0

    # 获取用户角色
    role = "Member"
    try:
        repos = _mgmt_dash.managed_repos_for_user(user["id"])
        for r in repos:
            if r["repo_owner"] == owner and r["repo_name"] == repo:
                role = "Maintainer" if r.get("is_admin") else "Member"
                break
    except Exception:
        pass

    event_counts = {"pending": 0, "running": 0, "completed": 0, "failed": 0}
    for ev in recent_events:
        s = ev["status"]
        if s in event_counts:
            event_counts[s] += 1

    # dev_scene 已退役，始终为空（前端自动选第一个场景展示）
    dev_scene = ""

    scenes = []
    scene_nodes = []
    # 查 DB 中实际使用的 repo_key（可能是 github: 前缀）
    _actual_repo_key = repo_key
    try:
        from src.kernel.domain_read import mgmt_lib
        _mg = mgmt_lib()
        _hit = _mg.find_repo_key_in(list(_repo_keys)) if _mg is not None else None
        if _hit is not None:
            _actual_repo_key = _hit
        else:
            # managed_repos 归 mgmt 域：lib 不可用时走该域原语（单库回落进程库）
            _hit_key = _mgmt_dash.repo_key_in_candidates(_repo_keys)
            if _hit_key:
                _actual_repo_key = _hit_key
    except Exception:
        pass
    try:
        from src.api.pipeline_config import get_scenes, get_pipeline_config
        scenes = get_scenes(repo_key=_actual_repo_key)
        # dev_scene 必须在可见场景列表中才加载，否则自动选中第一个标准场景
        # PR 订阅场景不作为 Dashboard 默认选中
        scene_ids = {s["id"] for s in scenes}
        if scenes:
            if not dev_scene or dev_scene not in scene_ids:
                dev_scene = scenes[0]["id"]
            cfg = get_pipeline_config(dev_scene, repo_key=_actual_repo_key)
            if cfg:
                scene_nodes = cfg.get("nodes", [])
        else:
            dev_scene = ""
    except Exception as e:
        log.warning(f"Dashboard: scene load failed: {e}")

    # 为每个 agent 附带场景信息（skill / enabled_in_scene / engine_runtime_ids）
    # engine_runtime_ids 只从场景 node 读取（为空 = 全广播/兜底）
    scene_by_agent = {n.get("tag") or n.get("id", ""): n for n in scene_nodes}
    # Issue #980：显示名解析统一走共用 skill_display 层（skill_id 优先 →
    # (scope, skill_name) → user/repo 上下文 → official 兜底），三档同名技能
    # 不再被 official 映射一律覆盖成官方名。
    from src.api.skill_display import build_skill_display_map, resolve_node_skill_display
    _uid_ctx = user.get("id", "")
    # 与派发侧 resolve_skill_id 同口径：dashboard 展示场景节点时不含个人档（allow_user=False）。
    skill_display_map = build_skill_display_map(repo_key=repo_key, user_id=_uid_ctx,
                                                allow_user=False)
    for ag in agent_sessions:
        at = ag.get("agent_type", "")
        node = scene_by_agent.get(at)
        if node:
            _sk = node.get("skill", "")
            ag["skill"] = _sk
            if _sk:
                _sid = node.get("skill_id") or 0
                ag["skill_display_name"] = resolve_node_skill_display(
                    _sk, _sid, skill_display_map, repo_key=repo_key, user_id=_uid_ctx,
                    allow_user=False)
            else:
                ag["skill_display_name"] = ""
            ag["enabled_in_scene"] = node.get("enabled", True)
            ag["engine_runtime_ids"] = node.get("engine_runtime_ids", []) or []
        else:
            ag["skill"] = ""
            ag["skill_display_name"] = ""
            ag["enabled_in_scene"] = False
            ag["engine_runtime_ids"] = []

    # 获取已注册引擎列表（供前端 engine 下拉）
    # 按 agent_type 标签过滤：只返回 tags 包含该 agent_type 或 "all" 的引擎
    # 返回全部引擎（含 offline/about_to_gc），前端通过状态徽章区分
    # 组织隔离：非个人组织只返回 org_id 匹配的引擎
    from src.domains.mgmt.public import is_org_personal
    _org_id = user.get("org_id", 0)
    _is_personal_org = is_org_personal(_org_id) if _org_id else True
    _filter_org_id = 0 if _is_personal_org else _org_id
    agent_engines = {}
    try:
        from src.domains.runtime.public import query_engines
        from src.domains.runtime.public import instance_name, to_display
        from src.domains.runtime.engine.instances import page_type_of_instance
        _uname = user.get("username") or ""

        # Issue #1310（对齐 origin/weekly-10 dashboard.py）：凭据名缓存，供前端引擎下拉展示
        # 「引擎名（凭据名）」。缺这两个字段时前端 engineDisplayName() 会退化成
        # 「opencode-cred0（未命名设备）」——即场景弹窗里显示设备原始名的问题。
        _cred_name_cache = {}

        def _cred_name(_cid):
            if not _cid:
                return ""
            if _cid in _cred_name_cache:
                return _cred_name_cache[_cid]
            _n = ""
            try:
                _cr = runtime_public.credential_brief(_cid)
                _n = (_cr[0] or "") if _cr else ""
            except Exception:
                _n = ""
            _cred_name_cache[_cid] = _n
            return _n
        for atype in all_types:
            # Issue #3396：SRE 不再有「只查 user+repo」的特例。原
            # sre-repo-worker-relax §1.3 把 global 池挡在候选之外（UID 时代 SRE 执行部署/
            # 运维命令，广播责任边界不清）；#3396 已删除调度侧 `_sre_no_broadcast` 并放行
            # global 池，若候选列表仍按旧口径过滤，会出现「调度允许但界面选不到引擎」——
            # 用户实测「选择引擎-SRE 没有引擎列表」即此。现与其它角色同口径查四档。
            engines = (query_engines(repo_key, "global", agent_type=atype)
                       + query_engines(repo_key, "user", agent_type=atype, username=_uname)
                       + query_engines(repo_key, "repo", agent_type=atype)
                       + query_engines(repo_key, "local", agent_type=atype, username=_uname))
            _scope_labels = {"global": "全局", "user": "个人", "repo": "仓库", "local": "本机"}
            from src.domains.runtime.public import derive_runtime_health, derive_local_runtime_health
            import time as _time
            _now = _time.time()
            _seen_ids = set()
            _deduped = []
            for e in engines:
                _rid = e["runtime_id"]
                if _rid in _seen_ids:
                    continue
                _seen_ids.add(_rid)
                _deduped.append(e)
            # 组织隔离过滤（Issue #2265 / org_id 归一）：公共引擎（NULL/0/'0'/'' 归一后
            # 为 ''）是平台共享资源；只隔离确实属于其它组织的引擎。
            from src.kernel.org_scope import filter_engines_by_org
            _deduped = filter_engines_by_org(_deduped, _filter_org_id, viewer=_uname)
            agent_engines[atype] = [{"id": e["runtime_id"],
                                     # Issue #1208：本机直连无凭据 device_name，展示名用 host_name 兜底（与设置页同口径）
                                     "name": instance_name(e["name"],
                                                          (e.get("device_name") or "")
                                                          or ((e.get("host_name") or _local_hostname()) if (e.get("credential_id") or 0) == 0 else ""),
                                                          e.get("credential_id", 0)),
                                     "name": instance_name(e["name"], e.get("device_name", ""), e.get("credential_id", 0)),
                                     # Issue #1310（对齐 origin/weekly-10）：前端 engineDisplayName() 依赖
                                     # engine_name（引擎类型名）+ worker_name（凭据名；本机直连回退 host_name）。
                                     # 缺这两个字段时前端退化为「instance_name（未命名设备）」。
                                     "engine_name": to_display(e.get("name", "")),
                                     "worker_name": ((e.get("host_name") or "") if (e.get("credential_id") or 0) == 0
                                                     else _cred_name(e.get("credential_id") or 0)),
                                     "engine_uid": e.get("engine_uid") or "",
                                     "engine_type": e.get("name") or "",
                                     # [B6 尾/C08-A2] page_type=实例名→页面类型单源派生
                                     # （dashboard 弹窗 availTypes/autopilot 类型归并读此字段，前端零引擎名判定）
                                     "page_type": page_type_of_instance(e.get("name") or ""),
                                     "role_tags": _parse_role_tags(e.get("role_tags_raw") or ""),
                                     "device": e.get("device_name", ""), "cred_name": e.get("owner_name", ""),
                                     # Issue #592（对齐 origin/weekly-10 dashboard.py）：本机直连（credential_id=0）
                                     # 不参与 worker 15s 心跳，last_seen_at 仅由 10min 本机探活循环刷新——
                                     # 统一走 derive_runtime_health 会把探活间隔内的本机引擎误判 recently_lost
                                     # （场景引擎弹窗/详情页「全显失联」的根因）。本机按 installed+healthy 派生。
                                     "status": (derive_local_runtime_health(bool(e.get("installed")), bool(e.get("healthy")))
                                                if (e.get("credential_id") or 0) == 0
                                                else derive_runtime_health(e["status"], e.get("last_seen_at"), _now)),
                                     "tags": e.get("tags", []),
                                     "scene_tags": e.get("scene_tags", ["default"]),
                                     "scope": e.get("scope", "global"),
                                     "scope_label": _scope_labels.get(e.get("scope", "global"), ""),
                                     "alias": e.get("alias", ""),
                                     # [沙箱迁移 i7] 云引擎四段名 provider 段可辨接入；普通引擎为空
                                     "sandbox_provider": ((e.get("name") or "").split(":")[2]
                                                          if (e.get("name") or "").count(":") >= 3 else "")}
                                    for e in _deduped]
    except Exception as e:
        log.warning(f"dashboard agent_engines failed: {e}")

    # 真实指标统计（替代假数据）
    metrics = {"total_events": len(recent_events), "active_agents": 0,
               "pending_events": event_counts["pending"], "failed_events": event_counts["failed"],
               "auto_resolution": 0.0, "events_week": 0, "avg_response": 0}
    try:
        # Events/Week: 最近 7 天事件数
        # N1c 修复：原 datetime('now', '-7 days') 是 SQLite 私有函数变体（MySQL
        # 1064），改应用层预计算 cutoff + 标准参数化 SQL，双方言一致。
        import time as _time
        _week_cutoff = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime(_time.time() - 7 * 86400))
        # 5 条标量 SQL 收敛成 runtime 域一个聚合原语（events 归 runtime）
        _ev = runtime_public.event_dashboard_metrics(_repo_keys, _week_cutoff)
        # total_issues: 统计不同 issue_id 的数量（去重）
        metrics["total_issues"] = _ev["total_issues"]
        # Auto-Resolution: completed / (completed + failed)
        completed = _ev["completed"]
        failed = _ev["failed"]
        total_done = completed + failed
        metrics["auto_resolution"] = round(completed / total_done * 100, 1) if total_done > 0 else 0.0
        metrics["events_week"] = _ev["events_week"]
        # Avg Response: 已完成事件的平均 duration（秒）
        avg_dur = _ev["avg_duration"]
        metrics["avg_response"] = round(avg_dur, 1) if avg_dur else 0
    except Exception:
        pass

    metrics["active_agents"] = sum(1 for a in agent_sessions if a["status"] == "running")

    # 方案 F-2：实时复查托管状态（bot 是否维护者 + webhook 是否存在），更新 host_status
    # Issue #4241：webhook 三态本请求只读一次——既作为 _check_host_status 的漂移判据，
    # 也透出给前端替换「Webhook 正常」静态标签（stale 时不能再显示正常）。
    _webhook_state_value = None
    try:
        from src.domains.mgmt.public import webhook_state as _webhook_state_read
        _webhook_state_value = _webhook_state_read(_actual_repo_key)
    except Exception:
        _webhook_state_value = None
    host_status = _check_host_status(owner, repo, _actual_repo_key,
                                     webhook_state=_webhook_state_value)
    if _webhook_state_value is None:
        _webhook_state_value = ""
    # Issue #2126: 同步透出失败步骤/原因与结构化缺失项
    try:
        from src.domains.mgmt.public import get_host_detail
        _host_detail = get_host_detail(_actual_repo_key)
        _host_missing = _host_missing_items(host_status, _host_detail.get("step", ""))
    except Exception as _e:  # 降级：缺详情时只回原始诊断，但必须留痕（CS3-01）
        log.warning(f"dashboard: host detail unavailable ({_actual_repo_key}): {_e}")
        _host_detail = {"step": "", "error": "", "updated_at": ""}
        _host_missing = _host_missing_items(host_status)
    # Issue #6677：推送凭据健康投影（读库，零上游调用；失败按未知）
    try:
        from src.domains.mgmt.public import push_credential_health_any
        _push_health = push_credential_health_any(_actual_repo_key)
    except Exception as _e:  # 降级：按未知，但必须留痕（CS3-01）
        log.warning(f"dashboard: push credential health unavailable ({_actual_repo_key}): {_e}")
        _push_health = {}

    # 读取当前场景的高级选项（工作分支 + 自定义 key:value）
    advanced_options = {}
    try:
        if dev_scene:
            # devops_pipeline_scene 归 mgmt 域：读走该域原语，JSON 解析留在这里
            _adv_raw = _mgmt_dash.pipeline_scene_advanced_options(dev_scene, _repo_keys)
            if _adv_raw:
                import json as _json
                advanced_options = _json.loads(_adv_raw)
    except Exception:
        pass

    return {
        "repo": _actual_repo_key,
        "role": role,
        "dev_scene": dev_scene,
        "advanced_options": advanced_options,
        "_scenes": scenes,
        "metrics": metrics,
        "agents": agent_sessions,
        "agent_engines": agent_engines,
        "scene_nodes": scene_nodes,
        "host_status": host_status,
        # Issue #6677：推送凭据健康与到期登记/最近校验（只读投影，零上游调用）
        "push_credential_health": _push_health.get("push_credential_health") or "",
        "expires_at": _push_health.get("expires_at") or "",
        "checked_at": _push_health.get("checked_at") or "",
        # Issue #4241: ok / stale / absent / unknown（前端据此渲染「Webhook 正常/需修复」标签）
        "webhook_state": _webhook_state_value,
        # Issue #3354: 透出失败步骤与可读原因，供前端「托管失败，点击重试」展示
        "host_step": _host_detail.get("step", ""),
        "host_error": _host_detail.get("error", ""),
    }

import re

from src.kernel.repo_key import repo_key_candidates


_HOST_PARTIAL_TIMEOUT_SECONDS = 1800  # Issue #2126: 长期 partial 超时回收阈值（30 分钟）
_HOST_PARTIAL_WEBHOOK_STEPS = {"create_webhook", "configure_webhook_url"}
_HOST_PARTIAL_TOKEN_STEPS = {"user_token"}


# ==== 前置特性补齐（arch 线缺失、weekly-mys 已有）====

def _host_partial_stale(updated_at: str, timeout: int = _HOST_PARTIAL_TIMEOUT_SECONDS) -> bool:
    """判断 partial 记录是否已超过回收阈值（同一存储时间口径字符串比较）。"""
    if not updated_at:
        # Issue #2126: 存量数据/未知时间不得视为超时（Spec：空值视为未知，不做自动回收）
        return False
    try:
        from src.api.time_utils import db_now_str
        return str(updated_at) <= db_now_str(-timeout)
    except Exception:
        return False


def _host_partial_step_kind(step: str) -> str:
    """把 partial 诊断步骤归类为 webhook / token / bot（未知步骤按 bot 保守处理）。"""
    if step in _HOST_PARTIAL_WEBHOOK_STEPS:
        return "webhook"
    if step in _HOST_PARTIAL_TOKEN_STEPS:
        return "token"
    return "bot"


def _host_missing_items(status: str, step: str = "") -> list[str]:
    """把托管状态映射为结构化缺失项（bot / webhook / token），供前端直接渲染。"""
    if status == "bot_missing":
        return ["bot"]
    if status == "webhook_missing":
        return ["webhook"]
    if status == "partial":
        kind = _host_partial_step_kind(step)
        if kind == "webhook":
            return ["webhook"]
        if kind == "token":
            return ["token"]
        return ["bot"]
    return []
