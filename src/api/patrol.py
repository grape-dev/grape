"""A2A 链路巡检器（拉模型兜底；Phase 1 只读检测 + Phase 2 补偿执行者见 patrol_compensate.py）。

docs/weekly-09/a2a-chain-patrol-design.md / -requirements.md 为本模块的权威规格：
- 三层判定 L1→L2→L3（D11）：L1 事件表全状态反查、L2 下游关联任务（任意状态）、
  L3 才是等待窗（confirm 窗，meta patrol:confirm_minutes，默认 10 分钟）。
- 僵尸证据化（D12）：running 两档（stream_ended=1 确定性 / 2h 无信号低置信）；
  queued 确定性归类——引擎健康分形态（远端 credential_id>0 看
  status=online+last_seen_at 新鲜；本机 cid=0 看 installed+healthy，
  无心跳语义，engine_select.py:103-118 同款规则）。
- 停摆链（D13）：非独立扫描，由断链结果按 issue 聚合派生。
- 判定范围跟随链路模式（D17）：PR 订阅链（issue_id `#pr_` 前缀）被 a2a 端点
  设计性拦截（events.py:1240），本无交棒语义，排除出断链候选。
- 终态化唯一通道（D18）：本模块零 `UPDATE ... SET status` 写路径，
  终态化只属 scheduler 的 PENDING_SELF_REPORT_TIMEOUT 通道。
- 集群选主（D3）：meta 谓词 UPDATE 原子抢占（rowcount=1 才是主），
  仿 event_store.py:189 的 event_active_guard 抢占模式。
- 本 Phase 只读：仅 INSERT grape_t_patrol_findings（唯一约束去重），不改既有表。
"""

from __future__ import annotations

import asyncio

import json

import os

import re

import threading

import time

from datetime import datetime, timedelta, timezone

from typing import Any

from src.kernel.config import CONFIG_DIR, log
from src.kernel.issue_ident import (
    native_issue_number, is_actionable_issue_number,
)  # Issue #3055

from src.kernel.session_manager import db, db_lock
from src.api.pipeline_constants import (
    DEFAULT_CONFIRM_MINUTES,
    PAUSED_ISSUE_STATUSES,
    PIPELINE_SEGMENT_EVENT_TYPES,
    TARGET_SOURCE_LEGACY_TEXT,
    TARGET_SOURCE_NOT_HANDOFF,
    TARGET_SOURCE_PIPELINE,
    TARGET_SOURCE_TERMINAL,
    TARGET_SOURCE_TEXT,
    TARGET_SOURCE_UNKNOWN,
    TERMINAL_ISSUE_STAGES,
    TERMINAL_TASK_STATUSES,
)

# ====== 配置面（决策变更 2026-11-02 负责人拍板）：全部走 configs/patrol-config.json
# （example 入库、正式文件 gitignored，缺省即全默认=能力全开），不再读任何 env。
# 运行期紧急控制走 meta 键（每周期重读，无需重启）：
#   patrol:compensate_enabled   —— 补偿总开关（一键全关）
#   patrol:compensate_blocklist —— 补偿黑名单（逗号分隔 repo_key；*=全拦）
# 坏值一律回落默认+告警（fail-fast 不静默，对齐 GateHandler 对 meta 非法值的口径）。======
PATROL_CONFIG_PATH = os.path.join(CONFIG_DIR, "patrol-config.json")

_DEFAULTS = {
    "interval_seconds": 300,     # 巡检周期（D9 决策：默认 5min）
    "confirm_minutes": 10,       # 断链确认窗（D4 决策：默认 10min）
    "lookback_mode": "runtime",   # D17 两档 LOOKBACK：audit=存量核对（全历史）/runtime=常规（7 天窗）
    "compensate_enabled": True,  # 补偿默认开（决策变更：能力默认生效，紧急关走 meta）
    "handoff_notify_webhook": "",  # 交接异常通知 webhook（空=只落库不推送；飞书自定义机器人地址）
}

_INT_KEYS = ("interval_seconds", "confirm_minutes")

def _load_patrol_config(path: str = "") -> dict:
    """读 configs/patrol-config.json：缺省/坏 JSON/坏类型 → 逐键回落默认+告警。"""
    cfg = dict(_DEFAULTS)
    path = path or PATROL_CONFIG_PATH
    try:
        if not os.path.exists(path):
            return cfg
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"顶层须为对象，得到 {type(data).__name__}")
    except Exception as e:
        log.warning(f"[patrol] {os.path.basename(path)} 读取失败（{e}），全部走默认")
        return cfg
    for k, default in _DEFAULTS.items():
        v = data.get(k)
        if v is None:
            continue
        try:
            if k in _INT_KEYS:
                if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                    raise ValueError(f"{k}={v!r} 须为正整数")
            elif k == "lookback_mode" and v not in ("audit", "runtime"):
                raise ValueError(f"lookback_mode={v!r} 须为 audit/runtime")
            elif k == "compensate_enabled" and not isinstance(v, bool):
                raise ValueError(f"compensate_enabled={v!r} 须为布尔")
            elif k == "handoff_notify_webhook" and not isinstance(v, str):
                raise ValueError(f"handoff_notify_webhook={v!r} 须为字符串")
            cfg[k] = v
        except ValueError as e:
            log.warning(f"[patrol] {os.path.basename(path)} 配置非法（{e}），该键走默认 {default!r}")
    return cfg

_cfg = _load_patrol_config()   # 文件值仅作首次 seed 与缺省回退；运行真源是 DB meta（集群共享）

# ====== 运行真源：DB meta 键（每周期重读，改即生效，双机主从共享一份；决策变更 2026-11-02） ======
_INTERVAL_META = "patrol:interval_seconds"

_CONFIRM_META = "patrol:confirm_minutes"

_LOOKBACK_META = "patrol:lookback_mode"

# 运行期紧急控制键（同属 meta 真源）：
#   patrol:compensate_enabled   —— 补偿总开关（一键全关）
#   patrol:compensate_blocklist —— 补偿黑名单（逗号分隔 repo_key；*=全拦）
_COMPENSATE_ENABLED_META = "patrol:compensate_enabled"

_COMPENSATE_BLOCKLIST_META = "patrol:compensate_blocklist"

# 交接异常通知键（同属 meta 真源；patrol 模块零环境变量读取是既有结构约束，
# 告警 webhook 也只从 meta/配置文件取，不从 env 取）：
#   patrol:handoff_notify_webhook            —— 告警 webhook（飞书自定义机器人入站地址），空=只落库不推送
#   patrol:handoff_notify_interval_minutes   —— 汇总间隔（分钟；<=0 关闭）
#   patrol:handoff_notify_max_items          —— 单条告警最多列出的条目数（默认 10）
#   patrol:handoff_notify_last               —— 上次推送时间（程序写，勿手改）
_HANDOFF_NOTIFY_WEBHOOK_META = "patrol:handoff_notify_webhook"

_HANDOFF_NOTIFY_INTERVAL_META = "patrol:handoff_notify_interval_minutes"

_HANDOFF_NOTIFY_MAX_ITEMS_META = "patrol:handoff_notify_max_items"

_HANDOFF_NOTIFY_LAST_META = "patrol:handoff_notify_last"

# 默认 0 = 不推送：本能力的上线计划是「先只落 finding 观察命中量，确认出量后再开推送」，
# 在没有实测命中量之前拍一个默认间隔等于凭空取值；开启由运维写 meta 并按值班节奏定间隔。
_HANDOFF_NOTIFY_DEFAULT_MINUTES = 0

# 单条告警只列前 N 条，其余给计数与巡检页链接：告警的职责是「把人叫过来」，
# 全量清单以 GET /api/patrol/findings 为权威；N 取手机端一屏可读的条数，meta 可调。
_HANDOFF_NOTIFY_DEFAULT_MAX_ITEMS = 10

_META_KEY_OF = {
    "interval_seconds": _INTERVAL_META,
    "confirm_minutes": _CONFIRM_META,
    "lookback_mode": _LOOKBACK_META,
    "compensate_enabled": _COMPENSATE_ENABLED_META,
    "handoff_notify_webhook": _HANDOFF_NOTIFY_WEBHOOK_META,
}

def _meta_int(key: str, default: int, minimum: int = 1) -> int:
    raw = _meta_value(key)
    if not raw:
        return default
    try:
        v = int(raw)
        if v < minimum:
            raise ValueError(f"< {minimum}")
        return v
    except ValueError as e:
        log.warning(f"[patrol] {key}={raw!r} 非法（{e}），按默认 {default} 处理（fail-fast 不静默）")
        return default

def _meta_mode(default: str) -> str:
    raw = _meta_value(_LOOKBACK_META)
    if not raw:
        return default
    if raw in ("audit", "runtime"):
        return raw
    log.warning(f"[patrol] {_LOOKBACK_META}={raw!r} 须为 audit/runtime，按默认 {default!r} 处理")
    return default

def patrol_runtime_config() -> dict:
    """每周期读取的运行配置（DB meta 真源，集群共享，改即生效无需重启）。

    优先级：meta > configs/patrol-config.json（seed/回退） > 代码默认。
    坏值回落并告警（fail-fast 口径与 GateHandler 对非法 meta 值一致）。
    """
    return {
        "interval_seconds": _meta_int(_INTERVAL_META, _cfg["interval_seconds"]),
        "confirm_minutes": _meta_int(_CONFIRM_META, _cfg["confirm_minutes"]),
        "lookback_mode": _meta_mode(_cfg["lookback_mode"]),
        "compensate_enabled": compensate_enabled(),
    }

def _seed_meta_from_file() -> int:
    """首次启动：文件配置 seed 进 meta 表（表里已有键不覆盖——login-whitelist 先例，
    db_setup._migrate_whitelist_from_file 同款语义：此后以表为准，文件不再参与）。"""
    seeded = []
    try:
        from src.domains.mgmt.user.db import get_meta_value, set_meta_value
        for k, mkey in _META_KEY_OF.items():
            v = _cfg.get(k)
            if v is None:
                continue
            if (get_meta_value(mkey) or "").strip():
                continue
            sval = str(v).lower() if isinstance(v, bool) else str(v)
            set_meta_value(mkey, sval)
            seeded.append(mkey)
        if seeded:
            log.info(f"[patrol] 配置文件 seed 进 meta（此后以表为准）: {seeded}")
    except Exception as e:
        log.warning(f"[patrol] 配置 seed 失败（继续以代码默认+meta 为准）: {e}")
    return len(seeded)

# ====== 阈值常量（无调参决策的值不进配置文件，少一项就少一处坏值故障面） ======
_LOOKBACK_RUNTIME_DAYS = 7    # runtime 回看窗（设计定值；audit 模式覆盖全历史不受此影响）

_RUNNING_ZOMBIE_HOURS = 2     # running 无信号僵尸窗（D12 判例定值）

_QUEUED_ZOMBIE_HOURS = 24     # queued 引擎在线观察兜底窗（D12 判例定值）

_DISPATCH_STALL_META = "patrol:dispatch_stall_seconds"

# 引擎心跳间隔 15s（src/domains/runtime/engine/service.py:431 注释口径）。
# 静默窗下限 = 2×心跳：短于此的「静默」还在心跳/认领正常抖动范围内，报出来纯噪声。
_ENGINE_HEARTBEAT_SECONDS = 15
_DISPATCH_STALL_MIN_SECONDS = 2 * _ENGINE_HEARTBEAT_SECONDS

# 引擎心跳新鲜度不设 patrol 副本：_engine_unreachable 内单源引用
# src.domains.runtime.engine.engine_select._RUNTIME_STALE_SECONDS（平台既有 RUNTIME_STALE_SECONDS 配置）。

_LEADER_TTL_MULTIPLIER = 2  # 心跳窗 = 2×周期（集群时钟漂移余量，设计 §八）

# 巡检读的表分散在三域：SQL 归 owner 域 public，本模块只调用（三库独立后不能用进程库直查）
from src.domains.mgmt import public as _mgmt_patrol  # noqa: E402
from src.domains.runtime import public as _rt_patrol  # noqa: E402

_LEADER_KEY = "patrol:leader"

# ====== 交棒幂等键规范（决策 A，2026-11-02 负责人拍板）======
# 平台规范交棒键 handoff:{task_id}:{target_agent}：patrol 与 skill 守门件按同一
# 派生式生成（本函数为单源，严禁调用方自行拼接——护栏①）。
# 效果：迟到原交棒与补偿撞同一键 → 端点幂等（idx_events_idem 唯一索引 + 三层
# 防重）命中返回已有事件 → 残余竞态降级为良性先到先得（无论谁先到，恰好一次
# 同构交棒）。skill 侧落地前 patrol 单侧使用，键空间与原生交棒不相撞，
# 行为与旧 patrol-comp 键完全等价（单调不劣）；skill 侧渐进覆盖后窗口闭合。
HANDOFF_KEY_TEMPLATE = "handoff:{task_id}:{target_agent}"

def handoff_idempotency_key(task_id: str, target_agent: str) -> str:
    """规范交棒键派生（单源）。task_id/target_agent 缺一即拒——端点幂等键
    非空是唯一索引语义的前提（SQLite/MySQL 唯一索引对 NULL/空互不相等，
    空键=永不幂等，护栏②）。"""
    if not task_id or not str(task_id).strip() or not target_agent or not str(target_agent).strip():
        raise ValueError(f"handoff key requires non-empty task_id and target_agent "
                         f"(got task_id={task_id!r}, target_agent={target_agent!r})")
    return HANDOFF_KEY_TEMPLATE.format(task_id=str(task_id).strip(),
                                       target_agent=str(target_agent).strip())

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def _parse_dt(s: str):
    """健壮解析库内两种时间格式，返回 aware datetime（None=不可解析）。

    - agent_tasks.completed_at：aware ISO（+00:00）
    - events.created_at：naive 空格格式 'YYYY-MM-DD HH:MM:SS'
    naive 归一与存储层口径一致（Issue #512）：sqlite=UTC；mysql=CST(+08:00)。
    注意：src.domains.runtime.engine.health.parse_dt 返回 float 时间戳而非 datetime，勿混用。
    """
    if not s:
        return None
    s = s.strip()
    dt = None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if dt.tzinfo is None:
        try:
            from src.kernel.time_utils import _db_backend
            if _db_backend() == "mysql":
                dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
            else:
                dt = dt.replace(tzinfo=timezone.utc)
        except Exception:
            dt = dt.replace(tzinfo=timezone.utc)
    return dt

def _minutes_since(dt) -> float:
    if dt is None:
        return -1.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 60.0

def _meta_value(key: str) -> str:
    """读 meta 键（动态配置源，异常回退空串=未配置）。"""
    try:
        from src.domains.mgmt.user.db import get_meta_value
        return (get_meta_value(key) or "").strip()
    except Exception:
        return ""

def compensate_enabled() -> bool:
    """补偿总开关（决策变更 2026-11-02：默认开，能力默认生效）。

    优先级：meta 键 patrol:compensate_enabled（运行期紧急控制，每周期重读）
    > configs/patrol-config.json 的 compensate_enabled > 默认 True。
    meta='false'/'0'/'no' → 关；非法值按关处理并告警（fail-fast：配置错误
    时不自动派发，但告警可见）。
    """
    raw = _meta_value(_COMPENSATE_ENABLED_META)
    if not raw:
        return bool(_cfg["compensate_enabled"])
    val = raw.strip().lower()
    if val in ("1", "true", "yes"):
        return True
    if val in ("0", "false", "no"):
        return False
    log.warning(f"[patrol] invalid {_COMPENSATE_ENABLED_META}={raw!r}, treated as false")
    return False

def compensate_repo_blocked(repo_key: str) -> bool:
    """补偿黑名单（决策变更：白名单删除，改为异常才配置的黑名单）。

    meta 键 patrol:compensate_blocklist 逗号分隔 repo_key；默认/空=不拦任何仓
    （补偿全仓生效）；列表命中 → 该仓不补；'*' → 全拦（紧急刹车）。
    """
    raw = _meta_value(_COMPENSATE_BLOCKLIST_META)
    if not raw:
        return False
    items = [x.strip() for x in raw.split(",") if x.strip()]
    if "*" in items:
        return True
    return repo_key in items

def _leader_expired(cur: str, cutoff: str) -> bool:
    """leader 值过期判定：新格式 `holder|iso` 取时间戳段比较；兼容历史纯 ISO 值。"""
    if not cur:
        return True
    ts = cur.split("|", 1)[1] if "|" in cur else cur
    return ts < cutoff

def claim_patrol_leader(holder: str, interval_seconds: int) -> bool:
    """抢占/续约巡检主（评审三轮修正：自续约必须真实生效）。

    value 格式 `holder|iso_ts`（持有者+时间戳）。流程：
    1. 自续约：value 前缀精确等于 `holder|` → 无条件续（原子，自家钥匙开自家锁）；
       评审四轮修正：前缀比较用 substr 精确匹配，不用 LIKE——holder 含 `_`/`%` 时
       LIKE 通配符会让仅差一个字符的主机名互开对方的锁（双主扫描）。
    2. 读现值：非空且未过期 → 非主返回 False；
    3. CAS 接管：UPDATE ... WHERE value=<读到的旧值>（双主并发只有一方 rowcount=1）；
    4. 引导期：行不存在/空值 → INSERT OR IGNORE（良性竞态，db_setup.py:4158 先例同款）。
    cutoff 与时间戳段统一 aware ISO（Python 预计算，禁 DB 方言时间函数）。
    """
    cutoff = datetime.fromtimestamp(
        time.time() - interval_seconds * _LEADER_TTL_MULTIPLIER,
        tz=timezone.utc).isoformat()
    new_val = f"{holder}|{_now_iso()}"
    # meta 归运行域：四步 CAS（自续约 → 读 → 接管 → 引导期 INSERT）下沉为同一事务里的原语
    try:
        return _rt_patrol.claim_meta_lease(_LEADER_KEY, holder, new_val, cutoff)
    except Exception as e:
        log.warning(f"[patrol] leader claim failed: {e}")
        return False


def extract_next_step(result_text: str) -> str:
    """从 result_text 结构化 JSON 提取 next_step（D6：解析 JSON，不加列）。"""
    if not result_text:
        return ""
    try:
        data = json.loads(result_text)
        if isinstance(data, dict):
            return str(data.get("next_step") or "").strip()
    except Exception:
        pass
    return ""

# PR 订阅链伪 ID 前缀（`#pr_`）：a2a 端点设计性拦截、本无交棒语义（D17）
_PR_SUB_PREFIX = "#pr_"
# next_step 交棒目标解析：`a2a-qa` / `a2a: qa` / `a2a - qa` → qa
_NEXT_STEP_RE = re.compile(r"^a2a[-:]\s*([a-zA-Z0-9_\-]+)", re.IGNORECASE)

def parse_target_agent(next_step: str) -> str:
    """`a2a-qa` / `a2a:qa` → `qa`；解析不出返回空（双源判定退化，仅 L1+窗口）。"""
    m = _NEXT_STEP_RE.match((next_step or "").strip())
    return m.group(1).strip().lower() if m else ""

# 历史兼容格式：结论文本独立行 `A2A: → qa` / `A2A -> qa`。
# Issue #2050：结构化 handoff 为主触发源；该文本行降级为人类可读兼容格式，
# 命中即写审计日志（source=legacy_text），不作为唯一判定门槛。
# 行尾允许附带人类说明（`（待确认）` / ` - 交接` / ` (cross-pipeline, scene=...)`），
# 但 agent 名必须是独立 token，避免把整句说明吞成目标名。
_LEGACY_A2A_LINE_RE = re.compile(
    r"(?im)^\s*A2A\s*[:：]?\s*(?:→|->)?\s*([a-zA-Z][a-zA-Z0-9_\-]*)\b.*$")


def extract_legacy_text_handoff(result_text: str) -> str:
    """从结论文本解析历史 `A2A: → <agent>` 行，命中返回 agent（并写审计日志）。

    兼容路径仅用于降级：结构化 next_step 缺失时才回退到该文本约定；
    解析结果会以 a2a-handoff-audit 前缀落日志，便于区分结构化/文本来源。
    """
    if not result_text:
        return ""
    raw = str(result_text)
    candidates = [raw]
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            for k in ("conclusion", "issue_summary", "result_text"):
                v = data.get(k)
                if isinstance(v, str) and v.strip():
                    candidates.insert(0, v)
    except Exception as e:
        # 非 JSON 结论（纯文本）是常态路径，但不得静默：留痕便于区分「没写」与「解析坏」。
        log.debug(f"[patrol] legacy A2A text: conclusion JSON parse skipped: {e}")
    for text in candidates:
        m = _LEGACY_A2A_LINE_RE.search(text or "")
        if m:
            agent = m.group(1).strip().lower()
            if agent and agent not in ("done", "pending_review"):
                log.info(f"[a2a-handoff-audit] source=legacy_text target={agent} "
                         f"line={m.group(0).strip()[:80]!r}")
                return agent
    return ""


def _is_pr_subscription_chain(issue_id: str) -> bool:
    """PR 订阅链伪 ID（`#pr_` 前缀）：a2a 端点设计性拦截、本无交棒语义（D17）。"""
    return (issue_id or "").startswith(_PR_SUB_PREFIX)

# ===== Issue #4355：轮内批量证据缓存 =====
# 实测归因（巡检 leader <master-node>，7 天窗）：单轮 ~100s 的成本分布是
# issue_terminal 4,167 次 × 4.5ms（18.9s）、l2_downstream_exists 233 次 × 85ms
# （19.2s，SQL 无可用索引 → type=ALL 扫 13 万行）、structured_handoff_exists
# 1,662 次 × 1.7ms（2.8s）、场景推导 322 次 × 9.6ms（3.1s）；而候选分页 18 页
# 仅 126ms（见 _iter_completed_tasks 注释）。
# 逐候选单行查询的轮成本 = O(7 天窗内完成任务数) × 单次往返，窗口内任务越多越慢，
# 与经期无关——这正是「每轮固定 ~100s」的来源。本缓存把同一批键在轮内一次批量
# 拉回（分块 IN），判定循环仍走原函数入口（便于 patch/单测），命中即零查询。

_MISS: Any = object()


class _ScanEvidence:
    """一轮扫描的批量证据快照（只读；每条语义与对应单行查询逐字等价）。"""

    __slots__ = ("terminal", "terminal_keys", "events", "event_keys",
                 "seqs", "seq_keys", "downstream", "downstream_repos",
                 "stage", "derived", "subtask", "incomplete")

    def __init__(self):
        self.terminal: dict = {}          # (repo_key, native_num) -> status
        self.terminal_keys: set = set()   # 已批量取过的键（含「确实无行」）
        self.events: dict = {}            # (repo_key, issue_id) -> [(created, agent, status, payload)]
        self.event_keys: set = set()
        self.seqs: dict = {}              # task_id -> event_seq
        self.seq_keys: set = set()
        self.downstream: dict = {}        # repo_key -> {(issue_id, agent_type): [created_at]}
        self.downstream_repos: set = set()
        self.stage: dict = {}             # (repo_key, issue_id) -> stage（轮内记忆）
        self.derived: dict = {}           # (repo_key, issue_id, agent_type) -> target
        self.subtask: dict = {}           # (repo_key, issue_id) -> parent_issue（轮内记忆）
        # 段级失败态（Issue #4355 复审 Required）：某段预取「只成功了一部分」时记录段名，
        # 供日志/用例断言「本段确实回退了」；**回退粒度仍是键级**——未确认的键压根不进
        # *_keys，判定函数读到 _MISS 即自行回退单行查询，已确认的键继续走批量结果。
        self.incomplete: set = set()

    def terminal_status(self, repo_key: str, native_num: str):
        key = (repo_key, native_num)
        if key not in self.terminal_keys:
            return _MISS
        return self.terminal.get(key)

    def a2a_rows(self, repo_key: str, issue_id: str):
        key = (repo_key, issue_id)
        if key not in self.event_keys:
            return _MISS
        return self.events.get(key) or []

    def task_seq(self, task_id: str):
        if task_id not in self.seq_keys:
            return _MISS
        return self.seqs.get(task_id, 0)

    def downstream_rows(self, repo_key: str, issue_id: str, agent_type: str):
        if repo_key not in self.downstream_repos:
            return _MISS
        return self.downstream.get((repo_key, issue_id, agent_type)) or []


_EVIDENCE = None   # 判定循环读的 _ScanEvidence；detect_broken_chains / detect_no_handoff_tasks 挂载，None=无缓存走单行查询


def _evidence():
    """当前轮证据缓存（None = 无缓存，调用方走单行查询）。"""
    return _EVIDENCE


def _build_evidence(prefiltered: list) -> _ScanEvidence:
    """从幸存候选批量预取证据（fail-open：任一段失败则该键回退逐条查询）。

    「失败」的判定粒度是**键**，不是调用：读口按块分片，块级异常可能只毁掉其中
    一片（a2a 段既可能整段抛错，也可能只毁一块而返回其余块）。只有确认取到结果
    的键才写进 ``*_keys``——没有完成标记的键留在 _MISS 侧，判定函数据此回退单行
    查询。禁止「调用没抛异常」→「全部键都已确认」这种推断（Issue #4355 复审
    Required：那正是 a2a 段误报不自愈的入口）。
    """
    ev = _ScanEvidence()
    nums_by_repo: dict = {}
    pairs: list = []
    seen_pairs: set = set()
    task_ids: list = []
    repos: list = []
    for (_tid, repo_key, issue_id, agent_type, completed_at, _age) in prefiltered:
        if repo_key and repo_key not in repos:
            repos.append(repo_key)
        num = str(issue_id or "").lstrip("#")
        if repo_key and num and not num.startswith("pr_"):
            nums_by_repo.setdefault(repo_key, []).append(_native_issue_number(num))
        if repo_key and issue_id and (repo_key, issue_id) not in seen_pairs:
            seen_pairs.add((repo_key, issue_id))
            pairs.append((repo_key, issue_id))
        if _tid:
            task_ids.append(_tid)
    # ① issue 终态（每仓分块 IN）
    for repo_key, nums in nums_by_repo.items():
        uniq = list(dict.fromkeys(nums))
        try:
            got = _rt_patrol.issue_statuses_by_numbers(repo_key, uniq)
        except Exception as e:  # noqa: BLE001 - 该仓回退逐条查询
            log.warning(f"[patrol] issue status batch prefetch failed repo={repo_key}: {e}")
            continue
        for num in uniq:
            ev.terminal_keys.add((repo_key, str(num)))
        for num, status in got.items():
            ev.terminal[(repo_key, str(num))] = status
    # ①-2 issue 卡片关键列（stage / 子任务归属）：轮内记忆的批量来源
    for repo_key, nums in nums_by_repo.items():
        uniq = list(dict.fromkeys(nums))
        try:
            cards = _rt_patrol.issue_card_batch(repo_key, uniq)
        except Exception as e:  # noqa: BLE001 - 回退逐条 get_issue_stage
            log.warning(f"[patrol] issue card batch prefetch failed repo={repo_key}: {e}")
            continue
        by_num = {str(num): cand[2] for cand in prefiltered
                  if cand[1] == repo_key
                  for num in [_native_issue_number(str(cand[2] or "").lstrip("#"))]}
        for num, (stage, parent, sub) in cards.items():
            raw_issue = by_num.get(str(num))
            if not raw_issue:
                continue
            if str(stage or "").strip():
                ev.stage[(repo_key, str(raw_issue))] = str(stage).strip()
            try:
                _sub = int(sub or 0)
            except (TypeError, ValueError):
                _sub = 0
            ev.subtask[(repo_key, str(raw_issue))] = (
                str(parent or "").strip() if _sub == 1 and parent else "")
    # ② a2a 事件证据（structured handoff / L1 / 新段判定共用）
    if pairs:
        got: dict = {}
        confirmed: set = set()
        try:
            got = _rt_patrol.a2a_events_by_issues(pairs)
        except Exception as e:  # noqa: BLE001 - 回退逐条查询
            log.warning(f"[patrol] a2a evidence batch prefetch failed: {e}")
        else:
            # 读口回块级完成标记：只有确认取到结果的键才可登记（Issue #4355 复审
            # Required）。缺标记（普通 dict）一律视为未确认 → 全段回退单行查询。
            confirmed = set(getattr(got, "completed_keys", None) or ())
        confirmed &= set(pairs)
        missing = [p for p in pairs if p not in confirmed]
        if missing:
            # 关键：未确认的键**不登记**。登记了就等于把「这一块没查成功」说成
            # 「确实无证据」，structured_handoff_exists / l1_event_exists /
            # has_newer_issue_event 会按 False 抑制，误报随 insert_findings_batch
            # 落库进 known 集且不自愈。不登记则 a2a_rows() 返回 _MISS，三条判定
            # 各自回退单行查询（与其余 4 段同口径）。
            ev.incomplete.add("a2a")
            log.warning(f"[patrol] a2a evidence batch incomplete: {len(missing)}/"
                        f"{len(pairs)} keys fall back to single-row queries")
        for pair in confirmed:
            ev.event_keys.add(pair)
            rows = got.get(pair) or []
            if rows:
                ev.events[pair] = rows
    # ③ 源任务 event_seq（structured handoff 的 source_seq）
    if task_ids:
        try:
            ev.seqs.update(_rt_patrol.task_event_seqs(list(dict.fromkeys(task_ids))))
            ev.seq_keys.update(str(t) for t in task_ids)
        except Exception as e:  # noqa: BLE001 - 回退逐条查询
            log.warning(f"[patrol] task event_seq batch prefetch failed: {e}")
    # ④ L2 下游任务（跨仓一次全表扫；阈值取本轮最早 completed_at 的双格式并集）
    done_all = [str(c[4] or "") for c in prefiltered if c[4]]
    if repos and done_all:
        earliest = min(_parse_dt(x) or datetime.max.replace(tzinfo=timezone.utc)
                       for x in done_all)
        iso = earliest.isoformat()
        space = earliest.strftime("%Y-%m-%d %H:%M:%S")
        try:
            rows = _rt_patrol.tasks_created_at_by_repos(repos, iso, space)
        except Exception as e:  # noqa: BLE001 - 回退逐条查询
            log.warning(f"[patrol] L2 created_at batch prefetch failed: {e}")
            rows = {}
        else:
            ev.downstream_repos.update(repos)
        for (rk, iid, agent), created_list in rows.items():
            ev.downstream[(rk, iid, agent)] = created_list
    return ev


def issue_terminal(repo_key: str, issue_id: str) -> str:
    """issue 终态判定（评审五轮修正①：人已处置证据——终检/检测双守卫）。

    返回终态值（'completed' / 'pending_review' / 'cancelled' / 'failed'），非终态/查不到返回 ''。
    依据：用户不走修链而直接收敛 issue（confirm_issue_done 置 completed，
    issues.py:676；审阅流可置 pending_review）。此时 L1/L2 找不到"交棒证据"
    是正常的——链已被人关闭，补偿会把已收敛 issue 复活（派发下游 agent、
    评论、回推 stage），属行为伤害。a2a 端点只拦 cancelled（webhook.py:1010
    附近），completed/pending_review 不拦——巡检必须自守。
    Issue #4238：failed（失败待处置）同为需求层终态，巡检不得自动补偿再派发，
    仅显式重派/恢复可变。
    """
    if not repo_key or not issue_id:
        return ""
    num = str(issue_id).lstrip("#")
    # S75/D102-O：字符串 ident（gitee）合法——只拒伪 issue_id（#pr_...）；
    # 原 isdigit 门槛把 gitee 已收敛 issue 视为未关闭 → 巡检补偿会复活它。
    if not num or num.startswith("pr_"):
        return ""
    native = _native_issue_number(num)
    # Issue #4355：轮内批量预取命中即零查询（未预取/单条调用走原路径）
    _ev = _evidence()
    _cached = _ev.terminal_status(repo_key, str(native)) if _ev is not None else _MISS
    if _cached is _MISS:
        row = _rt_patrol.read_one_any("issue_status_by_repo_number",
                                      (repo_key, native))
        status = (row[0] or "").strip() if row else ""
    else:
        status = str(_cached or "").strip()
    if status in TERMINAL_TASK_STATUSES or status in PAUSED_ISSUE_STATUSES:
        return status
    return ""

def issue_stage_value(repo_key: str, issue_id: str) -> str:
    """读 issue 当前 stage（issue 单表权威，issue_state 兜底；失败返回 ''）。"""
    if not repo_key or not issue_id:
        return ""
    num = str(issue_id).lstrip("#")
    if not is_actionable_issue_number(num):
        return ""
    _ev = _evidence()
    _ckey = (repo_key, str(issue_id))
    if _ev is not None and _ckey in _ev.stage:   # Issue #4355：轮内记忆
        return _ev.stage[_ckey]
    stage = ""
    try:
        row = _rt_patrol.read_one_any("issue_stage_by_repo_number", (repo_key, native_issue_number(num)))
        if row and row[0]:
            stage = str(row[0]).strip()
    except Exception as e:
        log.warning(f"[patrol] issue stage read failed repo={repo_key} issue={issue_id}: {e}")
    if not stage:
        try:
            from src.api.session_store import get_issue_stage
            st = get_issue_stage(repo_key, issue_id) or {}
            stage = str(st.get("stage") or "").strip()
        except Exception:
            stage = ""
    if _ev is not None:
        _ev.stage[_ckey] = stage
    return stage


def has_newer_issue_event(repo_key: str, issue_id: str, completed_at: str) -> bool:
    """任务完成后是否已出现新的「流水线段」事件。

    Issue #2050 兜底判据：末段 completed 且 stage≠done 且超阈值无新段 = 停滞。
    「无新段」只认流水线 a2a_event，不认 events 表任意行——admin_action /
    assignee_changed 等审计/元数据事件不会推进链路，若混入则一次后台操作即可
    永久抑制停滞检测（并让 Recheck 误判 false_positive）。
    """
    done_dt = _parse_dt(completed_at)
    if done_dt is None or not repo_key or not issue_id:
        return False
    types = tuple(PIPELINE_SEGMENT_EVENT_TYPES)
    _ev = _evidence()
    if _ev is not None and set(types) == {"a2a_event"}:
        # Issue #4355：轮内 a2a 事件批量预取命中即零查询（类型面等价）
        _cached = _ev.a2a_rows(repo_key, issue_id)
        if _cached is not _MISS:
            for _row in _cached:
                dt = _parse_dt(_row[0] or "")
                if dt is not None and dt > done_dt:
                    return True
            return False
    try:
        rows = _rt_patrol.event_created_ats_by_types(repo_key, issue_id, types)
    except Exception as e:
        log.warning(f"[patrol] newer-segment check failed repo={repo_key} issue={issue_id}: {e}")
        return False
    for (created,) in rows:
        dt = _parse_dt(created or "")
        if dt is not None and dt > done_dt:
            return True
    return False


# Issue #2050 审查修正：判定「已交棒」的事件状态白名单。
# failed / cancelled / timeout 是派发失败或被打断，事件里虽然带着 source_seq，
# 但那一棒并没有交出去——必须让源任务照常进入停滞检测，不能被这个 payload 抑制。
HANDOFF_LIVE_EVENT_STATUSES = (
    "queued", "dispatched", "running", "completed", "pending",
)


def structured_handoff_exists(repo_key: str, issue_id: str, task_id: str) -> bool:
    """源段完成后是否已有引用其 event_seq 的结构化 handoff 事件。

    Issue #2050 主触发源：``POST /api/a2a`` 会回显并落库 ``source_seq``（显式
    ``source_event_seq``，缺省由调用方会话反查），据此可直接判定「这一棒已用
    结构化调用交出去」，无需再依赖结论文本。仅当 payload 引用本任务 event_seq
    时命中；文本/场景序推导只作为降级路径。
    """
    if not repo_key or not issue_id or not task_id:
        return False
    _ev = _evidence()
    _seq_cached = _MISS
    _rows_cached = _MISS
    if _ev is not None:
        _seq_cached = _ev.task_seq(str(task_id))
        _rows_cached = _ev.a2a_rows(repo_key, issue_id)
    if _seq_cached is not _MISS:
        source_seq = int(_seq_cached or 0)
    else:
        try:
            row = _rt_patrol.read_one_any("task_event_seq", (task_id,))
            source_seq = int((row[0] if row else 0) or 0)
        except Exception as e:
            log.warning(f"[patrol] structured handoff source seq read failed task={task_id}: {e}")
            return False
    if source_seq <= 0:
        return False
    if _rows_cached is not _MISS:
        rows = _rows_cached
    else:
        try:
            rows = _rt_patrol.read_all_any("event_payload_status_a2a", (repo_key, issue_id))
        except Exception as e:
            log.warning(f"[patrol] structured handoff evidence query failed "
                        f"repo={repo_key} issue={issue_id}: {e}")
            return False
    for row in rows:
        if len(row) >= 4:
            # 批量预取行：(created_at, agent_type, status, payload)
            _created, _agent, ev_status, payload_raw = row[0], row[1], row[2], row[3]
        else:
            payload_raw, ev_status = row[0], row[1]
        if str(ev_status or "").strip().lower() not in HANDOFF_LIVE_EVENT_STATUSES:
            # 失败/取消的事件不是交棒证据（Issue #2050 审查 C4）。
            continue
        try:
            payload = payload_raw
            if isinstance(payload_raw, str):
                payload = json.loads(payload_raw or "{}")
            if not isinstance(payload, dict):
                continue
            ref = int(payload.get("source_seq")
                      or payload.get("source_event_seq")
                      or payload.get("ref_seq") or 0)
        except Exception as e:
            # payload 损坏（非 JSON / ref 非数字）：跳过该行但留痕，避免证据静默丢失。
            log.debug(f"[patrol] structured handoff: skip unparsable payload: {e}")
            continue
        if ref == source_seq:
            return True
    return False


def derive_next_target_from_scene(repo_key: str, issue_id: str, agent_type: str) -> str:
    """按当前场景流水线阶段序推导下一棒（无法唯一确定/已到终点 → ''）。"""
    _ev = _evidence()
    _ckey = (repo_key, str(issue_id), str(agent_type or ""))
    if _ev is not None and _ckey in _ev.derived:
        return _ev.derived[_ckey]   # Issue #4355：轮内记忆（场景解析 + stage 读口 9.6ms/次）
    target = _derive_next_target_from_scene_uncached(repo_key, issue_id, agent_type)
    if _ev is not None:
        _ev.derived[_ckey] = target
    return target


def _derive_next_target_from_scene_uncached(repo_key: str, issue_id: str,
                                            agent_type: str) -> str:
    try:
        from src.api.a2a_dispatch_guard import resolve_scene, pipeline_order
        _scene_id, nodes = resolve_scene(repo_key, str(issue_id or "").lstrip("#"))
        order = pipeline_order(nodes or [])
    except Exception as e:
        log.warning(f"[patrol] derive next target failed repo={repo_key} issue={issue_id}: {e}")
        return ""
    if not order:
        return ""
    stage = issue_stage_value(repo_key, issue_id)
    cur = ""
    if agent_type and str(agent_type).strip() in order:
        cur = str(agent_type).strip()
    elif stage in order:
        cur = stage
    if not cur:
        return ""
    idx = order.index(cur)
    if idx + 1 >= len(order):
        return ""
    nxt = order[idx + 1]
    if nxt in TERMINAL_ISSUE_STAGES:
        return ""
    return nxt


def resolve_handoff_target(repo_key: str, issue_id: str, agent_type: str,
                           result_text: str = "") -> tuple[str, str]:
    """解析本次交棒的目标与来源。

    返回 ``(target_agent, source)``：
    - ``("qa", "text")``：结构化 next_step 解析成功；
    - ``("qa", "legacy_text")``：历史 `A2A:` 行兼容解析（已写审计日志）；
    - ``("qa", "pipeline")``：文本缺失，按场景阶段序唯一推导；
    - ``("", "terminal")``：已到流水线终点（正常完成，非停滞）；
    - ``("", "")``：无法唯一确定（交人工处置）。
    """
    next_step = extract_next_step(result_text or "")
    target = parse_target_agent(next_step)
    if target and target not in TERMINAL_ISSUE_STAGES:
        return target, TARGET_SOURCE_TEXT
    if target in TERMINAL_ISSUE_STAGES:
        return "", TARGET_SOURCE_TERMINAL
    if next_step and next_step.lower().startswith("a2a"):
        return "", TARGET_SOURCE_UNKNOWN   # 写了 a2a 但未带目标名：判据保持人工核对（不猜）
    if next_step:
        return "", TARGET_SOURCE_NOT_HANDOFF   # 显式非 a2a 意图（如 review）：保持历史跳过口径
    legacy = extract_legacy_text_handoff(result_text or "")
    if legacy:
        return legacy, TARGET_SOURCE_LEGACY_TEXT
    if not next_step:
        derived = derive_next_target_from_scene(repo_key, issue_id, agent_type)
        if derived:
            return derived, TARGET_SOURCE_PIPELINE
        stage = issue_stage_value(repo_key, issue_id)
        if stage in TERMINAL_ISSUE_STAGES:
            return "", TARGET_SOURCE_TERMINAL
    return "", TARGET_SOURCE_UNKNOWN


def l1_event_exists(repo_key: str, issue_id: str, completed_at: str,
                    target_agent: str = "") -> bool:
    """L1：issue 在任务完成后是否出现过交棒 a2a_event（全状态，不只 running）。

    评审十六轮修正④/S32 棒次过滤：target_agent 已知时只认 agent_type 匹配该棒的
    a2a_event——同 issue 的其他棒次事件（人工补早前链、别的链路交棒）不再构成
    本棒的"已交棒"证据（原口径会把真断链误判为已交接，漏报且无痕）。口径与端点
    active-guard（webhook.py:86 按 agent_type 过滤）对齐；target 不可解析时保持
    宽口径（任意 a2a_event 即证据，误报=0 优先）。
    events.created_at 为 naive 空格格式、agent_tasks.completed_at 为 aware ISO——
    跨格式必须 Python 侧解析比较，禁止字符串比较。
    """
    done_dt = _parse_dt(completed_at)
    if done_dt is None:
        # 完成时间不可解析 → 无法关联，保守视为无证据（交给 L2/窗口）
        return False
    _ev = _evidence()
    _cached = _ev.a2a_rows(repo_key, issue_id) if _ev is not None else _MISS
    if _cached is not _MISS:
        for row in _cached:
            created = row[0]
            evt_agent = str(row[1] or "").strip().lower() if len(row) > 1 else ""
            evt_status = str(row[2] or "").strip().lower() if len(row) > 2 else ""
            if evt_status == "failed":
                continue   # 与单行查询同口径（COALESCE(status,'') != 'failed'）
            evt_dt = _parse_dt(created or "")
            if evt_dt is None or evt_dt < done_dt:
                continue
            if target_agent and evt_agent != str(target_agent).strip().lower():
                continue  # S32：其他棒次的交棒不算本棒证据
            return True
        return False
    rows = _rt_patrol.read_all_any("event_a2a_created_agent", (repo_key, issue_id))
    for row in rows:
        created = row[0]
        evt_agent = str(row[1] or "").strip().lower() if len(row) > 1 else ""
        evt_dt = _parse_dt(created or "")
        if evt_dt is None or evt_dt < done_dt:
            continue
        if target_agent and evt_agent != str(target_agent).strip().lower():
            continue  # S32：其他棒次的交棒不算本棒证据
        return True
    return False

def l2_downstream_exists(repo_key: str, issue_id: str, target_agent: str,
                         completed_at: str, parent_issue: str = "") -> bool:
    """L2：下游关联任务是否存在（任意状态，含 completed/failed）。

    关联性约束（D11①）：同 issue + 目标节点，且 created_at > 本任务 completed_at。
    子任务链（D17）：关联键换 parent_issue + agent_type（主链同 issue 任务不构成证据）。
    """
    done_dt = _parse_dt(completed_at)
    if done_dt is None:
        return False
    if parent_issue:
        _key_issue, _agent_for_key = parent_issue, target_agent
    else:
        if not target_agent:
            return False
        _key_issue, _agent_for_key = issue_id, target_agent
    _ev = _evidence()
    if _ev is not None:
        _cached = _ev.downstream_rows(repo_key, _key_issue, _agent_for_key)
        if _cached is not _MISS:
            # Issue #4355：整仓一次拉取（created_at > 本轮最早 completed_at 的双格式安全超集），
            # 精确比较仍按解析后的 datetime 逐条完成 —— 与单行查询判定等价。
            for created in _cached:
                dt = _parse_dt(created or "")
                if dt is not None and dt > done_dt:
                    return True
            return False
    if parent_issue:
        rows = _rt_patrol.read_all_any("task_created_at_by_agent",
                                       (repo_key, parent_issue, target_agent))
    else:
        if not target_agent:
            return False
        rows = _rt_patrol.read_all_any("task_created_at_by_agent",
                                      (repo_key, issue_id, target_agent))
    for (created,) in rows:
        dt = _parse_dt(created or "")
        if dt is not None and dt > done_dt:
            return True
    return False

def _subtask_parent(repo_key: str, issue_id: str) -> str:
    """D17：子任务链的 L2 关联键（评审六轮修正②接线；七轮修正③补双源）。

    双源读取与 ModeHandler/get_issue_stage 同款：issue 单表为权威
    （Phase C3 已收编并停写 issue_state），issue_state 仅停写过渡期兜底——
    只读 issue_state 会漏掉 C3 新建的子任务链（L2 退化主链键，丢 D17
    防误配保护）。标记 is_subtask_mode=1 且 parent_issue_id 非空 → 返回
    parent_issue（L2 改按 parent_issue+agent_type 找证据，主链同 issue
    任务不构成子任务链正向证据，UC1-12）；否则 ''（主链口径）。
    """
    if not repo_key or not issue_id:
        return ""
    _ev = _evidence()
    _ckey = (repo_key, str(issue_id))
    if _ev is not None and _ckey in _ev.subtask:
        return _ev.subtask[_ckey]   # Issue #4355：轮内记忆（get_issue_stage 5.6ms/次）
    try:
        from src.api.session_store import get_issue_stage
        st = get_issue_stage(repo_key, issue_id) or {}
    except Exception:
        st = {}
    try:
        sub = int(st.get("is_subtask_mode") or 0)
    except (TypeError, ValueError):
        sub = 0
    parent = (st.get("parent_issue_id") or "").strip()
    result = parent if (sub == 1 and parent) else ""
    if _ev is not None:
        _ev.subtask[_ckey] = result
    return result

def _resolve_owner(repo_key: str) -> "str | int":
    """D16：归属人维度，与 D14 托管模式同源。

    路径 A 兜底（评审十四轮修正①，UC8-2 补口）：host_user_id 无值时回落
    user_repos 管理员映射（与 IdentityHandler.ManagedUserFallbackStrategy 同款
    口径）——bot token 托管仓的 finding 不再误标 unowned（误置顶=信号过载，
    且后续通知路由漏派）。
    """
    try:
        _host = _mgmt_patrol.managed_repo_host_user(repo_key)
        if _host:
            return _host
    except Exception:
        pass
    try:
        _adm = _mgmt_patrol.repo_admin_user_id(repo_key)
        if _adm:
            return str(_adm)
    except Exception:
        pass
    return 0

def _known_task_ids() -> set:
    """评审十六轮修正③/S31：已落库 finding 的 (kind, task_id) 集合。

    audit 模式每周期全历史重扫，唯一约束只防重插不防重扫——已知名
    （含 dismissed/false_positive/compensated/needs_human 各终态）短路掉
    逐任务反查（L1/L2/引擎探活），重扫成本从 O(任务数×反查) 收敛到
    O(任务数)+1 条集合查询；audit 模式忘切回 runtime 也不再是慢性病。
    """
    try:
        return _mgmt_patrol.patrol_findings_known()
    except Exception:
        return set()

def _known_episodes() -> dict:
    """已落库断链 finding 的 (kind, task_id) → episode 集合（Issue #5453）。"""
    try:
        return _mgmt_patrol.patrol_findings_known_episodes()
    except Exception:
        return {}


def _finding_episode(f: dict) -> str:
    """finding → 停滞 episode（与通知/时间线口径一致：completed_at 优先，回退 task_id）。"""
    try:
        detail = json.loads(f.get("detail") or "{}")
    except Exception:  # noqa: BLE001 - 脏 JSON 按无 completed_at
        detail = {}
    return str((detail or {}).get("completed_at") or f.get("task_id") or "")


def _episode_already_known(kind: str, task_id: str, episode: str,
                           known_episodes: dict | None) -> bool:
    """同一 (kind, task_id) 的该 episode 是否已落库。

    ``known_episodes`` 为空（读失败/独立调用）→ 维持旧「(kind, task_id) 命中即跳过」。
    有 episode 明细时，仅当本次 episode 已见过才跳过；恢复后新 episode 不跳过。
    """
    if not known_episodes:
        return True
    episodes = known_episodes.get((kind, task_id))
    if not episodes:
        return True
    return str(episode or "") in episodes


def insert_findings_batch(findings: list, chunk: int = 500) -> int:
    """批量落库（S48/R20-A）：攒批 executemany + 每块单次 commit。

    逐条 INSERT+commit 的成本：SQLite=逐条 fsync、MySQL=逐条事务网络往返，
    100 条 finding=100 次事务提交且全程串行持锁——与"重扫收敛到 O(任务数)+1
    条查询"的检测端设计不对称。INSERT OR IGNORE 天然幂等，批内合并安全；
    owner 归属按 repo_key 先去重解析（原逐条 _resolve_owner 也是 N+1，且
    其内部持锁不可在批量锁内调用）；单块失败吞掉（该块丢失其余块照常——
    S5 口径，同 _fetch_result_texts 的单块容错模式）。返回实际插入数
    （executemany rowcount 只计真实插入，OR IGNORE 被吞行不计）。
    """
    if not findings:
        return 0
    owner_cache = {rk: _resolve_owner(rk) for rk in
                   {f.get("repo_key") or "" for f in findings}}   # 锁外逐仓去重解析
    import uuid as _uuid

    now = _now_iso()
    rows = [(str(_uuid.uuid4()), f.get("kind") or "",
             f.get("task_id") or "", int(f.get("event_seq") or 0),
             f.get("repo_key") or "", f.get("issue_id") or "",
             owner_cache.get(f.get("repo_key") or "", 0),
             f.get("detail") or "", f.get("suggestion") or "",
             "open", "", now, now) for f in findings]
    return _mgmt_patrol.patrol_findings_insert_many(rows, chunk)

def insert_finding(kind: str, task_id: str = "", event_seq: int = 0,
                   repo_key: str = "", issue_id: str = "",
                   detail: str = "", suggestion: str = "") -> bool:
    """落库一条 finding。id 一律 UUID（硬性要求：新表主键 UUID，禁自增）；
    task_id 为 agent_tasks 的 UUID 主键（空串=非任务维度 finding）；
    UNIQUE(kind, task_id, issue_id, event_seq) + INSERT OR IGNORE = 双主同轮静默去重（S18：issue_id 进键）。"""
    import uuid as _uuid
    owner = _resolve_owner(repo_key)
    now = _now_iso()
    fid = str(_uuid.uuid4())
    try:
        return _mgmt_patrol.patrol_findings_insert_one(
            (fid, kind, task_id, event_seq, repo_key, issue_id, owner, detail,
             suggestion, "open", "", now, now))
    except Exception as e:
        # S5：落库失败吞掉返回 False（S43-3 实测抓出的缺陷修复——原 cursor()
        # 在 try 外，DB 异常外抛会把整轮扫描打进退避，单条失败不该伤循环）
        log.warning(f"[patrol] insert finding failed ({kind}): {e}")
        return False


# ===== 交接异常飞书通知（拉模型兜底的唯一出口）=====
# findings 只落库（前端清单可见），无人值守时等于没告警。这里把「本轮新增断链」
# 按间隔汇总推一条到告警 webhook（飞书自定义机器人形态；地址走 meta 真源，不读 env）。
# 定位：让仓库 owner 知道「这一棒是 agent 自己漏交接」，不承担补发职责——补发仍归
# patrol_compensate（compensate_enabled=true 时自动执行），两条链路互不替代。
# 三个 meta 键见上方「运行真源」常量处（_HANDOFF_NOTIFY_*_META）。


def handoff_notify_webhook() -> str:
    """告警 webhook（飞书自定义机器人入站地址，meta/配置文件真源）；空=只落库不推送。

    刻意不读环境变量：patrol 模块「零环境变量读取」是既有结构约束
    （tests/mgmt/test_patrol_unit.py::test_t9b_no_env_reads_config_file_only）。
    """
    return _meta_value(_HANDOFF_NOTIFY_WEBHOOK_META)


def _post_webhook_text(hook: str, text: str) -> bool:
    import urllib.request
    body = json.dumps({"msg_type": "text",
                       "content": {"text": text}}).encode("utf-8")
    req = urllib.request.Request(hook, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=5).read()
        return True
    except Exception as e:  # noqa: BLE001 - 告警 webhook 任意网络错误只记日志，绝不打断巡检
        log.warning(f"[patrol] handoff notify webhook failed: {e}")
        return False


def notify_handoff_findings(findings: list, now=None) -> int:
    """新增断链按间隔汇总推一条飞书；返回推送条数（0/1）。永不抛出。

    间隔真源 meta `patrol:handoff_notify_interval_minutes`（默认 0 = 不推送，<=0 关闭）：
    上线观察期只落 finding；开启后按间隔汇总一条 + 完整清单留在 findings 页面，
    避免逐条推送刷屏。未配置 webhook 时只记日志（与观测告警「无渠道=只记录」同口径）。
    """
    if not findings:
        return 0
    hook = handoff_notify_webhook()
    if not hook:
        _observe_alert("no_channel")
        log.info(f"[patrol] handoff notify skipped: webhook 未配置 (new={len(findings)})")
        return 0
    interval = _meta_int(_HANDOFF_NOTIFY_INTERVAL_META,
                         _HANDOFF_NOTIFY_DEFAULT_MINUTES, minimum=0)
    if interval <= 0:
        _observe_alert("deferred")
        return 0
    cur = now or datetime.now(timezone.utc)
    last = _parse_dt(_meta_value(_HANDOFF_NOTIFY_LAST_META))
    if last is not None and (cur - last).total_seconds() < interval * 60:
        _observe_alert("deferred")
        log.info(f"[patrol] handoff notify deferred: {interval}min window not "
                 f"elapsed (new={len(findings)})")
        return 0
    lines = [(f"[Grape 交接异常] 新增 {len(findings)} 条链路停摆：agent 自报完成后"
              f"既没交下一棒，也没挂待审核/待澄清。")]
    max_items = _meta_int(_HANDOFF_NOTIFY_MAX_ITEMS_META,
                          _HANDOFF_NOTIFY_DEFAULT_MAX_ITEMS, minimum=1)
    for f in findings[:max_items]:
        try:
            detail = json.loads(f.get("detail") or "{}")
        except Exception:  # noqa: BLE001 - detail 可能是历史脏 JSON，解析失败按空处理
            detail = {}
        lines.append(
            f"- {f.get('repo_key')} {f.get('issue_id')} "
            f"{detail.get('agent_type') or '?'} → {detail.get('target_agent') or '未解析'}"
            f"（{detail.get('reason') or '-'}）")
    if len(findings) > max_items:
        lines.append(f"... 其余 {len(findings) - max_items} 条见 GET /api/patrol/findings")
    lines.append("巡检补偿开启时链路会被自动补发；本通知用于定位「谁漏了交接」。")
    if not _post_webhook_text(hook, "\n".join(lines)):
        _observe_alert("failed")
        return 0
    try:
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value(_HANDOFF_NOTIFY_LAST_META, cur.isoformat())
    except Exception as e:  # noqa: BLE001 - meta 落章失败不影响告警已送达的事实
        log.warning(f"[patrol] handoff notify stamp failed: {e}")
    _observe_alert("sent")
    log.info(f"[patrol] handoff notify sent: {len(findings)} findings")
    return 1


def _stalled_reason_label(reason: str, kind: str = "") -> str:
    """finding → 卡片「停滞原因」文案（Issue #5453）。"""
    if reason == "question_unanswered":
        return "结果含提问但未进入待澄清"
    if reason == "no_handoff_evidence":
        return "未交接（完成后无下一棒/未挂待审核）"
    return {
        "dispatch_stalled": "事件派发卡死（未被认领/派发失败）",
    }.get(str(kind or ""), str(reason or kind or "无有效进展"))


def notify_patrol_findings(findings: list, known: set | None = None,
                           known_episodes: dict | None = None) -> int:
    """把本轮**新增**断链/停滞 findings 推送到 Issue 归属人（Issue #5453）。

    与既有 ``notify_handoff_findings``（webhook 汇总）并存不替代：webhook 面向值守群，
    这里面向「需求提交者」，让 completed 未交接 / 提问未进待澄清在 10 分钟内被感知。
    只推已知集之外的新 finding（同 finding 只提醒一次）；幂等键锚定
    ``stage:episode``（episode=completed_at 或 task_id），恢复后再停重新提醒。
    永不抛出（通知失败不影响巡检结果）。
    """
    if not findings:
        return 0
    if known is None:
        known = _known_task_ids()
        known_episodes = _known_episodes() if known_episodes is None else known_episodes
    new = [f for f in findings
           if not ((f.get("kind"), f.get("task_id")) in known
                   and _episode_already_known(
                       str(f.get("kind") or ""), str(f.get("task_id") or ""),
                       _finding_episode(f), known_episodes))]
    if not new:
        return 0
    seqs = {}
    tids = [str(f.get("task_id") or "") for f in new if f.get("task_id")]
    try:
        if tids:
            seqs = _rt_patrol.task_event_seqs(tids)
    except Exception as e:  # noqa: BLE001 - event_seq 只影响重派按钮，不影响通知
        log.warning(f"[patrol] stalled notify event_seq prefetch failed: {e}")
    sent = 0
    for f in new:
        try:
            repo_key = str(f.get("repo_key") or "")
            issue_id = str(f.get("issue_id") or "")
            if not repo_key or not issue_id:
                continue
            try:
                detail = json.loads(f.get("detail") or "{}")
            except Exception:  # noqa: BLE001 - 历史脏 JSON 按空处理
                detail = {}
            stage = str(detail.get("agent_type") or "")
            try:
                minutes = round(float(detail.get("age_minutes") or 0), 1)
            except (TypeError, ValueError):
                minutes = 0.0
            reason = _stalled_reason_label(str(detail.get("reason") or ""),
                                           str(f.get("kind") or ""))
            question_text = str(detail.get("question_text") or "")
            tid = str(f.get("task_id") or "")
            episode = str(detail.get("completed_at") or tid or "")
            _num = issue_id.lstrip("#")
            retry_url = ""
            seq = int(seqs.get(tid) or f.get("event_seq") or 0)
            if seq > 0:
                try:
                    from src.domains.runtime.handoff_guard import event_detail_url
                    retry_url = event_detail_url(
                        {"repo_key": repo_key, "event_seq": seq})
                except Exception:  # noqa: BLE001
                    retry_url = ""
            text = (f"⏳ 流水线停滞：{repo_key} #{_num}\n"
                    f"- 阶段：{stage or '未知'}\n"
                    f"- 停滞时长：{int(round(minutes))} 分钟\n"
                    f"- 原因：{reason}")
            if question_text:
                text += f"\n- 问题原文：{question_text[:200]}"
            _res = _rt_patrol.dispatch_observability_notification(
                repo_key=repo_key, issue_number=_num, kind="stalled", text=text,
                discriminator=f"{stage}:{episode}", stage=stage,
                stalled_minutes=minutes, reason=reason,
                question_text=question_text, retry_url=retry_url,
                event_url=retry_url)
            # 只有至少一个渠道真正发出才算本轮送达；全失败不得虚报 sent。
            if isinstance(_res, dict) and (_res.get("issue_owner") or _res.get("repo_group")):
                sent += 1
        except Exception as e:  # noqa: BLE001 - 单条通知失败不中断其余
            log.warning(f"[patrol] stalled notify failed task={f.get('task_id')}: {e}")
    return sent


def _observe_alert(result: str) -> str:
    """记一次告警投递结果（A13 可巡检）；指标故障绝不影响巡检主流程。"""
    try:
        from src.kernel.handoff_metrics import observe_alert

        return observe_alert(result)
    except Exception as e:  # noqa: BLE001 - 指标失败不影响巡检
        log.debug(f"[patrol] handoff alert metric skipped: {e}")
        return result


def _fetch_result_texts(task_ids: list, chunk: int = 500) -> dict:
    """按 id 批量回捞 result_text（P1/S45 两段式拉取的阶段 2）。

    阶段 1 只拉轻量列——已知/终态/未超窗任务的 result_text（MEDIUMTEXT，
    2KB+/行）不再随候选拉取；本函数只对幸存候选分块（500/批）回捞。
    单块失败吞掉（S5：缺文本该候选判 "" 走不报口径，不炸整轮）。
    """
    return _rt_patrol.tasks_result_texts(task_ids, chunk)

def _iter_completed_tasks(cutoff: str, chunk: int = 500):
    """keyset 分页流式拉取候选（S49/R20-C / Issue #4355 复合游标）。

    audit 全历史一次 fetchall 的峰值内存=O(全历史行)（万级任务下 Python
    元组对象开销 ~500B/行）；改为游标分页（LIMIT chunk）：每页独立完整查询
    （锁内取页、锁外处理——cursor 不跨锁存活，规避共享连接上并发执行语句的
    迭代语义风险），峰值内存 O(500 行)。分页期间并发插入的新任务由
    INSERT OR IGNORE 幂等兜底（同发现不重插）。

    Issue #4355：runtime 窗分支的游标由「单个 id」改为 `(completed_at, id)`
    二元组，排序与 `idx_tasks_status_completed_id(status, completed_at, id)` 列序
    一致，MySQL 方言另注入 `FORCE INDEX` 兜底；同一 completed_at 的多行靠 id
    次级键推进（游标严格大于上一页尾，不漏不重）。audit 分支（cutoff 空）保持
    id 单调推进的原语义。

    ⚠️ 生产实测（MySQL 8.4，7 天窗 27,828 行 / 全表 124,440 行，巡检 leader 实机）：
      · 本形态：`key=idx_tasks_status_completed_id`，但计划里**仍有 Using filesort**
        （`completed_at`/`status` 是 TEXT 前缀索引 sub_part=191，无法满足排序），
        单页 500 行实测 107.5ms；
      · 原 `id > ? ORDER BY id` 形态：`key=PRIMARY` 区间扫描，单页实测 2.9ms。
      也就是说：AC③ 要求「不再 PRIMARY 区间扫描」与本查询的单页成本是**冲突**的，
      本形态每轮多付 ~6s（56 页 × 107.5ms vs 0.16s）。选它是因为 AC③ 明确指定，
      代价与对比数据见 docs/issue-4355/plan.md §2；若要回到 2.9ms/页，改回
      id 键集即可（无需动索引，索引本就是为探针与状态过滤准备的）。

    不漏不重（Issue #3813 AC⑥）：游标取上一页尾行，同轮内每行恰好访问一次；
    分页窗口内新插入行（排序键小于游标）本轮错过、下轮覆盖，finding 幂等保证
    不丢（S49 原语义保持）。

    批间让步（S54/Issue #3813「单轮不长时间独占」三层模型的最后一层）：
      1. 事件循环：run_patrol_once 整体经 to_thread 卸载（D23，不动）；
      2. DB 车道：每页独立 _any_cursor，锁天然只持「取页」瞬间（S49，不动）；
      3. 批间让步：每拉到一页后调 _scan_batch_yield（默认 time.sleep(0) 让出
         GIL——单库拓扑下同进程等待 db_lock 的 API 线程获得插入机会；长轮次
         可经 meta patrol:scan_yield_ms 调大让步窗口，默认 0 行为不变）。

    ===== Issue #4355：慢扫描的真正成本来源（与分页无关）=====
    单轮 ~100s 的实测分布（同一实机、真实运行库、7 天窗）：候选分页 18 页合计
    126ms（可忽略），而逐候选单行查询占满其余时间——issue_terminal 4,167 次 ×
    4.5ms（18.9s）、l2_downstream_exists 233 次 × 85ms（19.2s，其 SQL 无可用索引
    → type=ALL 扫 13 万行）、structured_handoff_exists 1,662 次 × 1.7ms（2.8s）、
    场景推导 322 次 × 9.6ms（3.1s）。因此本轮修复的主体是轮内批量证据缓存
    （见 _ScanEvidence / _build_evidence），而不是分页 SQL。
    """
    last_id = ""
    last_completed_at = cutoff or ""
    while True:
        # 一页一查询（连接不跨页存活）；D17 存量核对模式走无 cutoff 分支
        rows = _rt_patrol.tasks_completed_page(cutoff, last_id, chunk,
                                              last_completed_at)
        if not rows:
            return
        _scan_batch_yield()   # S54：批间让步（页已到手、锁已释放，处理前让出）
        for row in rows:
            yield row
        last_id = rows[-1][0]
        if cutoff:
            # 复合游标次级键：同 completed_at 的跨页行靠 id 继续推进
            last_completed_at = rows[-1][4] or ""

def _prefilter_completed_tasks(lookback_cutoff_iso: str, known: set,
                               known_episodes: dict | None = None,
                               timings: dict | None = None,
                               timing_key: str = "broken.prefilter") -> list:
    """纯谓词预过滤（Issue #6815：窗口快照一次构建，断链/交接缺失双检测共享）。

    谓词顺序（S47/R19）：已知 episode → PR 订阅 → 缺键 → 未超窗，全部为
    不依赖 result_text 的纯谓词；数据库谓词留在各检测的批量预取之后。
    返回 6 元组幸存候选 (tid, repo_key, issue_id, agent_type, completed_at,
    age_min)。纯谓词零候选时，两检测的行级反查整段跳过——这是空候选轮
    no_handoff 相位的短路条件。
    """
    t_phase = time.time()
    # confirm_minutes 缺键回退默认：单测环境可能 patch 掉部分键，读取必须容错
    confirm_minutes = int(patrol_runtime_config().get("confirm_minutes")
                          or _DEFAULTS["confirm_minutes"])
    prefiltered = []
    for (tid, repo_key, issue_id, agent_type, completed_at) in _iter_completed_tasks(
            lookback_cutoff_iso):
        try:
            if ("broken_chain", tid) in known and _episode_already_known(
                    "broken_chain", tid, completed_at or tid, known_episodes):
                continue  # S31：同一 episode 已落库（含各终态），重扫不再反查
            if _is_pr_subscription_chain(issue_id or ""):
                continue  # D17：PR 订阅链无交棒语义
            if not repo_key or not issue_id:
                continue
            done_dt = _parse_dt(completed_at or "")
            age_min = _minutes_since(done_dt)
            if age_min < 0 or age_min < confirm_minutes:
                continue  # L3：未超窗静默
            prefiltered.append((tid, repo_key, issue_id, agent_type,
                                completed_at, age_min))
        except Exception as e:
            log.warning(f"[patrol] broken-chain prefilter failed task={tid}: {e}")
    if timings is not None:
        timings[timing_key] = int((time.time() - t_phase) * 1000)
    return prefiltered

def detect_broken_chains(lookback_cutoff_iso: str = "", known: set = None,
                          timings: dict = None, known_episodes: dict | None = None,
                          prefiltered: list | None = None,
                          evidence: _ScanEvidence | None = None) -> list[dict]:
    """三层判定断链（Phase 1 只读）。返回 finding 描述列表（不落库，由调用方聚合）。

    known：S31 已知集共享参数（S51/R22——轮内一次拉取、双检测共享引用；
    None=自行拉取，兼容独立调用/旧签名）。语义等价：落库发生在两检测之后
    （run_patrol_once 批量落库），轮内两检测看到同一快照恒成立。

    timings（Issue #4355，可选）：传入 dict 时写入本检测的分段耗时
    （page/prefilter/evidence/prefetch 各毫秒），供 run_patrol_once 汇总成
    单行 `[patrol] scan timing` 日志——实测归因的事实源。

    prefiltered / evidence（Issue #6815，可选）：run_patrol_once 轮内共享的
    窗口快照（纯谓词幸存候选）与批量证据；None=自行预过滤/预取（独立调用/
    旧签名兼容，语义不变）。共享时 broken.prefilter / broken.prefetch 计时
    由调用方写入。
    """
    findings = []
    if known is None:
        known = _known_task_ids()   # S31：已落库 finding 短路逐任务反查
    # S49/R20-C：keyset 分页流式（每页独立查询、锁内取页锁外处理）——
    # P1/S45 的轻量列语义不变（result_text 不随候选拉取，阶段 2 幸存者回捞）
    # 阶段 1 预过滤（全部为不依赖 result_text 的纯谓词）：已知→PR 订阅→缺键→未超窗
    # （S47/R19 谓词顺序：缺键/超窗是零成本纯谓词，数据库谓词放在批量预取之后）
    if prefiltered is None:
        prefiltered = _prefilter_completed_tasks(
            lookback_cutoff_iso, known, known_episodes, timings)
    if not prefiltered:
        # 无候选分支提前退出（Issue #6815）：预过滤为空 → 批量预取/终态短路/
        # 文本回捞/逐条判定全部跳过（共享快照轮次由 run_patrol_once 注入，
        # 预取本也为零查询，空阶段循环不执行）。
        if timings is not None:
            timings["broken.candidates"] = 0
        return findings
    # ===== Issue #4355：轮内批量证据预取（逐候选 N+1 → 常量级分块查询）=====
    # issue 终态 / a2a 事件证据 / 源任务 event_seq / L2 下游 created_at 各批量拉一次；
    # 判定循环仍调 issue_terminal / structured_handoff_exists / l1 / l2 等原函数
    # 入口（可 patch、可单测），命中缓存即零查询，未命中（预取失败）自动回退单行查询。
    if evidence is None:
        t_phase = time.time()
        evidence = _build_evidence(prefiltered)
        if timings is not None:
            timings["broken.prefetch"] = int((time.time() - t_phase) * 1000)
    if timings is not None:
        timings["broken.candidates"] = len(prefiltered)
    # 阶段 1（续）：issue 终态短路（评审五轮修正①：issue 已被人收敛，链已处置）
    t_phase = time.time()
    global _EVIDENCE
    survived = []
    _EVIDENCE = evidence
    try:
        for cand in prefiltered:
            try:
                if issue_terminal(cand[1], cand[2] or ""):
                    continue
                survived.append(cand)
            except Exception as e:
                log.warning(f"[patrol] broken-chain prefilter failed task={cand[0]}: {e}")
        if timings is not None:
            timings["broken.terminal"] = int((time.time() - t_phase) * 1000)
        # 阶段 2：只对幸存候选批量回捞 result_text（短路语义与顺序不变——
        # 全部谓词为纯函数，重排不改变结果集与产出顺序）
        t_phase = time.time()
        texts = _fetch_result_texts([t[0] for t in survived])
        if timings is not None:
            timings["broken.texts"] = int((time.time() - t_phase) * 1000)
        t_phase = time.time()
        for (tid, repo_key, issue_id, agent_type, completed_at, age_min) in survived:
            try:
                raw_text = texts.get(tid) or ""
                next_step = extract_next_step(raw_text)
                # Issue #2050 主触发源：结构化 handoff 引用本任务 event_seq 即视为已交棒，
                # 与结论文本无关（文本只是人工可读的降级格式）。
                if structured_handoff_exists(repo_key, issue_id or "", tid):
                    continue
                target_agent, target_source = resolve_handoff_target(
                    repo_key, issue_id or "", agent_type or "", raw_text)
                # 显式非 a2a 意图（next_step=review 等）/ 流水线终点：保持不报。
                if target_source in (TARGET_SOURCE_NOT_HANDOFF, TARGET_SOURCE_TERMINAL):
                    continue
                if target_agent:
                    if l1_event_exists(repo_key, issue_id, completed_at or "", target_agent):
                        continue  # L1 命中：交棒已发生
                    if l2_downstream_exists(repo_key, issue_id, target_agent, completed_at or "",
                                            _subtask_parent(repo_key, issue_id or "")):
                        continue  # L2 命中：下游任务已出现
                # Issue #2050 兜底判据：文本缺失/仅场景推导的候选才有「通用新段证据」；
                # 原有文本 A2A 候选保持 L1/L2 口径，避免同族场景（#1973/#1948）从可报变漏报。
                if target_source not in (TARGET_SOURCE_TEXT, TARGET_SOURCE_LEGACY_TEXT):
                    if has_newer_issue_event(repo_key, issue_id or "", completed_at or ""):
                        continue  # 已有新段：链在推进
                _reason = ("no_handoff_text" if not next_step
                           else ("handoff_keyword_only" if target_source == TARGET_SOURCE_UNKNOWN
                                 else "handoff_missing"))
                findings.append({
                    "kind": "broken_chain",
                    "task_id": tid,
                    "event_seq": 0,
                    "repo_key": repo_key,
                    "issue_id": issue_id,
                    "detail": json.dumps({
                        "agent_type": agent_type or "",
                        "next_step": next_step,
                        "target_agent": target_agent,
                        "target_source": target_source,
                        "reason": _reason,
                        "completed_at": completed_at or "",
                        "age_minutes": round(age_min, 1),
                        "l1": "miss", "l2": "miss",
                    }, ensure_ascii=False),
                    "suggestion": (
                        f"文本无交棒声明，按场景序推导建议下一棒 → {target_agent}"
                        f"（仅告警，不自动派发，需人工确认）"
                        if target_source == TARGET_SOURCE_PIPELINE else
                        (f"补发交棒 → {target_agent}" if target_agent
                         else "段已完成但下一棒无法唯一确定，人工核对（needs_human）")),
                })
            except Exception as e:
                log.warning(f"[patrol] broken-chain judge failed task={tid}: {e}")
        if timings is not None:
            timings["broken.judge"] = int((time.time() - t_phase) * 1000)
    finally:
        _EVIDENCE = None
    return findings

def _engine_unreachable(runtime_id: int) -> bool:
    """分形态引擎不可达（engine_select.py:103-118 同款规则）：
    远端 credential_id>0 = status!=online 或 last_seen_at 过期；
    本机 cid=0 = 非(installed+healthy)（无心跳语义，禁用远端口径）。
    runtime_id<=0（未绑定）不判死 → 交给时间窗档。
    """
    if not runtime_id or runtime_id <= 0:
        return False
    row = _rt_patrol.read_one_any("runtime_health_bits", (runtime_id,))
    if not row:
        return True  # 引擎行都没了 = 确定性不可达
    cred_id, status, last_seen, installed, healthy = row
    if (cred_id or 0) > 0:
        if (status or "") != "online":
            return True
        if last_seen:
            dt = _parse_dt(last_seen)
            if dt is not None:
                # 评审四轮：心跳新鲜度单源引用平台口径（engine_select，env RUNTIME_STALE_SECONDS）
                from src.domains.runtime.engine.engine_select import _RUNTIME_STALE_SECONDS
                if (datetime.now(timezone.utc) - dt).total_seconds() > _RUNTIME_STALE_SECONDS:
                    return True
        return False
    return not (bool(installed) and bool(healthy))

def _scene_missing(repo_key: str, issue_id: str) -> bool:
    """D12 场景存在性：issue 绑定的场景已不存在 → 确定性"永不调度"。

    scene_id 取 issue_state（get_issue_stage 兼容 issue 表/issue_state 双源）；
    scene_id 为空 → False（不判死）；判定复用 get_pipeline_config
    （四源解析：仓库副本/全局行/市场官方/pipelines.json），**结果 fallback=true
    即"未解析到真实场景"（get_pipeline_config 文档约定：调用方按 fallback 拒绝
    静默回退）——场景已删除/不存在时四源不中、回退 default，正是要抓的形态**。
    """
    if not repo_key or not issue_id:
        return False
    try:
        from src.api.session_store import get_issue_stage
        st = get_issue_stage(repo_key, issue_id) or {}
        scene_id = (st.get("scene_id") or "").strip()
        if not scene_id:
            return False
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config(scene_id, repo_key=repo_key)
        if cfg is None:
            return True
        return bool(cfg.get("fallback"))
    except Exception:
        return False

def detect_no_handoff_tasks(lookback_cutoff_iso: str = "", known: set | None = None,
                            timings: dict | None = None,
                            known_episodes: dict | None = None,
                            prefiltered: list | None = None,
                            evidence: _ScanEvidence | None = None) -> list[dict]:
    """交接缺失（弱信号）：任务完成超确认窗后，整条链彻底停住。

    与 detect_broken_chains 的分工：后者靠 `next_step`/场景序推导目标 agent 再做
    L1/L2 证据核验，agent 连「交给谁」都没写时会退化成「推导不出目标 → 人工核对」
    乃至不报；本检测不依赖 result_text，只认一条硬边界——**任务完成之后，该 issue
    再没有任何流水线事件**，因此能覆盖「自报完成、谁都没交」的批次。

    判定（全部满足才报）：
      1. 任务 completed 且已超 confirm_minutes；
      2. issue 仍非终态（pending_review/awaiting_input/cancelled 都不算缺失）；
      3. 没有任何引用本任务的结构化 handoff 事件；
      4. 任务完成之后没有新的流水线段事件（有=链在推进，可能只是换人接手）。

    只读：落库/去重/通知由 run_patrol_once 统一处理。

    prefiltered / evidence（Issue #6815，可选）：run_patrol_once 轮内共享的
    窗口快照与批量证据（与 detect_broken_chains 共用同一预过滤与同一证据）；
    None=自行预过滤/预取。纯谓词零候选时**相位级短路**：不进入任何行级反查
    （空候选轮若仍逐任务单行查询，整轮耗时被行级反查支配）。有候选时在
    共享证据下判定，批量命中即零查询、未命中回退单行（fail-open 口径与
    断链检测一致）。
    """
    findings: list[dict] = []
    if known is None:
        known = _known_task_ids()
    if prefiltered is None:
        prefiltered = _prefilter_completed_tasks(
            lookback_cutoff_iso, known, known_episodes, timings,
            timing_key="no_handoff.prefilter")
    if not prefiltered:
        # 相位级短路（Issue #6815）：纯谓词零候选 → 无行级反查，直接返回。
        if timings is not None:
            timings["no_handoff.candidates"] = 0
        return findings
    global _EVIDENCE
    _prev_evidence = _EVIDENCE
    if evidence is None:
        evidence = _build_evidence(prefiltered)
    _EVIDENCE = evidence
    try:
        for (tid, repo_key, issue_id, agent_type, completed_at, age_min) in prefiltered:
            try:
                if issue_terminal(repo_key, issue_id):
                    continue  # 已挂待审核/待澄清/收口：属于正常出口
                _native = _native_issue_number(str(issue_id).lstrip("#"))
                _cached = evidence.terminal_status(repo_key, str(_native))
                if _cached is not _MISS:
                    _st = str(_cached or "").strip()
                else:
                    _row = _rt_patrol.read_one_any(
                        "issue_status_by_repo_number", (repo_key, _native))
                    _st = (str(_row[0]).strip() if _row and _row[0] else "")
                if not _st:
                    continue  # 无 issue 行（子任务/已清理）：无从判定，不报
                if structured_handoff_exists(repo_key, issue_id or "", tid):
                    continue  # 结构化交棒已发生
                if has_newer_issue_event(repo_key, issue_id or "", completed_at or ""):
                    continue  # 完成之后有新段事件：链在推进（换人/重派），不判停摆
                # Issue #5453 形态②：结果文本含「向用户提问」但 issue 未进 awaiting_input
                # → 归因 question_unanswered，卡片附问题原文（截断 200 字）。
                _reason = "no_handoff_evidence"
                _question = ""
                try:
                    _rt = _fetch_result_texts([tid]).get(tid, "") or ""
                except Exception:
                    _rt = ""
                if _rt:
                    try:
                        _is_question = bool(_rt_patrol.result_looks_like_question(_rt))
                    except Exception:      # 启发式不可用 → 保守按未交接归因
                        _is_question = False
                    if _is_question:
                        _reason = "question_unanswered"
                        _question = _rt.strip()[:200]
                _detail = {
                    "reason": _reason,
                    "agent_type": agent_type or "",
                    "completed_at": completed_at or "",
                    "age_minutes": round(max(age_min, 0), 1),
                }
                if _question:
                    _detail["question_text"] = _question
                findings.append({
                    "kind": "broken_chain",
                    "task_id": tid,
                    "event_seq": 0,
                    "repo_key": repo_key,
                    "issue_id": issue_id,
                    "detail": json.dumps(_detail, ensure_ascii=False),
                    "suggestion": ("任务已结束且完成后再无任何流水线事件：agent 既没交下一棒、"
                                   "也没挂待审核/待澄清。核对是否漏交接；确需人处置则挂 pending-review"),
                })
            except Exception as e:  # noqa: BLE001 - 单个任务判定失败不中断整轮巡检
                log.warning(f"[patrol] no-handoff judge failed task={tid}: {e}")
    finally:
        _EVIDENCE = _prev_evidence
    if timings is not None:
        timings["no_handoff.candidates"] = len(findings)
    return findings


def detect_zombies(known: set = None) -> list[dict]:
    """running 两档 + queued 确定性归类（Phase 1 只登记/告警，零终态化写——D18）。

    轮内探活缓存（S47/R19）：引擎探活按 runtime_id 去重、场景缺失按
    (repo_key, issue_id) 去重——同 runtime/同 issue 的多任务共享一次查询，
    探活/解析成本从 O(queued 任务数) 收敛到 O(去重键数)。缓存生命周期=
    本轮函数调用（每周期重建，engine 心跳/场景变更下周期自然重判）。
    """
    findings = []
    running_hours = _RUNNING_ZOMBIE_HOURS
    queued_hours = _QUEUED_ZOMBIE_HOURS
    if known is None:
        known = _known_task_ids()   # S31：已落库僵尸 finding 短路引擎/场景探活
    # （S51/R22：run_patrol_once 轮内共享引用，同一集合不再二次全表拉取）
    _rt_probe_cache = {}        # runtime_id -> unreachable
    _scene_probe_cache = {}     # (repo_key, issue_id) -> scene_missing
    running_rows = _rt_patrol.read_all_any("tasks_running_rows")
    queued_rows = _rt_patrol.read_all_any("tasks_queued_rows")
    for (tid, repo_key, issue_id, agent_type, runtime_id, started_at, created_at, stream_ended) in running_rows:
        try:
            if ("zombie_running_signal", tid) in known and int(stream_ended or 0) == 1:
                continue  # S31：同档已落库，重扫不再登记
            if ("zombie_running_window", tid) in known and int(stream_ended or 0) != 1:
                continue  # S31：同档已落库（档位翻转时键不同，仍可重新判定）
            age_min = _minutes_since(_parse_dt((started_at or created_at) or ""))
            if int(stream_ended or 0) == 1:
                findings.append({
                    "kind": "zombie_running_signal", "task_id": tid, "event_seq": 0,
                    "repo_key": repo_key or "", "issue_id": issue_id or "",
                    "detail": json.dumps({"tier": "deterministic", "stream_ended": 1,
                                          "age_minutes": round(max(age_min, 0), 1)}, ensure_ascii=False),
                    "suggestion": "终信号已到状态未流转：Phase 3 终态化候选（走 scheduler 通道，勿在 patrol 写终态）",
                })
            elif age_min >= running_hours * 60:
                findings.append({
                    "kind": "zombie_running_window", "task_id": tid, "event_seq": 0,
                    "repo_key": repo_key or "", "issue_id": issue_id or "",
                    "detail": json.dumps({"tier": "low-confidence", "stream_ended": 0,
                                          "age_minutes": round(age_min, 1)}, ensure_ascii=False),
                    "suggestion": "无信号超窗：低置信登记，供 Phase 3 时长分布分析",
                })
        except Exception as e:
            log.warning(f"[patrol] zombie-running judge failed task={tid}: {e}")
    for (tid, repo_key, issue_id, agent_type, runtime_id, created_at) in queued_rows:
        try:
            if ("zombie_queued_dead", tid) in known or ("zombie_queued_window", tid) in known:
                continue  # S31：queued 两档均已落库（引擎/场景探活每周期省一次）
            age_min = _minutes_since(_parse_dt((created_at) or ""))
            # 引擎不可达只判一次（同一条件复用，避免双倍查询）；
            # 轮内字典缓存（S47/R19）：同 runtime 多任务 / 同 (repo,issue) 多任务
            # 共享一次探活与场景解析——跨任务 N+1 收敛为按去重键 O(distinct)
            rt_key = int(runtime_id or 0)
            if rt_key not in _rt_probe_cache:
                _rt_probe_cache[rt_key] = _engine_unreachable(rt_key)
            _unreachable = _rt_probe_cache[rt_key]
            scene_key = (repo_key or "", issue_id or "")
            if scene_key not in _scene_probe_cache:
                _scene_probe_cache[scene_key] = _scene_missing(*scene_key)
            _scene_gone = _scene_probe_cache[scene_key]
            if _unreachable or _scene_gone:
                findings.append({
                    "kind": "zombie_queued_dead", "task_id": tid, "event_seq": 0,
                    "repo_key": repo_key or "", "issue_id": issue_id or "",
                    "detail": json.dumps({"tier": "deterministic", "runtime_id": runtime_id or 0,
                                          "cause": "engine_unreachable" if _unreachable else "scene_missing",
                                          "age_minutes": round(max(age_min, 0), 1)}, ensure_ascii=False),
                    "suggestion": "引擎不可达或场景已不存在：永不调度，人工处置（重绑/取消）",
                })
            elif age_min >= queued_hours * 60:
                findings.append({
                    "kind": "zombie_queued_window", "task_id": tid, "event_seq": 0,
                    "repo_key": repo_key or "", "issue_id": issue_id or "",
                    "detail": json.dumps({"tier": "window", "age_minutes": round(age_min, 1)}, ensure_ascii=False),
                    "suggestion": "引擎在线但超 24h 未调度：登记观察",
                })
        except Exception as e:
            log.warning(f"[patrol] zombie-queued judge failed task={tid}: {e}")
    return findings

# Issue #2327：A2A 事件派发卡死巡检（两形态 + 可区分 reason）。
_DISPATCH_STALL_REASON_NO_RUNTIME = "no_runtime_unclaimed"
_DISPATCH_STALL_REASON_QUEUE_TIMEOUT = "queue_timeout_unclaimed"
_DISPATCH_STALL_REASON_DISPATCH_FAILED = "dispatch_failed"

_QUEUE_TIMEOUT_MARKERS = ("排队超时", "未被认领", "queue_timeout", "unclaimed")
_QUEUE_TIMEOUT_CODES = ("a2a_queue_dispatch_failed", "a2a_queue_dispatch_exception")
_DISPATCH_FAILED_CODES = ("dispatch_failed", "a2a_dispatch_failed", "a2a_dispatch_exception")


def dispatch_stall_seconds() -> int:
    """派发静默阈值（meta 可调；默认复用平台既有 queued 老化窗）。

    默认值单一来源：runtime 域 `patrol_dispatch_stall_threshold_seconds()`
    → `engine/service._STALE_QUEUED_THRESHOLD`（env `HEALTH_STALE_QUEUED_THRESHOLD`，
    默认 120s，Issue #134 已定义「queued 超龄即视为卡住」的口径）。
    下限 = 2×引擎心跳（15s），短于此仍在心跳/认领正常抖动内。
    """
    return _meta_int(_DISPATCH_STALL_META,
                     _rt_patrol.patrol_dispatch_stall_threshold_seconds(),
                     minimum=_DISPATCH_STALL_MIN_SECONDS)


def _dispatch_stall_reason(status: str, result: str, payload_raw: str):
    """归类失败事件 reason（返回 None = 非本规则覆盖的失败）。"""
    payload = {}
    try:
        payload = json.loads(payload_raw or "{}") if payload_raw else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    diag = payload.get("_fail_diag") if isinstance(payload.get("_fail_diag"), dict) else {}
    code = str(diag.get("code") or "")
    text = f"{result or ''}"
    if code in _DISPATCH_FAILED_CODES or "[dispatch_failed]" in text or "[a2a_dispatch_failed]" in text:
        return _DISPATCH_STALL_REASON_DISPATCH_FAILED
    if code in _QUEUE_TIMEOUT_CODES or any(m in text for m in _QUEUE_TIMEOUT_MARKERS):
        return _DISPATCH_STALL_REASON_QUEUE_TIMEOUT
    return None


def detect_dispatch_stalled(lookback_cutoff_iso: str = "", known: set = None) -> list[dict]:
    """Issue #2327：检测 A2A 事件派发卡死（三种 reason 可区分）。

    - 形态一（静默）：`status=running AND runtime 空 AND 无任何 agent_tasks 行`
      超静默窗 → reason=no_runtime_unclaimed。判据必须是「没有任务行」——
      广播池任务的 runtime 本来就由认领方回填，排队期间恒空（含引擎满槽的
      正常容量等待），只看 runtime 空会把正常排队判成故障。
    - 形态二（排队超时）：`status=failed` 且失败语义=未被认领/排队超时
      → reason=queue_timeout_unclaimed；
    - 兜底失败：handoff 有界重派后标记 `dispatch_failed` → reason=dispatch_failed。

    取数走 runtime 域具名查询（`_rt_patrol.read_all_any`，三库拓扑安全）；
    时间窗在 Python 侧用 `_parse_dt` 比较——events.created_at 是空格格式且
    sqlite=UTC / mysql=CST，SQL 字符串比 cutoff 会漏扫或错判。audit 模式
    （cutoff 传空串）按全历史扫描。
    只读检测（零终态写）：所有 finding 由 run_patrol_once 统一落库去重。
    """
    findings = []
    if known is None:
        known = _known_task_ids()
    threshold = dispatch_stall_seconds()
    cutoff_dt = _parse_dt(lookback_cutoff_iso) if lookback_cutoff_iso else None
    rows = []
    try:
        rows += _rt_patrol.read_all_any("patrol_a2a_unclaimed_rows")
        rows += _rt_patrol.read_all_any("patrol_a2a_failed_dispatch_rows")
    except Exception as e:
        # 不静默：巡检少一路数据必须留痕（三库拓扑/缺表/限流都走这里）
        log.warning(f"[patrol] dispatch-stalled scan failed: {e}")
        return findings
    for (seq, repo_key, issue_id, agent_type, status, runtime, result,
         payload_raw, created_at, started_at, completed_at) in rows:
        try:
            _tid = f"event:{seq}"
            if ("dispatch_stalled", _tid) in known:
                continue
            if cutoff_dt is not None:
                _created_dt = _parse_dt((created_at or started_at) or "")
                if _created_dt is not None and _created_dt < cutoff_dt:
                    continue
            if status == "running":
                if str(runtime or "").strip():
                    continue
                age_min = _minutes_since(_parse_dt((created_at or started_at) or ""))
                if age_min * 60 < threshold:
                    continue
                reason = _DISPATCH_STALL_REASON_NO_RUNTIME
                detail = {
                    "reason": reason,
                    "status": "running",
                    "runtime": "",
                    "has_agent_task": False,
                    "agent_type": agent_type or "",
                    "age_minutes": round(max(age_min, 0), 1),
                }
                suggestion = ("A2A 事件 running 但 runtime 为空且无 agent_tasks 行（未派发成功）："
                              "核对派发是否经 run_a2a_dispatch 选引擎入队；必要时人工 redispatch")
            else:
                reason = _dispatch_stall_reason(status, result, payload_raw)
                if not reason:
                    continue
                age_min = _minutes_since(_parse_dt((completed_at or created_at) or ""))
                detail = {
                    "reason": reason,
                    "status": "failed",
                    "agent_type": agent_type or "",
                    "age_minutes": round(max(age_min, 0), 1),
                }
                if reason == _DISPATCH_STALL_REASON_QUEUE_TIMEOUT:
                    suggestion = ("A2A 事件排队超时未被认领（如 900s 硬窗口）："
                                  "检查引擎绑定/健康与认领链路，人工 redispatch 兜底")
                else:
                    suggestion = ("跨流水线 A2A 派发失败（dispatch_failed）："
                                  "查看事件 result 诊断，修复引擎可用性后人工重派")
            findings.append({
                "kind": "dispatch_stalled",
                "task_id": _tid,
                "event_seq": int(seq or 0),
                "repo_key": repo_key or "",
                "issue_id": issue_id or "",
                "detail": json.dumps(detail, ensure_ascii=False),
                "suggestion": suggestion,
            })
        except Exception as e:
            log.warning(f"[patrol] dispatch-stalled judge failed seq={seq}: {e}")
    return findings

def derive_stalled_issues(broken: list[dict]) -> list[dict]:
    by_issue: dict[tuple, list[dict]] = {}
    for f in broken:
        by_issue.setdefault((f["repo_key"], f["issue_id"]), []).append(f)
    stalled = []
    for (repo_key, issue_id), items in by_issue.items():
        stalled.append({
            "kind": "stalled_issue", "task_id": "", "event_seq": 0,
            "repo_key": repo_key, "issue_id": issue_id,
            "detail": json.dumps({"broken_task_ids": [i["task_id"] for i in items],
                                  "view": "issue-aggregate of broken_chain"}, ensure_ascii=False),
            "suggestion": items[0].get("suggestion") or "",
        })
    return stalled

_RETENTION_META = "patrol:findings_retention_days"

_RETENTION_DEFAULT_DAYS = 90

# 只清理终态且不再驱动任何动作的状态。open/claiming 是活性工作队列；
# needs_human 是未决人工信号（删了=丢线索，零危害口径），均永不清理。
_TERMINAL_RETENTION_STATUSES = ("dismissed", "false_positive", "compensated",
                                "permanent_failure")

# S40：慢扫描告警阈值（ms）——模块常量（无调参决策依据前不进 meta，
# 与 _LOOKBACK_RUNTIME_DAYS 同款纪律）；命中=告警不熔断。
_SLOW_SCAN_WARN_MS = 30000

# ===== Issue #3813 / S54：巡检扫描批间让步（AC⑥「单轮不长时间独占」的第三层）=====
# meta 键 patrol:scan_yield_ms：completed 候选键集分页的批间让步毫秒数。
# 默认 0（time.sleep(0)，行为不变）；大库长轮次灰度时可调大（如 5-20ms）给同进程
# DB 竞争者更多喘息。0 也是合法值（minimum=0），与 confirm/interval 的正数口径不同。
# （三层让出模型：①事件循环=to_thread 卸载，D23 已建；②DB 车道=每页独立
#  _any_cursor，S49 已建；③本层=批间让步，3813 新增。）
_SCAN_YIELD_META = "patrol:scan_yield_ms"

def scan_yield_seconds() -> float:
    """批间让步秒数（meta 真源，每批一次读取；坏值回落 0 并告警）。"""
    return _meta_int(_SCAN_YIELD_META, 0, minimum=0) / 1000.0

def _scan_batch_yield():
    """键集分批批间让步（独立函数而非内联 time.sleep：单点可测——测试 patch
    计数断言批间调用次数；meta 读频可控——每批一次，500 行/批成本可忽略）。"""
    _seconds = scan_yield_seconds()
    time.sleep(_seconds if _seconds > 0 else 0)

# ===== Issue #3813 / S53：候选为空前置短路（AC③）=====
# 探针顺序 cheap-first：一旦任一路命中立即返回 True（后续路不再探）。
# 五路全部为 LIMIT 1 有界索引查询（新复合索引支撑，EXPLAIN type != ALL）——
# 零候选轮次的查询数=5（常量级），known-set 全表拉取 / 逐行判定 / 落库 /
# TTL 清理全部短路跳过（见 _run_patrol_once_inner）。
def _scan_probes(cutoff: str) -> list:
    """五路候选探针的 (label, 具名查询, 绑定参数)——顺序 cheap-first。

    cutoff 空（audit 档）时 completed 路走无窗的 tasks_probe_completed_all：
    不得把 runtime 窗下推进探针（下推=漏候选=静默漏扫）。

    Issue #4355：completed 路的 SQL 是**无排序**的
    `WHERE status='completed' AND completed_at > ? LIMIT 1`（复审 Optional ④：
    存在性判定对排序零信息量，而 TEXT 前缀索引满足不了 `ORDER BY completed_at, id`，
    排序在 MySQL 下等于整窗 filesort 取 1 行；无排序即索引区间首行即停），
    绑定参数因此只剩窗口起点一个。
    """
    if cutoff:
        first = ("completed_cutoff", "tasks_probe_completed_cutoff", (cutoff,))
    else:   # audit 档：全历史无窗（不得把 runtime 窗下推进探针=漏候选）
        first = ("completed_all", "tasks_probe_completed_all", ("",))
    return [first,
            ("running", "tasks_probe_running", ()),
            ("queued", "tasks_probe_queued", ()),
            ("unclaimed", "events_probe_unclaimed", ()),
            ("failed_dispatch", "events_probe_failed_dispatch", ())]

def _scan_probe_has_candidates(cutoff: str, timings: dict = None) -> bool:
    """候选存在性探针：completed 窗内首页 / running / queued / 两形态 a2a 事件。

    timings：可选分查询计时容器（Issue #4355 M1）——每路已执行的探针写入
    ``label -> 毫秒``；未执行的后续路不写（cheap-first 命中即返回）。
    传入 None 时零额外开销（计时是观测面，不反压判定语义）。

    fail-open 铁律（S53）：任一路探针异常 → 返回 True（判定失败=有候选），
    短路静默漏扫是被禁止的失败形态（与 dispatch 检测的容错口径一致）；
    该路异常即结束探针面（不再探后续路），整面判失败同样 fail-open。
    """
    try:
        for label, name, params in _scan_probes(cutoff):
            started = time.time()
            try:
                hit = _rt_patrol.read_one_any(name, params) is not None
            finally:
                if timings is not None:
                    timings[label] = int((time.time() - started) * 1000)
            if hit:
                return True
    except Exception as e:
        # 探针面整体异常（缺表/拓扑断连）→ fail-open 全量路径，日志留痕
        log.warning(f"[patrol] scan probe failed (fail-open to full scan): {e}")
        return True
    return False

def _fmt_scan_timings(timings: dict) -> str:
    """分查询计时行内格式化（Issue #4355 M1）：`label=NNms ...`，空则不输出。"""
    return " ".join(f"{k}={v}ms" for k, v in (timings or {}).items())

# ===== Issue #3813 / S55：慢扫描采样日志（AC⑤ 脱敏 + 限频）=====
# 采样对象=五路候选查询（36-42s 固定成本主源）；known-set 有 S53 短路 + covering
# 索引后不再采样。限频窗：同窗内第二次采样直接返回空（防告警风暴 16 次/小时×
# 每轮 5 条 EXPLAIN 的日志放大——Spec「限频采样」决策）。
_EXPLAIN_SAMPLE_WINDOW_SECONDS = 600
_EXPLAIN_SAMPLE_LINE_MAX = 240
_EXPLAIN_SAMPLE_STATE: dict = {"ts": 0.0}

# 采样参数用占位常量（cutoff 空串/空游标/LIMIT 1）：EXPLAIN 只取执行计划、
# 不回数据行，计划形状不受参数值影响——参数无需携带真实数据，零字面量泄漏面。
_PROBE_SAMPLE_CALLS = (
    # Issue #4355：分页语句的游标已成 (completed_at, id) 复合二元组 + 窗口谓词
    # （5 个占位符：cutoff / 游标 completed_at ×2 / 游标 id / LIMIT）
    ("tasks_completed_page_cutoff", ("", "", "", "", 1)),
    ("tasks_running_rows", ()),
    ("tasks_queued_rows", ()),
    ("patrol_a2a_unclaimed_rows", ()),
    ("patrol_a2a_failed_dispatch_rows", ()),
)

def _sanitize_sql_literals(sql: str) -> str:
    """采样 SQL 脱敏（AC⑤）：字面量→?，保留 SQL 形状。

    单引号字符串（含转义折叠）与裸数字统一替换为 ``?``——日志里只留查询
    形状，不落任何参数值（repo_key/issue_id/时间戳等数据字段零泄漏）。
    """
    out = re.sub(r"'(?:[^']|'')*'", "?", sql or "")
    out = re.sub(r"\b\d+\b", "?", out)
    return out

def _slow_scan_explain_samples() -> list:
    """慢扫描采样行（脱敏 SQL + 执行计划摘要）；限频窗内返回 []。

    单条采集失败吞掉继续（S5 口径）；全部失败返回空列表（采样是观测面，
    绝不反压扫描主路径）。EXPLAIN 结果整行 str() 后限长——MySQL 多列与
    SQLite detail 列统一处理，不在 DB 层解释计划（保持事实原样给人工判读）。
    """
    now = time.time()
    if now - _EXPLAIN_SAMPLE_STATE["ts"] < _EXPLAIN_SAMPLE_WINDOW_SECONDS:
        return []
    _EXPLAIN_SAMPLE_STATE["ts"] = now
    lines = []
    for name, params in _PROBE_SAMPLE_CALLS:
        try:
            # 采样参数是计划形状常数（窗起点/空游标/单行），无数据泄漏面；
            # EXPLAIN 不回数据行，但计划 detail 可能内嵌 WHERE 常量——计划同样脱敏。
            shape = _sanitize_sql_literals(_rt_patrol.named_query_sql(name))
            plan_rows = _rt_patrol.explain_named_query(name, params)
            plan = _sanitize_sql_literals(
                " | ".join(str(col) for row in plan_rows for col in row))
            lines.append(
                f"query={name} shape={shape[:120]} "
                f"plan={plan[:_EXPLAIN_SAMPLE_LINE_MAX]}".rstrip())
        except Exception as e:
            lines.append(f"query={name} explain failed: {str(e)[:80]}")
    return lines

def cleanup_terminal_findings(retention_days: int = -1) -> int:
    """删除超过保留期的终态 findings 行（R11/D21）。

    - retention_days<0 时读 meta（patrol:findings_retention_days，默认 90；
      0=显式永不清理；坏值回落默认并告警，口径同 _meta_int）
    - 只删 _TERMINAL_RETENTION_STATUSES 状态、updated_at 非空且早于 cutoff 的行
    - 返回删除行数（入 run_patrol_once 回执与日志，审计可对账）
    """
    if retention_days < 0:
        retention_days = _meta_int(_RETENTION_META, _RETENTION_DEFAULT_DAYS,
                                   minimum=0)
    if retention_days == 0:
        return 0
    cutoff = datetime.fromtimestamp(
        time.time() - retention_days * 86400, tz=timezone.utc).isoformat()
    try:
        return _mgmt_patrol.patrol_findings_delete_terminal(_TERMINAL_RETENTION_STATUSES, cutoff)
    except Exception as e:
        log.warning(f"[patrol] findings retention cleanup failed: {e}")
        return 0

class PatrolScanInProgress(RuntimeError):
    """single-flight 闸（S41/R16，全入口）：一轮扫描已在执行（自动轮/手动轮任一入口）。"""

_scan_gate_lock = threading.Lock()

_scan_gate_busy = False

def filter_delivered_findings(findings: list, baseline_branch: str = "",
                              cache: dict | None = None) -> list:
    """剔除「已交付」Issue 的停滞/断链 finding。

    已合入且 merge commit 在基线祖先链的 Issue 不再进入停滞判定与补派。查询按
    ``(repo_key, issue_id)`` 单次缓存，同一 Issue 多个 finding 不重复查询；PR 列表
    按 ``repo_key`` 单次拉取，跨 Issue 复用，避免状态枚举带来 N+1。无法判定 /
    查询失败按未交付保留，照常补。
    """
    from src.domains.runtime.issue_closed_autoclose import (
        classify_issue_delivery,
        resolve_delivery_baseline_branch,
        DELIVERY_STATUS_DELIVERED,
        DELIVERY_STATUS_UNKNOWN,
    )

    if not findings:
        return findings
    cache = cache if cache is not None else {}
    prs_by_repo: dict = {}

    def _prs(repo_key: str):
        if repo_key not in prs_by_repo:
            try:
                from src.domains.runtime.issues_center import _pr_vcs_client
                client = _pr_vcs_client(repo_key)
                prs_by_repo[repo_key] = client.list_prs(state="all") if client else None
            except Exception as e:  # noqa: BLE001 - 查询失败不据此判未交付
                log.warning(f"[patrol] delivery pr query failed {repo_key}: {e}")
                prs_by_repo[repo_key] = None
        return prs_by_repo[repo_key]

    kept = []
    baseline_cache: dict = {}
    for f in findings:
        repo_key = f.get("repo_key") or ""
        issue_id = f.get("issue_id") or ""
        bck = (repo_key, issue_id)
        if bck not in baseline_cache:
            baseline_cache[bck] = resolve_delivery_baseline_branch(
                repo_key, issue_id, explicit=baseline_branch)
        baseline = baseline_cache[bck]
        if not baseline:
            kept.append(f)
            continue
        key = (repo_key, str(issue_id).strip())
        if key not in cache:
            try:
                cache[key] = classify_issue_delivery(
                    repo_key, issue_id, baseline, prs=_prs(repo_key)).get("status")
            except Exception as e:  # noqa: BLE001 - 查询失败不据此判未交付
                log.warning(f"[patrol] delivery classify failed "
                            f"{repo_key}/{issue_id}: {e}")
                cache[key] = DELIVERY_STATUS_UNKNOWN
        if cache[key] == DELIVERY_STATUS_DELIVERED:
            log.info(f"[patrol] skip stalled finding: delivered "
                     f"repo={repo_key} issue={issue_id}")
            continue
        kept.append(f)
    return kept


def run_patrol_once(mode: str = "") -> dict:
    """单轮巡检（Phase 1 只读）。mode 覆盖全局 LOOKBACK 档（audit=全历史）。

    全入口 single-flight 闸（S41/R16）：路由层 _scan_in_flight 只挡手动轮对手动轮，
    自动轮与手动轮并发时两轮全表扫描互踩 db_lock——闸下沉到本函数（线程安全），
    所有入口共用；在跑时抛 PatrolScanInProgress（调用方区分语义：自动轮记
    skip 日志不退避，手动轮 409）。
    """
    global _scan_gate_busy
    with _scan_gate_lock:
        if _scan_gate_busy:
            raise PatrolScanInProgress("patrol scan already in flight")
        _scan_gate_busy = True
    try:
        return _run_patrol_once_inner(mode)
    finally:
        with _scan_gate_lock:
            _scan_gate_busy = False

def _run_patrol_once_inner(mode: str) -> dict:
    t0 = time.time()
    mode = mode or patrol_runtime_config()["lookback_mode"]
    if mode == "audit":
        cutoff = ""
    else:
        days = _LOOKBACK_RUNTIME_DAYS
        cutoff = datetime.fromtimestamp(
            time.time() - days * 86400, tz=timezone.utc).isoformat()
    # S53/Issue #3813（AC③）：候选为空前置短路——五路 LIMIT 1 有界探针全空时，
    # 本轮不做任何行级查询：known-set 全表拉取（O(findings)）、断链/僵尸/派发
    # 三检测的逐行判定与反查、finding 落库、TTL 清理全部跳过。零候选轮次的
    # 查询数=探针 5 条（常量级，EXPLAIN type != ALL 可证）。
    # TTL 清理被跳过的安全性：findings 只由候选产生，零候选轮 findings 集恒定
    # 不膨胀；过期终态行的清理延迟到下一个有候选轮（DELETE 按 cutoff 一次清
    # 齐，天级粒度无感）——漏清理不丢数据、延迟可接受。
    # 探针 fail-open（_scan_probe_has_candidates 内铁律）：探针异常走全量路径。
    # Issue #4355 M1：分查询计时——100s 必须先归因到具体语句，不能只凭 EXPLAIN 猜。
    probe_timings: dict = {}
    if not _scan_probe_has_candidates(cutoff, probe_timings):
        duration_ms = int((time.time() - t0) * 1000)
        log.info(f"[patrol] scan short-circuited: zero candidates "
                 f"(probes=5 constant, 0 row-level queries); "
                 f"duration={duration_ms}ms phases=[{_fmt_scan_timings(probe_timings)}]")
        # S40 告警在短路轮同样成立：常量级探针若仍超阈值，说明探针本身退化为
        # 大范围扫描（索引失效/优化器计划漂移）——那正是要暴露的异常，禁止静默。
        if duration_ms > _SLOW_SCAN_WARN_MS:
            log.warning(f"[patrol] slow scan: duration={duration_ms}ms > "
                        f"{_SLOW_SCAN_WARN_MS}ms threshold (candidates=0, "
                        f"short-circuited); check patrol probe indexes "
                        f"(idx_events_type_status_seq / idx_tasks_status_completed_id); "
                        f"phases=[{_fmt_scan_timings(probe_timings)}]")
        return {"broken": 0, "zombie": 0, "stalled": 0, "inserted": 0,
                "purged": 0, "duration_ms": duration_ms}
    # ===== Issue #4355 M1：分查询计时（归因事实源 + 验收证据）=====
    # 两级粒度：本轮各阶段（known/检测/落库/清理）与断链检测内部各段
    # （prefilter/prefetch/terminal/texts/judge，由 detect_broken_chains 回填）。
    # 「100s 花在哪」必须由日志读出，不能只凭 EXPLAIN 猜（AC②）。
    phase_timings: dict = dict(probe_timings)

    def _timed(label: str, fn, *args):
        """分段计时（Issue #4355 M1）：耗时写 phases，返回值原样透传。"""
        started = time.time()
        try:
            return fn(*args)
        finally:
            phase_timings[label] = int((time.time() - started) * 1000)

    known = _timed("known_set", _known_task_ids)   # S51/R22：轮内一次拉取，双检测共享引用
    known_episodes = _timed("known_episodes", _known_episodes)   # Issue #5453：episode 维度去重
    # Issue #6815：窗口快照一次构建，断链/交接缺失双检测共享——纯谓词预过滤只
    # 分页一遍、批量证据只预取一遍；计时键沿用 broken.prefilter /
    # broken.prefetch，零候选与 N 候选轮均可断言。
    prefiltered = _timed("broken.prefilter", _prefilter_completed_tasks,
                         cutoff, known, known_episodes)
    evidence = _timed("broken.prefetch", _build_evidence, prefiltered)
    broken = _timed("broken_chain", lambda: detect_broken_chains(
        cutoff, known, timings=phase_timings, known_episodes=known_episodes,
        prefiltered=prefiltered, evidence=evidence))
    zombies = _timed("zombie", detect_zombies, known)
    dispatch_stalled = _timed("dispatch_stalled", detect_dispatch_stalled, cutoff, known)   # Issue #2327
    # 交接缺失（弱信号）：完成后再无任何事件=彻底停摆；与断链检测同 kind 共用去重。
    no_handoff = _timed("no_handoff", lambda: detect_no_handoff_tasks(
        cutoff, known, timings=phase_timings, known_episodes=known_episodes,
        prefiltered=prefiltered, evidence=evidence))
    # Issue #6483：已合入基线的 Issue 不再产生停滞/断链 finding，避免重复补派唤醒。
    _delivery_cache: dict = {}
    broken = filter_delivered_findings(broken, cache=_delivery_cache)
    no_handoff = filter_delivered_findings(no_handoff, cache=_delivery_cache)
    zombies = filter_delivered_findings(zombies, cache=_delivery_cache)
    dispatch_stalled = filter_delivered_findings(dispatch_stalled, cache=_delivery_cache)
    stalled = derive_stalled_issues(broken) + dispatch_stalled
    inserted = _timed("insert", insert_findings_batch, broken + no_handoff + zombies + stalled)   # S48/R20-A：批量攒批+单块单 commit
    purged = _timed("purge", cleanup_terminal_findings)   # R11/D21：终态行 TTL 随轮执行（0=关闭）
    # 交接异常飞书通知：只推本轮「新增」断链（known 集合=已落库的 (kind, task_id)），
    # 已存在的 finding 不重复告警；间隔窗与推送失败都不影响扫描结果（函数内部兜底）。
    try:
        _new_broken = [f for f in (broken + no_handoff)
                       if (f.get("kind"), f.get("task_id")) not in known]
        _timed("handoff_notify", notify_handoff_findings, _new_broken)
    except Exception as e:  # noqa: BLE001 - 通知失败不影响本轮扫描结果
        log.warning(f"[patrol] handoff notify skipped: {e}")
    # Issue #5453：新增断链/停滞 findings 直接送达 Issue 归属人 IM（与 webhook 并存）。
    try:
        _timed("stalled_user_notify", notify_patrol_findings,
               broken + no_handoff + dispatch_stalled, known, known_episodes)
    except Exception as e:  # noqa: BLE001 - 用户通知失败不影响扫描结果
        log.warning(f"[patrol] stalled user notify skipped: {e}")
    duration_ms = int((time.time() - t0) * 1000)
    log.info(f"[patrol] scan done: broken={len(broken)} zombie={len(zombies)} "
             f"stalled={len(stalled)} dispatch_stalled={len(dispatch_stalled)} "
             f"inserted={inserted} purged={purged} duration={duration_ms}ms "
             f"phases=[{_fmt_scan_timings(phase_timings)}]")
    # S40/R15：慢扫描告警（F 项落地——检测+报告零危害口径）：duration 超阈值
    # 即告警不熔断（阈值拍太紧=告警噪音，太松=无感；30s=约 60× 当前实测上界，
    # 命中即说明量级变化需复核索引/短路健康度）。
    if duration_ms > _SLOW_SCAN_WARN_MS:
        # S40 告警行逐字保留（Loki 查询口径 `{service_name="grape-mgmt"} |= "slow scan"` 兼容）；
        # Issue #4355 的归因数据走紧随其后的 phases 行（不改告警本体）。
        log.warning(f"[patrol] slow scan: duration={duration_ms}ms > "
                    f"{_SLOW_SCAN_WARN_MS}ms threshold (candidates={len(broken) + len(zombies)}); "
                    f"check S31 known-set short-circuit and event/task indexes")
        log.warning(f"[patrol] slow scan phases: duration={duration_ms}ms "
                    f"[{_fmt_scan_timings(phase_timings)}]")
        # S55/Issue #3813（AC⑤）：慢扫描采样——脱敏 SQL 形状 + EXPLAIN 计划摘要，
        # 限频（默认 600s 窗，见 _slow_scan_explain_samples）防告警风暴下的日志放大。
        for _sample in _slow_scan_explain_samples():
            log.warning(f"[patrol] slow scan sample: {_sample}")
    return {"broken": len(broken), "zombie": len(zombies), "stalled": len(stalled),
            "inserted": inserted, "purged": purged, "duration_ms": duration_ms}

async def patrol_loop():
    """巡检主循环（仿 scheduler：全程 try/except + 退避，异常绝不外溢）。

    巡检功能本身默认启用；参数运行真源=DB meta（集群共享，每周期重读，改即生效）；
    文件配置仅首次启动 seed 进 meta（此后以表为准）。
    """
    _seed_meta_from_file()
    rc = patrol_runtime_config()
    log.info(f"Patrol loop started (interval={rc['interval_seconds']}s, "
             f"confirm={rc['confirm_minutes']}min, mode={rc['lookback_mode']}, "
             f"compensate={rc['compensate_enabled']}; 真源=DB meta，每周期重读)")
    backoff = 10
    while True:
        try:
            rc = patrol_runtime_config()   # 每周期重读：meta 改值即时生效（含 interval）
            # 首轮立即执行（先干活后睡）：启动后不等首个 interval 才出第一份清单
            # 评审十四轮修正②（S27）：选主是总闸——非主实例直接 skip 整轮动作
            # （reclaim/compensate/scan），与设计 §二"谓词选主 → 非主 skip"对齐。
            # 原实现 reclaim/compensate 在选主判定之前执行，多机部署下每台
            # 都跑补偿批处理（ClaimHandler rowcount + 幂等键兜住不双发，但重复
            # 扫描/日志/DB 压力与设计意图不符）。
            if claim_patrol_leader(_hostname(), rc["interval_seconds"]):
                # claiming 孤儿回收是无条件卫生操作（补偿总闸关闭也要回收，
                # 否则孤儿滞留 claiming——开关重开后前无人捞）。原实现埋在
                # compensate_open_findings 里被开关门控，实测开关关闭时孤儿不回收。
                try:
                    from src.api.patrol_compensate import reclaim_stale_claimings
                    # D23 收尾（S42/R16）：reclaim 也是持 db_lock 的表扫描同步段，
                    # 与 run_patrol_once 同款经 to_thread 卸载出事件循环。
                    await asyncio.to_thread(reclaim_stale_claimings)
                except Exception as e:
                    log.warning(f"[patrol] claiming recycle failed: {e}")
                try:
                    from src.domains.runtime.issues_center import (
                        reconcile_done_stage_inconsistency)
                    _healed = await asyncio.to_thread(reconcile_done_stage_inconsistency)
                    if _healed:
                        log.info(f"[patrol] done-stage reconcile: healed {_healed}")
                except Exception as e:
                    log.warning(f"[patrol] done-stage reconcile failed: {e}")
                if rc["compensate_enabled"]:
                    # Phase 2（D20 责任链）：补偿执行者独立模块，懒加载（开关关=零 import 开销）
                    try:
                        from src.api.patrol_compensate import compensate_open_findings
                        counts = await compensate_open_findings()
                        if counts:
                            log.info(f"[patrol] compensate round: {counts}")
                    except Exception as e:
                        log.warning(f"[patrol] compensate round failed: {e}")
                # D23（实现后审计）：run_patrol_once 是持 db_lock 的同步全表扫描，
                # 裸调会卡住整个事件循环——经 asyncio.to_thread 卸载（DB 车道竞争
                # 仍在，但 API 事件循环不再被整轮冻结）。
                # Issue #1667：排队 A2A 滞留兜底对账（终态旁路/竞态窗口的最终防线）。
                # 无 repo 谓词 = 全仓 queued 扫描，但只派发「前序已不活跃」的行，
                # 正常在途排队不受影响；持 db_lock 的同步段经 to_thread 卸载。
                try:
                    from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                    _drained = await asyncio.to_thread(reconcile_queued_a2a)
                    if _drained:
                        log.info(f"[patrol] a2a queue reconcile: dispatched {len(_drained)}")
                except Exception as e:
                    log.warning(f"[patrol] a2a queue reconcile failed: {e}")
                try:
                    await asyncio.to_thread(run_patrol_once)
                except PatrolScanInProgress:
                    # S41/R16：手动轮正在扫描——良性 skip，不进退避
                    # （退避会把 5 分钟周期人为拉长）。
                    log.info("[patrol] auto scan skipped: manual scan in flight")
            # 周期等待放轮末：首轮已即时执行，此后每 interval 一轮（与 scheduler 惰性对齐）
            await asyncio.sleep(rc["interval_seconds"])
            backoff = 10
        except asyncio.CancelledError:
            log.info("Patrol loop cancelled")
            return
        except Exception as e:
            log.warning(f"[patrol] loop error, backoff {backoff}s: {e}")
            try:
                await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                return
            backoff = min(backoff * 2, 300)

def _hostname() -> str:
    """持有者标识（评审十五轮修正③/S28）：hostname#pid。

    同一主机多 uvicorn worker 共享 hostname——若只用 hostname 做持有者标识，
    所有 worker 都能通过 substr 前缀自续约（双主扫描）。pid 进标识后每进程
    唯一（live 进程内 pid 不重复，跨机靠 hostname 区分），选主恢复每 worker
    一主。# 分隔符不与 holder|iso 的 | 冲突；进程崩溃后 pid 被复用时新持有者
    续旧锁是安全的（旧持有者已死不会再动）。
    """
    import socket
    try:
        return f"{socket.gethostname()}#{os.getpid()}"
    except Exception:
        return f"unknown#{os.getpid()}"

from src.domains.runtime.vcs.api_client import _native_issue_number  # S75 清扫漏网点（S76 15 处之外的
