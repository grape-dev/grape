"""Issue 编号（ident）内核唯一入口。

Issue #3055：历史上"issue 号"存在三套判据（`isdigit` 门禁、`_is_native_issue_ident`、
零散的 `int()` 强转），字符串 ident 平台（gitee `IK*` 等）在任一处都会掉队：
入口 400 / cancelled 检查跳过 / 评论指令 no-op / 等态不恢复 / 关单不关任务。
本模块提供**唯一**判据与强转口径，业务代码一律走这里，禁止再自行 `isdigit` /
`int(issue_id)`。

编号形态（与历史 `_norm_issue_id` / `_is_native_issue_ident` 完全同源，向后兼容）：
- 纯数字：`30`、`#30`、` 30 ` → 平台原生 int（数字平台契约 #2072：数字编号恒 int）
- 平台 ident：`IKW28R`、`#IKW28R`、`I1J8U4` → 原样 str（大写字母开头，`[A-Z][A-Z0-9]*`）
- 其余（空、`0` 占位、`pr_123` 订阅伪 id、全小写、超长等）→ 非合法 ident
"""

import re

# 平台 ident 形态：大写字母开头，后续大写字母/数字（gitee `I1J8U4` 第二位常是数字；
# 旧文法 `[A-Z]{2,}[A-Z0-9]*` 会把真实单号判非法，比基线的 isalnum() 更窄 —— Issue #3055 QA）
_IDENT_RE = re.compile(r"[A-Z][A-Z0-9]*")

# 长度上限：平台 ident 实际远小于此；超长视为垃圾输入（A2A 入口曾据此拒绝）
MAX_IDENT_LEN = 32

# PR 订阅伪 id 前缀（`#pr_<n>`）：与同号 issue 不同实体（Issue #252），
# 事件写入路径以 issue_id='#pr_<n>' + entity_type='pull_request' 落库。
PR_SUBSCRIPTION_PREFIX = "#pr_"

# Issue #4065：可回帖口径里，允许「平台原生字符串 ident」的 provider。
# gitee 的评论路由是 `/issues/{ident}/notes`，字符串 ident（IK*）本来就是合法路径；
# gitcode/github/gitlab 的 `/issues/{n}/comments` 只认数字，非数字恒 400「参数类型错误」。
STRING_IDENT_PROVIDERS = ("gitee",)

# Issue #4065：卡片主键（issue 表 issue_number 列是 TEXT 亲和）允许的合成键前缀。
# autopilot 定时任务的统计回链键就是 `autopilot-<字母>`（scheduler._autopilot_issue_ref），
# 它是 issue 表的真实主键 —— 判成非法等于把卡片刷新链一起打死。
SYNTHETIC_CARD_PREFIX = "autopilot-"

# Issue #4065：订阅伪 id（`pr_123`、`#pr_123_scene_id`）永不对应真实 Issue，也永不对应卡片。
# Issue #4354：补 `pr:` 前缀（#3055 迁移把 0 号行改写成 `pr:<id>` 的旧形态）。
PSEUDO_IDENT_PREFIXES = ("pr_", "pr-", "pr:")

# Issue #4354：任务中心卡片建档 stage 口径的单一来源（建档三处 + 迁移 + /mine 出口共用）：
# 合成卡（`0`/空 ident、`pr_*` 伪 id）不是真实需求，固定 `synthetic/pr`；真实卡缺省
# `vod`，与 `issue.stage` 列 DEFAULT 'vod' 及 /mine 出口空值归一值一致。
SYNTHETIC_CARD_STAGE = "synthetic/pr"
DEFAULT_CARD_STAGE = "vod"


def _card_ident_text(value, ident=None) -> str:
    raw = ident if ident is not None else value
    return str(raw if raw is not None else "").strip().lstrip("#").strip()


def is_synthetic_card_ident(value, ident=None) -> bool:
    """是否为合成任务卡 ident（`0` / 空 / `pr_`/`pr-`/`pr:` 前缀）。"""
    text = _card_ident_text(value, ident)
    if text in ("", "0"):
        return True
    return text.lower().startswith(PSEUDO_IDENT_PREFIXES)


def synthetic_card_kind(value, ident=None) -> str:
    """合成卡细分：`pr_*` 伪 id → `pr_subscription`；0 号 assignee 卡 → `assignee_subscription`。"""
    text = _card_ident_text(value, ident).lower()
    if text.startswith(PSEUDO_IDENT_PREFIXES):
        return "pr_subscription"
    if text in ("", "0"):
        return "assignee_subscription"
    return ""


def synthetic_card_ref(value, card_id=None) -> str:
    """合成卡的稳定引用 `synthetic:<kind>:<card_id>`（Issue #6514）。

    合成卡没有平台 Issue 编号，列表不能以 null 透出：以持久化的卡片主键派生
    稳定引用，下游可去重/关联，且 `synthetic:` 前缀与真实编号（数字/大写 ident）
    永不相交。非合成卡返回空串。
    """
    if not is_synthetic_card_ident(value):
        return ""
    kind = synthetic_card_kind(value) or "synthetic"
    cid = str(card_id if card_id is not None else "").strip()
    return f"synthetic:{kind}:{cid}" if cid else f"synthetic:{kind}"


def card_stage_for_new_issue(value, current_stage: str = "") -> str:
    """新卡落库 stage：合成卡固定 `synthetic/pr`；真实卡沿用当前阶段，缺省 `vod`。"""
    if is_synthetic_card_ident(value):
        return SYNTHETIC_CARD_STAGE
    current = str(current_stage or "").strip()
    return current or DEFAULT_CARD_STAGE

# Issue #3908：autopilot 任务不使用 events 表，agent_tasks.event_seq 用高位命名空间
# （900_000_000 + autopilot_executions.id）隔离。判据下沉 kernel 单点，scheduler 与
# event_pipeline 共用，避免字面量漂移；event_pipeline 不能反向 import scheduler（成环）。
AUTOPILOT_EVENT_SEQ_BASE = 900_000_000

# autopilot 任务统计回链合成键形如 `autopilot-<纯字母>`（scheduler._autopilot_issue_ref），
# 永不对应真实 Issue。与 SYNTHETIC_CARD_PREFIX 同源，禁止在业务层另写正则。
_AUTOPILOT_ISSUE_REF_RE = re.compile(re.escape(SYNTHETIC_CARD_PREFIX) + r"[a-z]+")


def is_autopilot_event_seq(value) -> bool:
    """事件序号是否落在 autopilot 高位合成命名空间（Issue #3908）。

    安全 int 化：None/空串/非法形态一律 False，避免异常影响真实任务路径。
    """
    try:
        return int(value or 0) >= AUTOPILOT_EVENT_SEQ_BASE
    except (TypeError, ValueError):
        return False


def _event_seq_int(value) -> int:
    """安全 int 化：None/空串/非法形态一律归 0。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _seq_domain_of(seq: int) -> str:
    if is_autopilot_event_seq(seq):
        return "autopilot"
    return "live" if seq > 0 else "none"


def event_seq_domain(value) -> str:
    """事件序号所属域：`autopilot`（高位合成域）/ `live`（正数 live 域）/ `none`。

    只描述域归属，不改 seq 数值；判据复用 is_autopilot_event_seq，避免阈值散落。
    """
    return _seq_domain_of(_event_seq_int(value))


def event_seq_domain_fields(value) -> dict:
    """任务视图的 seq 域投影：`seq_domain` + 仅 seq 缺省(0) 时为 true 的 `no_seq_mapping`。"""
    seq = _event_seq_int(value)
    return {"seq_domain": _seq_domain_of(seq), "no_seq_mapping": seq == 0}


def is_autopilot_issue_ref(value) -> bool:
    """是否为 autopilot 合成 issue 回链键 `autopilot-<纯字母>`（Issue #3908）。"""
    if value is None:
        return False
    t = str(value).strip().lstrip("#").strip()
    return bool(_AUTOPILOT_ISSUE_REF_RE.fullmatch(t))


def autopilot_task_id_from_issue_ref(value) -> int:
    """由 `autopilot-<纯字母>` 回链键还原巡检任务 id（Issue #5456）。

    与 `scheduler._autopilot_issue_ref` 的字母编码互逆（a=1, z=26，逐位 base26）。
    非 autopilot 形态/非法键返回 0，供审计按任务来源直接反查任务侧配置，
    不依赖 `autopilot_executions.agent_task_id` 是否已回写。
    """
    if not is_autopilot_issue_ref(value):
        return 0
    t = str(value).strip().lstrip("#").strip()[len(SYNTHETIC_CARD_PREFIX):]
    n = 0
    for ch in t:
        n = n * 26 + (ord(ch) - ord("a") + 1)
    return n

# 卡片主键字符域：数字 / 字母开头的紧凑标识（拒空白、分隔文本、URL 片段）
_CARD_IDENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]*")


def normalize_issue_ident(value) -> str:
    """去首尾空白与全部前导 `#`，返回归一文本；非法形态返回 ""。

    不做大小写转换（ident 大小写敏感），不剥内部字符。
    """
    if value is None:
        return ""
    t = str(value).strip().lstrip("#").strip()
    if not t or len(t) > MAX_IDENT_LEN:
        return ""
    if t.isdigit():
        return t
    if _IDENT_RE.fullmatch(t):
        return t
    return ""


def owner_scope_key(value) -> str:
    """事件归属比较键：在 ``normalize_issue_ident`` 之上保留 PR 订阅伪 id 的身份。

    ``normalize_issue_ident`` 把 ``#pr_<n>`` 等伪 id 一律归空（它们不是 Issue 号），
    直接拿它做归属比较会把同仓不同 PR 判成相等；此函数对伪 id 返回去掉前导 ``#``
    与空白后的原文本，使 ``#pr_123`` 与 ``#pr_456`` 可区分。真实 Issue 仍按
    ``normalize_issue_ident`` 归一（容忍 ``#6409`` 与 ``6409`` 写法差异）。
    返回空串表示无法作为归属依据，调用方应按「未声明」处理。
    """
    if value is None:
        return ""
    text = str(value).strip().lstrip("#").strip()
    if not text:
        return ""
    if text.lower().startswith(PSEUDO_IDENT_PREFIXES):
        return text
    return normalize_issue_ident(value)


def is_native_issue_ident(value) -> bool:
    """是否为平台原生 issue 编号（纯数字或字符串 ident）。

    `#` 前缀容忍；空值、`pr_*` 订阅伪 id、含文本/空格/超长形态一律为假。
    """
    return normalize_issue_ident(value) != ""


def native_issue_number(value):
    """issue number 保持平台原生形态：数字 → int；ident → str。

    与历史 `vcs/api_client._native_issue_number` 同语义（D41/S61）。
    非法形态原样转 str 返回，交由调用方按 `is_native_issue_ident` 先行把关。
    """
    norm = normalize_issue_ident(value)
    if not norm:
        return "" if value is None else str(value)
    return int(norm) if norm.isdigit() else norm


def is_actionable_issue_number(value) -> bool:
    """合法且可执行的 issue 编号：ident 合法且不是 `0` 占位号。

    替代历史的 `isinstance(x, int) and x > 0` / `.isdigit()` 组合判据。
    """
    norm = normalize_issue_ident(value)
    if not norm:
        return False
    return norm != "0"


def deliverable_comment_ident(value, provider: str = "") -> str:
    """可回帖的 issue ident 归一（Issue #4065 唯一口径）。

    结果评论投递链路只认「平台能接的编号」：

    - 数字平台（gitcode/github/gitlab）：`/issues/{n}/comments` 只认数字，
      非数字 ident（`autopilot-as`、`IKX1DL`、`pr_123`）恒 400「参数类型错误」；
    - gitee：评论路由是 `/issues/{ident}/notes`，平台原生字符串 ident（`IK*`）合法。

    返回可投递的归一文本；不可投递（伪 id / 垃圾 / 空 / `0` 占位）返回 ""。
    调用方拿到 "" 必须短路，不得发起任何远程请求（#4065 契约）。
    """
    norm = normalize_issue_ident(value)
    if not norm or norm == "0":
        return ""
    if norm.isdigit():
        return norm
    if (provider or "").strip().lower() in STRING_IDENT_PROVIDERS:
        return norm
    return ""


def normalize_card_ident(value) -> str:
    """卡片主键（issue 表 issue_number）归一（Issue #4065）。

    可归一：纯数字、平台原生大写 ident（gitee `IK*`）、`autopilot-*` 合成键
    （issue 表 TEXT 列的真实主键，定时任务统计回链键）。
    不可归一（返回 ""）：`pr_*`/`pr-*` 订阅伪 id、空值、含空白/分隔文本、超长。

    与评论口径分离的原因：`autopilot-*` 能查卡片但不能回帖；`IK*` 在 gitee 两者皆可。
    """
    if value is None:
        return ""
    t = str(value).strip().lstrip("#").strip()
    if not t or len(t) > MAX_IDENT_LEN:
        return ""
    low = t.lower()
    if low.startswith(PSEUDO_IDENT_PREFIXES):
        return ""
    if t.isdigit():
        return t
    if not _CARD_IDENT_RE.fullmatch(t):
        return ""
    if low.startswith(SYNTHETIC_CARD_PREFIX) or _IDENT_RE.fullmatch(t):
        return t
    return ""


def card_ident_number(value):
    """卡片主键的平台原生形态（Issue #4065）：数字 → int，ident/合成键 → str，不可归一 → None。

    `_issue_num_or_ident` 等既有路径依赖「数字恒 int」（#995 契约），不得改成一律 str。
    """
    norm = normalize_card_ident(value)
    if not norm:
        return None
    return int(norm) if norm.isdigit() else norm


def is_valid_issue_number_input(value) -> bool:
    """线上 JSON 字段形态（A2A issue_number）：ident 判据 + 输入卫生。

    - ident 语义（纯数字 / 平台字符串 ident、长度与字符域）**只**由
      `is_native_issue_ident` 判定，本函数不复制第二判据；
    - 额外做线上形态卫生（2026-10-14 事故防线）：A2A 字段应裸传编号，
      `#` 前缀 / 首尾或内部空白 / 分隔符文本 / 超长一律按垃圾拒绝；
    - 与 `is_native_issue_ident` 的差异仅在「容忍 `#`」这一层，用于事件
      payload 内部形态（那里 `#` 前缀是历史合法回声），不得用于入口字段。
    """
    if value is None:
        return False
    s = str(value)
    if not s or s != s.strip() or "#" in s:
        return False
    if any(ch.isspace() for ch in s):
        return False
    return is_native_issue_ident(s)


# ── Issue #4162：issue 引用（查询入参 / 存储 issue_id）归一化唯一实现 ──────────
# 背景（QA 复审 P3-2）：`events list --issue` 曾在路由内联
# `strip().lstrip("#")`，与 `issues.py::_num_from_issue_id` 各自维护一套规则，
# 语义随之分叉（`#pr_7` 一处透传、一处返回空）。归一化只允许在本模块实现，
# 路由层一律经下面四个函数消费，禁止再复制规则。


def canonical_issue_ref(value) -> str:
    """把 issue 引用入参归一到存储侧 `issue_id` 形态。

    形态口径（与事件写入路径一致，向后兼容历史脏形态）：
    - `123` / `#123` / `##123` / ` #123 ` → `#123`
    - `#pr_7` / `pr_7` → `#pr_7`（PR 订阅伪 id 原样透传，不做 ident 收紧）
    - 空 / `None` / 纯空白 → `""`

    注意：本函数只做形态归一，不判合法性、不判是 issue 还是 PR——
    PR 判据见 `is_pr_subscription_ref`，分组编号见 `issue_number_of`。
    """
    if value is None:
        return ""
    t = str(value).strip().lstrip("#").strip()
    if not t:
        return ""
    return f"#{t}"


def is_pr_subscription_ref(value) -> bool:
    """是否为 PR 订阅伪 id（`#pr_<n>`，与同号 issue 不同实体，Issue #252）。"""
    return canonical_issue_ref(value).startswith(PR_SUBSCRIPTION_PREFIX)


def issue_id_candidates(value) -> list[str]:
    """过滤查询用的 `issue_id` 候选集（含历史裸数字存储形态）。

    - `#123` / `123` → `['#123', '123']`：写路径规范形态是 `#N`，但历史行存在
      裸 `N`，两种形态同语义（与 issues 视图 `issue_number_of` 分组口径一致）；
    - `#pr_7` → `['#pr_7']`：伪 id 只有一种存储形态，不得放大到 `#7`；
    - 空 → `[]`（调用方按「显式过滤但无候选」返回空结果，不回退全量）。
    """
    ref = canonical_issue_ref(value)
    if not ref:
        return []
    if is_pr_subscription_ref(ref):
        return [ref]
    return [ref, ref[1:]]


def issue_number_of(value) -> str:
    """events.issue_id → issues 视图分组编号（分组键口径唯一实现）。

    - `#252` / `252` → `'252'`（数字编号恒数字串）
    - `#pr_7` → `''`（PR 订阅伪 id 不参与 issue 分组，Issue #252）
    - `IKUDWW` / `#IKUDWW` → `'IKUDWW'`（无数字的平台字符串 ident 原样，Issue #3055：
      gitee `IK*` 事件此前被归到空键组，events/pipeline/detail 全查不到）
    - 含数字的平台 ident 仍按历史规则先取数字段（如 `#IKW28R` → `'28'`）——
      Issue #3055 未覆盖该形态，本单只收敛归一化实现、不改分组口径，
      避免同单内夹带行为变更（如需修正应单独立项评估存量分组键迁移）。
    - 空 → `''`
    """
    ref = canonical_issue_ref(value)
    if not ref or is_pr_subscription_ref(ref):
        return ""
    m = re.search(r"(\d+)", ref)
    if m:
        return m.group(1)
    return normalize_issue_ident(ref)
