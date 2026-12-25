
_EVENTS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key TEXT NOT NULL,
    event_type TEXT NOT NULL,
    source TEXT DEFAULT 'gitcode',
    issue_id TEXT DEFAULT '',
    title TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    actor TEXT DEFAULT '',
    -- Issue #4339：payload 与同表 agent_logs/result/structured_output 对齐为 MEDIUMTEXT。
    -- 原 TEXT(65,535) 在 MySQL 非严格 sql_mode 下会静默截断超长 issue/PR 事件 payload，
    -- 落库成半截 JSON（生产 seq 107279/107291 均恰好 65,535 字节且 JSON_VALID=0）。
    payload MEDIUMTEXT DEFAULT '{}',
    agent_type TEXT DEFAULT '',
    backend TEXT DEFAULT '',
    skill TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    exit_code INTEGER DEFAULT NULL,
    duration REAL DEFAULT NULL,
    agent_logs MEDIUMTEXT DEFAULT '[]',
    result MEDIUMTEXT DEFAULT '',
    entity_type TEXT DEFAULT '',
    idempotency_key TEXT DEFAULT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    started_at TEXT DEFAULT '',
    completed_at TEXT DEFAULT '',
    failed_node TEXT DEFAULT '',
    cascade_reason TEXT DEFAULT '',
    report_missing INTEGER DEFAULT 0,
    triggered_by TEXT DEFAULT '',
    cascade_task_status TEXT DEFAULT '',
    cascade_prev_event_status TEXT DEFAULT '',
    failure_info TEXT DEFAULT '',
    -- Issue #7715：PR 账本结构化影子列（应用写入时由 payload 提取；存量回填见
    -- migration 202612220006），配套 (repo_key, pr_number, seq) 索引。
    pr_number VARCHAR(32) DEFAULT ''
)
"""

_EVENT_SKIPPED_DDL = """
CREATE TABLE IF NOT EXISTS event_skipped (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key TEXT DEFAULT '',
    issue_id TEXT DEFAULT '',
    event_type TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    detail TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now'))
)
"""

# ===== 串行 PR 人工放行记录（Issue #6704）=====
# 归 runtime（与 events 同域：放行改写的是 events 生命周期事实的解读）。
# 表名/主键随 PR #2157 架构复审 A6/A12 口径：grape_t_ 前缀 + 写入方生成的 32 位 UUID 主键，
# 禁自增 id。created_at 由写入方统一写 ISO(UTC)：字符串比较即时间比较。
# 存量库不跑 _create_tables，由 runtime public 读侧懒建（webhook_inbox 同型）。
_SERIAL_PR_RELEASES_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_serial_pr_releases (
    id          VARCHAR(32) NOT NULL PRIMARY KEY,
    repo_key    TEXT NOT NULL DEFAULT '',
    pr_number   INTEGER NOT NULL DEFAULT 0,
    released_by TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT ''
)
"""

_AGENT_SESSIONS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS devops_agent_session (
    id TEXT PRIMARY KEY,
    repo_key TEXT NOT NULL,
    agent_type TEXT NOT NULL,
    backend_id INTEGER DEFAULT 0,
    skill TEXT DEFAULT '',
    backend_session_id TEXT DEFAULT '',
    repo_gitcode_token TEXT DEFAULT '',
    status TEXT DEFAULT 'idle',
    created_at TEXT DEFAULT (datetime('now')),
    last_active_at TEXT DEFAULT (datetime('now')),
    UNIQUE(repo_key, agent_type)
)
"""

_AGENT_TYPE_DDL = """
CREATE TABLE IF NOT EXISTS agent_type (
    agent_type TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    description TEXT DEFAULT '',
    default_backend_id INTEGER DEFAULT 0,
    icon TEXT DEFAULT '',
    order_num INTEGER DEFAULT 0,
    subscribe_events MEDIUMTEXT DEFAULT '[]',
    created_at TEXT DEFAULT (datetime('now'))
)
"""

_SKILL_DDL = """
CREATE TABLE IF NOT EXISTS skill (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_name TEXT NOT NULL,
    display_name TEXT DEFAULT '',
    description TEXT DEFAULT '',
    agent_type TEXT DEFAULT '',
    skill_path TEXT DEFAULT '',
    file_path VARCHAR(512) DEFAULT '',
    scope TEXT DEFAULT 'official',
    owner_id TEXT DEFAULT '',
    created_by VARCHAR(64) DEFAULT '',
    updated_by VARCHAR(64) DEFAULT '',
    is_active INTEGER DEFAULT 1,
    sub_scene TEXT DEFAULT '',
    category_id INTEGER DEFAULT 0,
    cat_l1_id INTEGER DEFAULT 0,
    cat_l2_id INTEGER DEFAULT 0,
    tags TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    download_count INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (skill_name, scope, owner_id)
)
"""

# 技能版本历史（Issue #3168 D6）：每次上传覆盖写一行，版本号强制递增。
_SKILL_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_skill_version (
    id TEXT PRIMARY KEY,
    skill_id INTEGER NOT NULL,
    version VARCHAR(64) NOT NULL DEFAULT '',
    change_note TEXT DEFAULT '',
    uploaded_at TEXT DEFAULT (datetime('now')),
    uploaded_by VARCHAR(64) DEFAULT '',
    UNIQUE (skill_id, version)
)
"""

_SKILL_FILE_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_skill_file (
    id TEXT PRIMARY KEY,
    skill_id INTEGER NOT NULL,
    path VARCHAR(512) NOT NULL DEFAULT '',
    size INTEGER DEFAULT 0,
    UNIQUE (skill_id, path)
)
"""

_SKILL_COMMENT_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_skill_comment (
    id TEXT PRIMARY KEY,
    skill_id INTEGER NOT NULL,
    user_id TEXT NOT NULL DEFAULT '',
    user_name VARCHAR(128) DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    created_at TEXT DEFAULT (datetime('now'))
)
"""

_META_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

_AGENT_RUNTIMES_DDL = """
CREATE TABLE IF NOT EXISTS agent_runtimes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    credential_id INTEGER DEFAULT 0,
    name TEXT NOT NULL,
    display_name TEXT DEFAULT '',
    provider TEXT DEFAULT '',
    `binary` TEXT DEFAULT '',
    installed INTEGER DEFAULT 0,
    cli_path TEXT DEFAULT '',
    version TEXT DEFAULT '',
    healthy INTEGER DEFAULT 0,
    pip_package TEXT DEFAULT '',
    status TEXT DEFAULT 'offline',
    last_seen_at TEXT DEFAULT NULL,
    scope TEXT DEFAULT 'global',
    owner_id TEXT DEFAULT '',
    local_skills TEXT DEFAULT '[]',
    -- Issue #1089 挂点④ / #5490：控制台声明的期望插件（JSON 数组），可编辑写入；
    -- 与角色标签种子默认在详情/注册响应合并下发（resolver.desired_plugins_for_tags）。
    desired_plugins TEXT DEFAULT '[]',
    pending_skill_scan INTEGER DEFAULT 0,
    skill_scan_result TEXT DEFAULT '',
    agent_tags TEXT DEFAULT '[]',
    repo_key TEXT DEFAULT NULL,          -- 关联项目 repo_key（注册时从凭据复制）
    worker_version TEXT DEFAULT '',      -- worker 自报版本号（心跳/兼容性检测，见 knowledge-obs-design）
    host_name VARCHAR(191) DEFAULT '',   -- 本机直连引擎归属主控机 hostname（credential_id=0 时区分多台主控）
    detached_from_scenes_at TEXT DEFAULT '',  -- 引擎离线超阈值被系统从场景绑定移除的时间（空=未处理，引擎绑定真实性同步方案）
    role_tags TEXT DEFAULT '',           -- Issue #658：引擎角色标签（JSON 数组，如 ["coding","issue"]；空=按引擎类型默认映射兜底）
    engine_uid VARCHAR(36) DEFAULT NULL,        -- Issue #646: 稳定业务键（UUIDv5 自然键派生，UNIQUE 索引兜底），自增 id 保留兼容
    credential_uid VARCHAR(36) DEFAULT NULL,    -- Issue #646: 引用 runtime_credentials.credential_uid（自增 credential_id 保留兼容）
    model_name TEXT DEFAULT '',          -- Issue #865：配置模型（worker 注册上报的本机配置模型名）
    model_source TEXT DEFAULT '',        -- Issue #865：配置模型来源（worker_report=worker 上报 / local_config=服务端本机解析）
    model_reported_at TEXT DEFAULT '',   -- Issue #865：配置模型上报时间（UTC ISO）
    -- Issue #3928：后端 CLI 能力 + runtime 熔断（认领前准入 / spawn 失败重派）
    backend_status VARCHAR(32) DEFAULT '',      -- available/degraded/unavailable/unknown
    backend_reason TEXT DEFAULT '',             -- 最近一次探测原因（缺 CLI / spawn 失败）
    backend_checked_at VARCHAR(64) DEFAULT '',  -- 最近一次能力探测时间（UTC ISO）
    -- Issue #6562：执行侧实测的子进程 env 可见性（worker 上报，不含任何令牌值）
    env_visibility TEXT DEFAULT '',             -- 探针结果 JSON（键清单 + 凭据通道是否生效）
    env_probe_verdict VARCHAR(16) DEFAULT '',   -- ok/fail/unknown（仅 fail 拦派发）
    env_probed_at VARCHAR(64) DEFAULT '',       -- 最近一次探测时间（UTC ISO）
    circuit_open_until VARCHAR(64) DEFAULT '',  -- 熔断截止（空=未熔断；到期后半开试探）
    circuit_fail_count INTEGER DEFAULT 0,       -- 连续 spawn 失败次数（冷却指数退避用）
    circuit_half_open INTEGER DEFAULT 0,        -- 半开试探占位（0=无在飞试探）
    -- Issue #4346：session 通道熔断（session/new 连续超时）+ LLM provider 注册校验。
    -- 与上面的 backend 熔断列相互独立：backend 列由 backend_health 独占，
    -- session 列只反映「建会话」通道健康度，不改写 ENGINE_OFFLINE 语义。
    session_fail_streak INTEGER DEFAULT 0,          -- 连续 session/new 失败次数
    session_fail_total INTEGER DEFAULT 0,           -- 累计 session 失败次数（排障）
    session_circuit_until VARCHAR(64) DEFAULT '',   -- session 熔断截止（空=未熔断）
    session_circuit_half_open INTEGER DEFAULT 0,    -- session 半开探测占位
    session_last_error_code VARCHAR(48) DEFAULT '', -- 最近一次 session 失败分类
    session_last_failure_at VARCHAR(64) DEFAULT '', -- 最近一次失败时间（UTC ISO）
    session_last_success_at VARCHAR(64) DEFAULT '', -- 最近一次建会话成功时间
    credential_circuit_open INTEGER DEFAULT 0,
    credential_circuit_opened_at VARCHAR(64) DEFAULT '',
    credential_circuit_closed_at VARCHAR(64) DEFAULT '',
    llm_provider_ok INTEGER DEFAULT 1,              -- 注册/启用期 provider 校验（0=不进池）
    llm_provider_reason VARCHAR(255) DEFAULT '',    -- provider 缺失原因
    -- Issue #5326：引擎级「是否参与广播」开关（1=参与广播池认领，默认开）。
    -- 关闭后本引擎不认领 claim/claim_by_tag 的池任务（runtime_id=0）；任务级绑定/定向调度不受影响。
    broadcast_enabled INTEGER NOT NULL DEFAULT 1,
    -- Issue #4526：模型名 vs 网关 /v1/models 对齐结论（worker 注册上报；平台可查询）
    model_alignment VARCHAR(32) DEFAULT '',         -- ok/misaligned/unreachable/skipped（空=未上报）
    model_alignment_reason VARCHAR(255) DEFAULT '', -- 差异文案 / 跳过原因 / 连续失败次数
    model_checked_at VARCHAR(64) DEFAULT '',        -- 最近一次检查时间（UTC ISO）
    -- 2026-11-18：7794d05ee 的沙箱/引擎改造在 7 处代码里引用了这两列，却没加进表里，
    -- 导致 claim 查询 1054（Unknown column）→ 引擎进程从未 spawn → 任务挂到超时判 failed。
    -- 老库由迁移 202611180002 补列；这里让新库建表即带。
    runtime_type VARCHAR(32) NOT NULL DEFAULT 'local',  -- 引擎类型 local/sandbox（与既有 engine_type 并存）
    runtime_info TEXT,                                  -- 云沙箱路由 JSON（template_id 等）；本机引擎为空 → bwrap
    -- Issue #4814 B：max_concurrent 的派生来源（老库由迁移 202612040005 补列，新库建表即带）
    max_concurrent_source TEXT DEFAULT '',              -- manual=人工设置 / derived=provider 派生 / ''=历史未标记
    max_concurrent_base INTEGER DEFAULT 0,              -- 派生前基线（provider 扩容后按 min(base, max_sandboxes) 回弹）
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (credential_id, name, scope, owner_id, host_name)
)
"""

_CHAT_CONVERSATIONS_DDL = """
CREATE TABLE IF NOT EXISTS chat_conversations (
    id TEXT PRIMARY KEY,
    agent_session_id TEXT DEFAULT '',
    user_id TEXT NOT NULL,
    backend_session_id TEXT DEFAULT '',
    user_gitcode_token TEXT DEFAULT '',
    repo_key TEXT DEFAULT '',
    im_channel_id TEXT DEFAULT '',
    title TEXT DEFAULT '',
    status TEXT DEFAULT 'active',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    deleted_at TEXT DEFAULT NULL,
    deleted_by TEXT DEFAULT ''
)
"""

_CHAT_MESSAGES_DDL = """
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content MEDIUMTEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    task_id TEXT,
    generate_status INTEGER DEFAULT NULL,
    deleted INTEGER DEFAULT 0,
    plugins TEXT DEFAULT ''
)
"""

_GLOBAL_IM_BOT_CONFIG_DDL = """
CREATE TABLE IF NOT EXISTS global_im_bot_config (
    bot_app_id        VARCHAR(191) PRIMARY KEY,
    bot_type          VARCHAR(32) NOT NULL,
    im_provider       VARCHAR(32) DEFAULT 'feishu',
    is_active         INTEGER DEFAULT 1,
    bot_name          VARCHAR(128) DEFAULT '',
    lease_token       VARCHAR(128) DEFAULT NULL,
    lease_expires_at  DATETIME DEFAULT NULL,
    lease_owner       VARCHAR(128) DEFAULT NULL,
    lease_acquired_at DATETIME DEFAULT NULL,
    created_at        DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at        DATETIME DEFAULT CURRENT_TIMESTAMP
)
"""

_IM_INSTANCE_DDL = """
CREATE TABLE IF NOT EXISTS grape_im_instance (
    instance_id      VARCHAR(64) PRIMARY KEY,
    hostname         VARCHAR(64) NOT NULL,
    ip               VARCHAR(64) DEFAULT '',
    joined_at        DATETIME DEFAULT (datetime('now')),
    last_heartbeat   DATETIME DEFAULT (datetime('now')),
    im_enabled       INTEGER DEFAULT 1
)
"""

_VOD_CONVERSATIONS_DDL = """
CREATE TABLE IF NOT EXISTS vod_conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_session_id TEXT NOT NULL,
    im_provider TEXT DEFAULT 'feishu',
    im_chat_id TEXT NOT NULL,
    im_channel_name TEXT DEFAULT '',
    backend_session_id TEXT DEFAULT '',
    status TEXT DEFAULT 'active',
    created_at TEXT DEFAULT (datetime('now')),
    last_active_at TEXT DEFAULT (datetime('now')),
    UNIQUE(agent_session_id, im_chat_id)
)
"""

# Issue #3055 B 项口径（勿改本声明）：SQLite 侧 issue_number 的 INTEGER 亲和是**有意
# 契约**（#995/#2072：数字编号落盘即 int、读侧恒 int；字符串 ident 由 SQLite 动态类型
# 原样存 text，不存在截断）。MySQL 侧翻译层会把它变成 INT 并在非严格 sql_mode 下静默
# 截断 ident → 由注册迁移 202611172020（db_setup._fn_issue3055_ident_schema）
# 在启动时 MODIFY 成 VARCHAR(191)，因此这里保持 INTEGER 声明不动。
_ISSUE_DDL = """
CREATE TABLE IF NOT EXISTS issue (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          TEXT NOT NULL,
    assignee         TEXT NOT NULL,
    repo_key         TEXT NOT NULL,
    issue_number     INTEGER NOT NULL,
    title            TEXT DEFAULT '',
    task_description TEXT DEFAULT '',
    conversation_id  TEXT DEFAULT '',
    status           TEXT DEFAULT 'active',
    completed_reason TEXT DEFAULT '',
    created_by       TEXT DEFAULT '',
    vcs_exists       INTEGER NOT NULL DEFAULT 1,
    vcs_checked_at   TEXT DEFAULT NULL,
    org_context_snapshot_id TEXT NOT NULL DEFAULT '',  -- 组织快照 uuid（32 hex）
    skip_terminal_sre INTEGER NOT NULL DEFAULT 0,       -- 组织下派默认跳过末尾 SRE
    no_dispatch      INTEGER NOT NULL DEFAULT 0,        -- Issue #6715：建单 trigger_pipeline=false 持久化，issue_opened 派发读此标记跳过
    created_at       TEXT DEFAULT (datetime('now')),
    completed_at     TEXT DEFAULT NULL,
    review_points    TEXT DEFAULT '',
    review_refs      TEXT DEFAULT '',
    -- Issue #7074：review-pass 在 processing/末节点归一写入的可回读 pass 快照
    -- （JSON：result/status/round/head/evidence/waiver/at）。
    review_pass_record TEXT DEFAULT ''
)
"""

_AGENT_TASKS_DDL = """
CREATE TABLE IF NOT EXISTS agent_tasks (
    id                TEXT PRIMARY KEY,
    agent_session_id  TEXT NOT NULL,        -- 外键 -> devops_agent_session.id
    runtime_id        INTEGER NOT NULL,     -- 确定路由 -> agent_runtimes.id
    event_seq         INTEGER,              -- 关联 events 表 seq
    event_seq_unmapped INTEGER NOT NULL DEFAULT 0, -- Issue #6573：1=event_seq 因已被其它任务占用而清空（借号拦截），任务仍可执行
    issue_id          TEXT DEFAULT '',      -- 关联 event.json pipeline 段
    repo_key          TEXT DEFAULT '',
    agent_type        TEXT DEFAULT '',
    skill             TEXT DEFAULT '',
    skill_allow_user  INTEGER NOT NULL DEFAULT 1,  -- Issue #4040：按名解析是否允许 user 档（0=场景/自动化只认 repo→official）
    prompt            MEDIUMTEXT NOT NULL,
    cwd               TEXT DEFAULT '',
    runtime_session_id TEXT DEFAULT '',
    event_type        TEXT DEFAULT '',
    account           TEXT DEFAULT '',
    user_id           TEXT DEFAULT 0,
    repo_gitcode_token TEXT DEFAULT '',
    user_gitcode_token TEXT DEFAULT '',           -- chat 专用：用户级 GitCode token（互斥注入，不放 repo_gitcode_token）
    env_extra         MEDIUMTEXT DEFAULT '{}',    -- JSON(含服务端已注入的账号/用户凭据,见 skill-delivery-remote.md)
    skill_files       MEDIUMTEXT,    -- JSON: {skill_name: {rel_path: content}},远端交付技能包(MySQL 不允许 MEDIUMTEXT 默认值--无默认)
    server_url        TEXT DEFAULT '',      -- A2A 外呼地址,worker 替换 {{SERVER_URL}}
    sandbox_server_url TEXT DEFAULT '',     -- 沙箱回连地址候选（服务端提示：server_base_url；worker 试连后自缓存，见 2026-12-07 A+B）
    issue_session_id  TEXT DEFAULT '',      -- 外键 -> issue_agent_session.id(Issue 级执行会话,串行粒度,见 multi-issue-isolation-design.md §3.3)
    project_info_files MEDIUMTEXT DEFAULT '{}',   -- JSON: {rel_path: content},repo 全局 project-info 随任务交付(§2.4)
    project_info_meta  MEDIUMTEXT DEFAULT '{}',   -- JSON: {last_commit_sha, branches, last_updated, degraded}
    knowledge_files    MEDIUMTEXT DEFAULT '{}',   -- JSON: {rel_path: content},共享知识快照交付(event-conversation-design.md §3.1.1)
    project_info_file_urls TEXT DEFAULT '',       -- project-info 文件的 OBS 临时 URL 列表（JSON 数组，见 knowledge-obs-design）
    knowledge_file_urls    TEXT DEFAULT '',       -- 知识文件的 OBS 临时 URL 列表（JSON 数组，见 knowledge-obs-design）
    attachments        TEXT DEFAULT '[]',         -- Issue #4555：Issue 附件派发清单（JSON [{filename,url,size,is_image,expires_at,storage_key,local_path}]）
    pool_engine_ids    TEXT DEFAULT '',           -- 限定广播引擎列表（JSON 数组如[76,77]，空=全量广播）
    pool_engine_uids   TEXT DEFAULT '',           -- Issue #646: pool_engine_ids 的 uid 语义镜像（JSON 数组，双读期双写）
    pool_selector      TEXT,                      -- Issue #1208: selector 标签池（JSON {"tags":[...]}，与两池列三列语义互斥；TEXT NULL 无 DEFAULT，#627 MySQL 教训）
    engine_uid         VARCHAR(36) DEFAULT NULL,  -- Issue #646: runtime_id 的 uid 引用（孤儿/历史置 NULL）
    engine_name_snapshot TEXT DEFAULT '',         -- Issue #646: 引擎展示名快照（引擎删除后历史可读）
    pool_engine_source TEXT DEFAULT '',           -- pool_engine_ids 来源：scene=用户场景绑定 / auto=自动选择 / directed=engine_config.runtime_id 定向锁定 / scene_missing=场景未在仓内 scene pool 登记（Issue #3790，与 agent_tasks 降级判别、事件 payload 共用，local-claimer 设计 + Issue #2791）
    pool_explicit     INTEGER DEFAULT 0,          -- Issue #5978：1=pool_engine_ids 是用户显式圈定的引擎实例集合（场景绑定/定向/Chat 指定），0=无约束广播或系统自动选择；仅记录集合来源，认领侧不读本列（集合非空即放行，见 #6719）
    engine_priorities  TEXT DEFAULT '',           -- Issue #3564：实例绑定优先级映射（JSON {"<engine_id>":1..9}，1 最高；空=未配置=旧行为）
    status            TEXT DEFAULT 'queued', -- queued/dispatched/running/pending_self_report/completed/failed/timeout_failed/cancelled（Issue #537 新增 pending_self_report 中间态 + timeout_failed 终态）
    session_retry_count INTEGER DEFAULT 0,   -- Issue #4346：session/new 超时「换引擎重试」专用计数（与 #403 瞬时重试共用的 attempts 解耦，历史 attempts 不再吞掉重试）
    session_conflict_retry_count INTEGER DEFAULT 0,
    exit_code         INTEGER DEFAULT NULL,
    result_text       MEDIUMTEXT DEFAULT '',
    errors            MEDIUMTEXT DEFAULT '',
    stderr            MEDIUMTEXT DEFAULT '',
    usage_json        MEDIUMTEXT DEFAULT '{}',
    started_at        TEXT DEFAULT NULL,
    completed_at      TEXT DEFAULT NULL,
    pending_since     TEXT DEFAULT NULL,     -- 进入 pending_self_report 的时刻（Issue #537：主控停机等 worker 自报的超时基准）
    created_at        TEXT DEFAULT (datetime('now')),
    serial_wait_since TEXT DEFAULT NULL,     -- Issue #3635：最近一次进入 queued 的 900s 硬窗口计时基线（占槽/回收/回炉/重派刷新，claim→running 清空；不改写 created_at 的 FIFO/年龄语义）
    no_session_redispatch_count INTEGER DEFAULT 0,  -- Issue #3635：无会话自动重派专用计数（与通用 attempts 解耦）
    recovery_attempts INTEGER DEFAULT 0,  -- Issue #6670：no-session 与 no-progress 共享的恢复预算（两路重派共用，避免各自上限叠加提前判死）
    queue_throttle_streak INTEGER DEFAULT 0,  -- Issue #5400：连续容量预检 throttle 次数（≥3 进入停放退避）
    queue_parked_until  TEXT DEFAULT NULL,    -- Issue #5400：停放至（容量预检回池退避截止时刻；到期或槽位释放唤醒后清空）
    queue_long_alerted_at TEXT DEFAULT NULL,  -- Issue #5400：长排队（>900s）告警幂等键（每排队轮次最多 1 条）
    sandbox_local_seq INTEGER DEFAULT NULL,  -- Issue #6617：沙箱侧回写的非 live 原始序号（event_seq 不可解析时留审计）
    seq_domain_mismatch TEXT DEFAULT ''      -- Issue #6617：event_seq 域校验拒绝原因（空=通过）
)
"""

_TASK_MESSAGES_DDL = """
CREATE TABLE IF NOT EXISTS task_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,           -- agent_tasks.id
    seq        INTEGER NOT NULL,        -- worker 侧单调序号(顺序/去重/增量拉取三合一)
    type       TEXT NOT NULL,           -- step_start|text|reasoning|tool_use|step_finish|error|done
    tool       TEXT DEFAULT '',         -- tool_use 工具名
    content    MEDIUMTEXT DEFAULT '',         -- text/reasoning/error 内容
    input_json MEDIUMTEXT DEFAULT '',         -- tool_use 入参 JSON(服务端已脱敏)
    output     TEXT DEFAULT '',         -- tool_result 输出(worker 截断 8192)
    -- tool_use/tool_finish 的 ACP toolCallId（Issue #3819；存量库由 202611260004 补列）
    tool_call_id VARCHAR(128) DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    -- agent|user：谁产生这条消息（202611160001 引入，同步进基表 DDL）
    actor      VARCHAR(128) NOT NULL DEFAULT 'agent',
    UNIQUE(task_id, seq)
)
"""

_AGENT_TYPE_RUNTIME_POOL_DDL = """
CREATE TABLE IF NOT EXISTS agent_type_runtime_pool (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_type   TEXT NOT NULL,              -- vod / issue / coding / qa / sre
    runtime_id   INTEGER NOT NULL,           -- agent_runtimes.id(Worker 上的引擎实例)
    weight       INTEGER NOT NULL DEFAULT 1, -- 调度权重(≥1)
    priority     INTEGER NOT NULL DEFAULT 5, -- 池内优先级(1 高)
    enabled      INTEGER NOT NULL DEFAULT 1, -- 软摘除(保留绑定但不参与调度)
    remark       TEXT DEFAULT '',
    created_at   TEXT DEFAULT (datetime('now')),
    UNIQUE (agent_type, runtime_id)
)
"""

_RUNTIME_CREDENTIALS_DDL = """
CREATE TABLE IF NOT EXISTS runtime_credentials (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash   TEXT NOT NULL,             -- sha256(rta_xxx),不存明文
    name         TEXT NOT NULL UNIQUE,      -- 凭据名=worker 名,全局唯一(可改名)
    device_name  TEXT DEFAULT '',           -- 首次注册时回填(边端自报,辅助展示)
    scope        TEXT DEFAULT 'user',       -- user(个人)/repo(仓库)/global(全局),默认个人
    owner_id     TEXT DEFAULT '',           -- 仓库 scope 时存 repo 全名(如 owner/repo);个人/全局为 ''
    owner_name   TEXT DEFAULT '',           -- 归属用户 user_name(生成凭据的当前登录用户)
    repo_key     TEXT DEFAULT NULL,         -- 关联项目 repo_key（scope=user 时存）
    credential_uid VARCHAR(36) DEFAULT NULL,-- Issue #646 凭据稳定键(UUIDv4,一次性终身不变;与迁移 202611080011 _ensure_column 同形,新库免迁移即带)
    cred_type    VARCHAR(32) NOT NULL DEFAULT 'worker', -- worker(普通设备)/sandbox(沙箱 worker)
    platform     VARCHAR(32) NOT NULL DEFAULT '',        -- cred_type=sandbox 时的沙箱平台(cubesandbox/devbox)
    -- Issue #6734：worker（凭据）维度总并发上限。同 credential_id 下全部引擎的
    -- running/dispatched 合计达到本值即拒绝新认领（worker_saturated）。0=不限额，
    -- 存量未配置行为不变。老库由迁移 202612210004 补列，新库建表即带。
    max_concurrent INTEGER DEFAULT 0,
    device_state VARCHAR(24) DEFAULT 'active',
    device_state_at VARCHAR(64) DEFAULT '',
    status       TEXT DEFAULT 'active',     -- active / revoked
    last_seen_at TEXT DEFAULT NULL,
    last_ip      TEXT DEFAULT '',           -- 最近注册/心跳来源 IP(展示用,不入唯一键)
    created_at   TEXT DEFAULT (datetime('now')),
    UNIQUE (token_hash)
)
"""

# Issue #5237：repo 作用域凭据的多仓绑定集合。`runtime_credentials.repo_key/owner_id`
# 保留为**主仓库**（集合首个）供引擎注册/场景同步等单值消费方使用；授权与派发判定
# 以本表 ∪ 主仓库为有效集合。唯一键保证重复写幂等；两条索引分别支撑「按凭据取集合」
# 与「按仓反查可用凭据」。
_RUNTIME_CREDENTIAL_REPOS_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_runtime_credential_repos (
    id            VARCHAR(64) PRIMARY KEY,    -- uuid7_str 生成(D105 数据库主键口径)
    credential_id INTEGER NOT NULL,           -- runtime_credentials.id
    repo_key      TEXT NOT NULL,              -- 绑定仓库(平台前缀形式,如 gitcode:owner/repo)
    seq           INTEGER NOT NULL DEFAULT 0, -- 写入序(集合首个=主仓库);UUID 主键不保证同毫秒有序
    created_at    TEXT DEFAULT (datetime('now')),
    UNIQUE (credential_id, repo_key)
)
"""

_ISSUE_STATE_DDL = """
CREATE TABLE IF NOT EXISTS issue_state (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key     TEXT NOT NULL,
    issue_id     TEXT NOT NULL,             -- 如 "#5"
    stage        TEXT NOT NULL DEFAULT 'vod',   -- vod/issue/coding/qa/sre/done
    owner_agent  TEXT NOT NULL DEFAULT 'vod',   -- 当前归属 agent(= 最新被交办者)
    assignee     TEXT DEFAULT '',          -- Issue 责任人(GitCode assignee,可为 grape_bot 或用户)
    a2a_seq      INTEGER,                   -- 触发当前 stage 的 A2A 事件 seq
    scene_id     TEXT DEFAULT '',          -- Issue 级开发场景（VOD 判定，空=回退仓库默认）
    parent_issue_id TEXT DEFAULT '',      -- 父任务 Issue ID（如 "#20"，空=普通任务）
    is_subtask_mode INTEGER DEFAULT 0,    -- 1=多任务模式（Issue Agent 应拆分子任务）
    scene_user_id VARCHAR(36) DEFAULT '',  -- 用户级场景的创建者 ID（''=非用户级；D105 UUID 字符串）
    allow_scene_override INTEGER DEFAULT 0, -- 允许场景覆盖（B2 收编字段，issue_state 兼容）
    updated_at   TEXT DEFAULT (datetime('now')),
    created_at   TEXT DEFAULT (datetime('now')),
    UNIQUE (repo_key, issue_id)
)
"""

_ISSUE_AGENT_SESSION_DDL = """
CREATE TABLE IF NOT EXISTS issue_agent_session (
    id                TEXT PRIMARY KEY,          -- uuid,agent_tasks.issue_session_id 外键
    repo_key          TEXT NOT NULL,
    agent_type        TEXT NOT NULL,
    issue_id          TEXT NOT NULL,             -- 如 "#5"(对应 event.json 的 issue_num)
    runtime_session_id TEXT DEFAULT '',          -- 引擎 --session 续接指针(Issue 级,opencode/hermes)
    session_engine     TEXT DEFAULT '',          -- 指针产出的引擎名(opencode/hermes/codearts/codex),跨引擎守卫用
    status            TEXT DEFAULT 'idle',       -- idle / running / failed
    last_active_at    TEXT DEFAULT (datetime('now')),
    created_at        TEXT DEFAULT (datetime('now')),
    UNIQUE (repo_key, agent_type, issue_id)
)
"""

_EVENT_THREAD_DDL = """
CREATE TABLE IF NOT EXISTS event_thread (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    anchor_seq  INTEGER NOT NULL,           -- 锚点事件 seq(对话对象 = 处理该事件的 agent)
    repo_key    TEXT NOT NULL,
    issue_id    TEXT DEFAULT '',            -- 关联 Issue(如 '#5';无关联事件为 '')
    agent_type  TEXT NOT NULL,              -- vod/issue/coding/qa/sre
    role        TEXT NOT NULL,              -- user / agent
    content     MEDIUMTEXT NOT NULL,
    created_by  TEXT DEFAULT '',
    created_at  TEXT DEFAULT (datetime('now')),
    task_id     TEXT DEFAULT '',            -- 对话任务 ID（持久化查询，对齐 Chat Agent）
    generate_status INTEGER DEFAULT NULL    -- 1=生成中 2=成功 3=失败 4=中断
)
"""

_ENGINE_CAPABILITIES_DDL = """
CREATE TABLE IF NOT EXISTS engine_capabilities (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    runtime_id  INTEGER NOT NULL,
    tag         TEXT NOT NULL,
    max_concurrent INTEGER DEFAULT 1,
    priority    INTEGER DEFAULT 50,
    enabled     INTEGER DEFAULT 1,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE(runtime_id, tag)
)
"""

_SCENE_CATEGORY_DDL = """
CREATE TABLE IF NOT EXISTS scene_category (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    slug        VARCHAR(64) DEFAULT '',
    icon        TEXT DEFAULT '',
    order_num   INTEGER DEFAULT 0,
    is_active   INTEGER DEFAULT 1,
    created_by  VARCHAR(64) DEFAULT '',
    updated_by  VARCHAR(64) DEFAULT '',
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (name),
    UNIQUE (slug)
)
"""

_SCENE_ENGINE_DETACH_LOG_DDL = """
CREATE TABLE IF NOT EXISTS scene_engine_detach_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scene_row_id INTEGER NOT NULL,        -- devops_pipeline_scene.id
    repo_key    TEXT DEFAULT '',
    scene_id    TEXT DEFAULT '',          -- 场景 scene_id（非 market id）
    node_tag    TEXT DEFAULT '',          -- 被移除绑定的节点标签（coding/qa/sre…）
    runtime_id  INTEGER NOT NULL,         -- 被移除的引擎 id
    runtime_name TEXT DEFAULT '',         -- 引擎名（快照，防 runtime 行后续变更）
    detached_at TEXT DEFAULT (datetime('now')),
    reason      TEXT DEFAULT '',          -- 触发原因（offline_timeout 等）
    affected_autopilot_tasks TEXT DEFAULT '[]',  -- 仍绑定该引擎的巡检任务 [{id,name}]（两表协同提示用）
    rebound_at  TEXT DEFAULT ''           -- 用户重绑时间（非空=不再提示）
)
"""

_ENGINE_LIFECYCLE_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_engine_lifecycle_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    runtime_id  INTEGER NOT NULL,              -- agent_runtimes.id
    runtime_name TEXT DEFAULT '',              -- 引擎名快照
    kind        TEXT NOT NULL,                 -- spawn_fail_alarm / spawn_fail_degraded / recovered / manual_readd
    scene_row_id INTEGER DEFAULT 0,            -- devops_pipeline_scene.id（加回相关）
    node_tag    TEXT DEFAULT '',               -- 场景节点标签
    detail      TEXT DEFAULT '{}',             -- JSON：计数/时长/对账任务快照
    created_at  TEXT DEFAULT (datetime('now'))
)
"""

_DISTRIBUTED_LOCKS_DDL = """
CREATE TABLE IF NOT EXISTS distributed_locks (
    lock_key    VARCHAR(128) NOT NULL,          -- 锁唯一 key（如 'upload_cleanup'）
    holder      VARCHAR(128) NOT NULL,          -- 锁持有者标识（hostname-随机hex）
    locked_at   BIGINT       NOT NULL DEFAULT 0, -- 获取锁时间戳（秒）
    expires_at  BIGINT       NOT NULL DEFAULT 0, -- 锁过期时间戳（秒），过期可被抢占
    update_at   BIGINT       NOT NULL DEFAULT 0, -- 最后更新时间戳（排查用）
    created_at  BIGINT       NOT NULL DEFAULT 0, -- 锁记录首次创建时间戳（排查用）
    PRIMARY KEY (lock_key)
)
"""

_BRANCH_GUARD_STATE_DDL = """
CREATE TABLE IF NOT EXISTS branch_guard_state (
    repo_key            VARCHAR(255) NOT NULL DEFAULT '',
    head_branch         VARCHAR(255) NOT NULL DEFAULT '',
    expected_remote_sha VARCHAR(64)  NOT NULL DEFAULT '',
    pr_number           INTEGER      NOT NULL DEFAULT 0,
    base_branch         VARCHAR(255) NOT NULL DEFAULT '',
    updated_at          VARCHAR(40)  NOT NULL DEFAULT '',
    pending_expected_sha VARCHAR(64) NOT NULL DEFAULT '',
    pending_prev_sha    VARCHAR(64)  NOT NULL DEFAULT '',
    PRIMARY KEY (repo_key, head_branch)
)
"""

DISTRIBUTED_LOCKS_DDL = _DISTRIBUTED_LOCKS_DDL
BRANCH_GUARD_STATE_DDL = _BRANCH_GUARD_STATE_DDL

_AUTOPILOT_EXECUTIONS_DDL = """
CREATE TABLE IF NOT EXISTS autopilot_executions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER NOT NULL,                    -- 外键 -> autopilot_tasks.id
    status          TEXT NOT NULL DEFAULT 'pending',     -- pending/running/success/failed/retrying
    retry_count     INTEGER NOT NULL DEFAULT 0,          -- 已重试次数
    result          MEDIUMTEXT DEFAULT '',               -- 执行结果摘要
    params_json     MEDIUMTEXT DEFAULT '',               -- 本次手动触发的运行参数（JSON）
    error           MEDIUMTEXT DEFAULT '',               -- 错误信息
    a2a_seq         INTEGER DEFAULT NULL,                -- 关联 agent_tasks.event_seq（=exec_id）
    started_at      TEXT DEFAULT '',                     -- 开始时间
    completed_at    TEXT DEFAULT '',                     -- 完成时间
    created_at      TEXT DEFAULT (datetime('now')),
    -- v3.0 新增字段
    agent_type      TEXT DEFAULT '',                     -- 执行快照
    findings_json   MEDIUMTEXT DEFAULT '',               -- findings list JSON
    -- Issue #1546：执行记录直接持有的 agent_tasks.id（非 events.seq），反查唯一权威来源
    agent_task_id   TEXT DEFAULT NULL,                   -- agent_tasks.id（字符串，空=历史行）
    -- Feishu subscription notification: terminal-state notify idempotency guard
    notified        INTEGER NOT NULL DEFAULT 0,          -- 0=pending 1=notified (prevents double-send from two terminal hooks)
    -- Issue #3800：失败分类（ENGINE_OFFLINE / BINDING_STALE / 空=普通失败）。调度收口据此
    -- 决定走退避/熔断通道还是普通重试路径；落列而非解析 error 文案，避免文案改动断链。
    error_code      TEXT DEFAULT ''
)
"""

_CUL_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_credential_usage_log (
    id TEXT PRIMARY KEY,
    credential_id TEXT NOT NULL,
    credential_kind TEXT NOT NULL DEFAULT 'repo_credentials',
    user_id VARCHAR(36) NOT NULL,
    repo_key TEXT DEFAULT '',
    initiating_actor_id VARCHAR(36) DEFAULT '',
    executor_context TEXT DEFAULT '',
    operation TEXT DEFAULT '',
    created_at TEXT DEFAULT ''
)
"""

_SC_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_system_credentials (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    scope_type VARCHAR(16) NOT NULL,
    scope_id VARCHAR(64) NOT NULL,
    cred_type VARCHAR(64) NOT NULL,
    value TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (scope_type, scope_id, cred_type)
)
"""

_CHANNEL_HEALTH_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_channel_health (
    installation_id     VARCHAR(191) PRIMARY KEY,
    channel_type        VARCHAR(32) NOT NULL DEFAULT '',
    instance_id         VARCHAR(128) NOT NULL DEFAULT '',
    owner_id            VARCHAR(36) NOT NULL DEFAULT '',
    paused              INTEGER NOT NULL DEFAULT 0,
    last_pause_at       DOUBLE NOT NULL DEFAULT 0,
    next_retry_at       DOUBLE NOT NULL DEFAULT 0,
    pause_count         INTEGER NOT NULL DEFAULT 0,
    consecutive_pauses  INTEGER NOT NULL DEFAULT 0,
    last_pause_reason   VARCHAR(200) NOT NULL DEFAULT '',
    last_resume_at      DOUBLE NOT NULL DEFAULT 0,
    last_ok_at          DOUBLE NOT NULL DEFAULT 0,
    alert_state         VARCHAR(16) NOT NULL DEFAULT '',
    alerted_at          DOUBLE NOT NULL DEFAULT 0,
    alert_reason        VARCHAR(200) NOT NULL DEFAULT '',
    degraded_count      INTEGER NOT NULL DEFAULT 0,
    last_degraded_at    DOUBLE NOT NULL DEFAULT 0,
    last_degraded_to    VARCHAR(32) NOT NULL DEFAULT '',
    last_degraded_ok    INTEGER NOT NULL DEFAULT 0,
    last_recover_action VARCHAR(32) NOT NULL DEFAULT '',
    last_recover_at     DOUBLE NOT NULL DEFAULT 0,
    updated_at          DOUBLE NOT NULL DEFAULT 0
)
"""

_TAKEOVER_SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS takeover_sessions (
    id                VARCHAR(64) PRIMARY KEY,
    active_key        VARCHAR(64) DEFAULT NULL,
    task_id           VARCHAR(64) NOT NULL,
    event_seq         INTEGER NOT NULL DEFAULT 0,
    repo_key          VARCHAR(255) NOT NULL DEFAULT '',
    issue_id          VARCHAR(32) NOT NULL DEFAULT '',
    agent_type        VARCHAR(32) NOT NULL DEFAULT '',
    -- D105 口径：账号 id 是 uuid 字符串（grape_accounts.id VARCHAR(36)），
    -- INTEGER 会在这里 int() 崩（ValueError），统一 VARCHAR(36)。
    user_id           VARCHAR(36) NOT NULL DEFAULT '0',
    username          VARCHAR(128) NOT NULL DEFAULT '',
    runtime_id        INTEGER NOT NULL DEFAULT 0,
    platform          VARCHAR(32) NOT NULL DEFAULT '',
    host              VARCHAR(128) NOT NULL DEFAULT '',
    client_version    VARCHAR(64) NOT NULL DEFAULT '',
    status            VARCHAR(16) NOT NULL DEFAULT 'active',
    token_sha256      VARCHAR(64) NOT NULL DEFAULT '',
    token_expires_at  INTEGER NOT NULL DEFAULT 0,
    token_issued_at   INTEGER NOT NULL DEFAULT 0,
    handoff_seq       INTEGER NOT NULL DEFAULT 0,
    next_agent        VARCHAR(32) NOT NULL DEFAULT '',
    -- Issue #4361：接管租约 + 运行代际围栏
    --   lease_expires_at：租约到期（epoch 秒）；progress/status/renew/attach 滚动续租，
    --                     上限 = token_expires_at；过期由 sweeper 回收重派。
    --   last_heartbeat_at：最近一次心跳（epoch 秒），仅观测用。
    --   generation：同一事件的运行代际（会话创建时 MAX+1）；旧代写入 409 stale_run。
    lease_expires_at  INTEGER NOT NULL DEFAULT 0,
    last_heartbeat_at INTEGER NOT NULL DEFAULT 0,
    generation        INTEGER NOT NULL DEFAULT 0,
    bundle_json       MEDIUMTEXT,
    warnings_json     TEXT,
    summary           MEDIUMTEXT,
    evidence          MEDIUMTEXT,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now')),
    finished_at       TEXT DEFAULT ''
)
"""

# Issue #3580/P3：webhook 事件持久收件箱（入队与消费同在 Event 进程）。
# 幂等键 = (repo_key, delivery_id)；delivery_id 取平台投递 ID 头，缺失则用 body sha256。
# claim_owner + lease_expires_at 提供租约（进程崩溃后过期可被重放消费）。
# Issue #3580 复审：last_error 曾写成 `TEXT NOT NULL DEFAULT ''` —— MySQL 下 TEXT 列
# 带不了字面默认值（兼容层会剥掉），严格模式里任何不写该列的 INSERT 直接 1364。
# 改可空 MEDIUMTEXT，入队显式写 ''；存量库由迁移 202611243003 收敛。
# A12（Gate 7）：`id` 是投递句柄（claim/renew/finish 全按 id 定位，也对外返回），
# **不得**用自增整数——主备重建/跨库搬迁/回绕后 inbox_id 不再全局唯一，日志与重试
# 台账会指向另一条投递。改为客户端生成的 UUID（32 位 hex），入队即写入。
_WEBHOOK_INBOX_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_webhook_inbox (
    id VARCHAR(64) PRIMARY KEY,
    repo_key VARCHAR(255) NOT NULL,
    provider VARCHAR(64) NOT NULL DEFAULT '',
    delivery_id VARCHAR(128) NOT NULL,
    event_header VARCHAR(128) NOT NULL DEFAULT '',
    payload MEDIUMTEXT NOT NULL,
    headers TEXT NOT NULL DEFAULT '{}',
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    claim_owner VARCHAR(128) NOT NULL DEFAULT '',
    claimed_at VARCHAR(32) NOT NULL DEFAULT '',
    lease_expires_at VARCHAR(32) NOT NULL DEFAULT '',
    next_attempt_at VARCHAR(32) NOT NULL DEFAULT '',
    last_error MEDIUMTEXT DEFAULT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    finished_at VARCHAR(32) NOT NULL DEFAULT '',
    UNIQUE(repo_key, delivery_id)
)
"""

_WEBHOOK_INBOX_ARCHIVE_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_webhook_inbox_archive (
    repo_key VARCHAR(255) NOT NULL,
    provider VARCHAR(64) NOT NULL DEFAULT '',
    delivery_id VARCHAR(128) NOT NULL,
    event_header VARCHAR(128) NOT NULL DEFAULT '',
    payload MEDIUMTEXT NOT NULL,
    headers TEXT NOT NULL DEFAULT '{}',
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    claim_owner VARCHAR(128) NOT NULL DEFAULT '',
    claimed_at VARCHAR(32) NOT NULL DEFAULT '',
    lease_expires_at VARCHAR(32) NOT NULL DEFAULT '',
    next_attempt_at VARCHAR(32) NOT NULL DEFAULT '',
    last_error MEDIUMTEXT DEFAULT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    finished_at VARCHAR(32) NOT NULL DEFAULT '',
    archived_at TEXT DEFAULT (datetime('now')),
    UNIQUE(repo_key, delivery_id, archived_at)
)
"""

_WEBHOOK_INBOX_INDEXES = (
    ("grape_t_webhook_inbox", "idx_webhook_inbox_status_created",
     "(status, created_at(20))", "(status, created_at)"),
    ("grape_t_webhook_inbox_archive", "idx_webhook_inbox_archived",
     "(archived_at)", "(archived_at)"),
)

# Issue #3818：autopilot 同一载荷重复投递熔断 + 死信台账（归属 runtime）。
# 调度器在「建 execution 之前」按归一化 payload hash 计数，超阈值停派并告警；
# fake completion 降级 failed 也写同一行（failure_count），避免拒绝被无限重试放大。
_AUTOPILOT_PAYLOAD_GUARD_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_autopilot_payload_guard (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    payload_hash VARCHAR(64) NOT NULL,
    task_id INTEGER NOT NULL DEFAULT 0,
    repo_key VARCHAR(255) NOT NULL DEFAULT '',
    dispatch_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    status VARCHAR(32) NOT NULL DEFAULT 'active',
    reason VARCHAR(128) NOT NULL DEFAULT '',
    first_seen_at VARCHAR(32) NOT NULL DEFAULT '',
    last_seen_at VARCHAR(32) NOT NULL DEFAULT '',
    updated_at VARCHAR(32) NOT NULL DEFAULT '',
    UNIQUE(payload_hash)
)
"""

# Issue #4366：events.agent_logs 的 append-only 落库表。
#
# 背景：report_messages 曾在进程级全局 db_lock 内对 events.agent_logs 做
# 「SELECT 全量 → 拼接 → UPDATE 整列」。生产单行最大 852,523 字符（≈833KB），
# 四主控并发回报时整列重写 + InnoDB 行锁排队，把 db_lock 拖成 78–121s。
#
# 形态：每条日志一行（PK(event_seq, idx) 天然幂等），写入只 INSERT、上限靠
# 窗口 DELETE；读侧倒序取再正序拼装（event_store.get_agent_logs）。
# idx = 事件内单调序号（1 起）；truncated=1 表示该条 data 序列化超 8KB 被截断。
# 旧列 events.agent_logs 保留一段灰度期作双读回退（存量迁移置 NULL）。
_EVENT_AGENT_LOGS_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_event_agent_logs (
    event_seq  BIGINT      NOT NULL,
    idx        INTEGER     NOT NULL,
    type       VARCHAR(64) NOT NULL DEFAULT 'log',
    ts         VARCHAR(64) DEFAULT '',
    data       MEDIUMTEXT,
    truncated  TINYINT     NOT NULL DEFAULT 0,
    PRIMARY KEY (event_seq, idx)
)
"""

# Issue #4366：存量清理快照（供迁移回滚恢复 events.agent_logs）。
_EVENT_AGENT_LOGS_BACKUP_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_event_agent_logs_backup (
    event_seq  BIGINT NOT NULL,
    agent_logs MEDIUMTEXT,
    created_at VARCHAR(64) DEFAULT '',
    PRIMARY KEY (event_seq)
)
"""

# Issue #5490：缺件插件请求的统一确认队列（B3 契约 / #1089 挂点）。
# `plugin_negotiation._enqueue_unified_queue` 已 INSERT，此前 schema 无该表 →
# 每次入队异常被吞成 comment 通道降级。列形态与既有测试/INSERT 逐字对齐；
# 归属 runtime 域（queue 由 runtime 侧 owner_db("runtime") 读写）。
_GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin_install_requests (
    id          TEXT PRIMARY KEY,
    plugin_name TEXT NOT NULL,
    version     TEXT DEFAULT '',
    source      TEXT DEFAULT 'skill_ref',
    runtime_id  INTEGER DEFAULT 0,
    repo_key    TEXT DEFAULT '',
    agent_type  TEXT DEFAULT '',
    status      TEXT DEFAULT 'queued',
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now'))
)
"""

# A7（PR #2871）：队列读侧按 runtime_id / repo_key 过滤、ORDER BY id DESC——补查询
# 索引。双后端列定义同 _WEBHOOK_INBOX_INDEXES 范式（MySQL：无 IF NOT EXISTS、TEXT
# 列必须给前缀长度；SQLite：支持 IF NOT EXISTS、不支持前缀长度），由迁移 ensure 侧
# 按后端择一执行，任一后端静默跳过都会让索引治理单边生效。
_PLUGIN_INSTALL_REQUESTS_INDEXES = (
    ("grape_t_plugin_install_requests", "idx_plugin_install_requests_runtime",
     "(runtime_id)", "(runtime_id)"),
    ("grape_t_plugin_install_requests", "idx_plugin_install_requests_repo",
     "(repo_key(255))", "(repo_key)"),
)

# Issue #6102：pulls create 携带 auto_close_issues=true 时「合入后自动关闭」登记表。
# 创建阶段只登记待关闭（status=pending），由 pull_request_merged 事件原子认领并关闭；
# 防止上游平台（GitCode close_related_issue）在创建阶段即关单而阻断 A2A 交办。
# status: pending / closing / closed / failed；issue_number 保留平台原生 ident（gitee IK*）。
_PR_ISSUE_AUTO_CLOSE_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_pr_issue_auto_close (
    repo_key     VARCHAR(255) NOT NULL DEFAULT '',
    pr_number    BIGINT       NOT NULL DEFAULT 0,
    issue_number VARCHAR(64)  NOT NULL DEFAULT '',
    status       VARCHAR(16)  NOT NULL DEFAULT 'pending',
    reason       VARCHAR(64)  NOT NULL DEFAULT '',
    created_at   VARCHAR(64)  NOT NULL DEFAULT '',
    updated_at   VARCHAR(64)  NOT NULL DEFAULT '',
    PRIMARY KEY (repo_key, pr_number, issue_number)
)
"""

# Issue #2075：折叠承载 PR 合入后的终结登记表。
# 与「合入后自动关闭」分表：同一 (repo, pr, issue) 可能同时存在普通待关闭登记，
# 共用一张表会让 reason/status 互相覆盖。status 语义：
# pending（已登记待终结）/ closing（认领执行中）/ notified（本地已终结、评论已发，
# 只剩 VCS 关闭）/ closed（终态）/ failed（可重试）。
_FOLDED_TERMINAL_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_folded_terminal (
    repo_key     VARCHAR(255) NOT NULL DEFAULT '',
    carrier_pr   BIGINT       NOT NULL DEFAULT 0,
    issue_number VARCHAR(64)  NOT NULL DEFAULT '',
    status       VARCHAR(16)  NOT NULL DEFAULT 'pending',
    source       VARCHAR(32)  NOT NULL DEFAULT '',
    created_at   VARCHAR(64)  NOT NULL DEFAULT '',
    updated_at   VARCHAR(64)  NOT NULL DEFAULT '',
    PRIMARY KEY (repo_key, carrier_pr, issue_number)
)
"""

# Issue #6158：任务提交绑定（commit binding）权威读回表。
#
# 认领/建树成功后由 Worker 或控制端写入本任务对应的隔离工作区与提交三元组
# （workspace_id + task_sha + head_ref/base_ref），供 tasks current 自省与
# GET /api/tasks/commit-binding 独立核验；task_sha 同时作为 CAS 写入
# （expected_old_sha）的比较基准，冲突返回结构化错误码，避免并发丢失更新。
_AGENT_TASK_COMMIT_BINDINGS_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_task_commit_bindings (
    task_id      VARCHAR(191) PRIMARY KEY,
    repo_key     VARCHAR(255) DEFAULT '',
    workspace_id VARCHAR(1024) DEFAULT '',
    task_sha     VARCHAR(64)  DEFAULT '',
    head_ref     VARCHAR(255) DEFAULT '',
    base_ref     VARCHAR(255) DEFAULT '',
    created_at   VARCHAR(64)  DEFAULT '',
    updated_at   VARCHAR(64)  DEFAULT ''
)
"""

# Issue #6789：PR 订阅失败「处置登记」表。
# 只记录负责人对**某一条失败事件**的处置，不重写 events.status——原任务仍为 failed，
# 失败统计保持真实；看板是否移出「失败待处置」由该 PR 是否仍有未处置失败事件决定。
# 幂等键 (repo_key, pr_number, event_seq, actor)：同一负责人重复登记同一条失败只落一行。
_PR_FAILURE_DISPOSITION_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_pr_failure_disposition (
    id         VARCHAR(64) PRIMARY KEY,
    repo_key   VARCHAR(255) NOT NULL DEFAULT '',
    pr_number  BIGINT       NOT NULL DEFAULT 0,
    event_seq  BIGINT       NOT NULL DEFAULT 0,
    scene_id   VARCHAR(255) NOT NULL DEFAULT '',
    action     VARCHAR(64)  NOT NULL DEFAULT '',
    reason     TEXT         NOT NULL DEFAULT '',
    evidence   TEXT         NOT NULL DEFAULT '',
    actor      VARCHAR(128) NOT NULL DEFAULT '',
    created_at VARCHAR(64)  NOT NULL DEFAULT (datetime('now')),
    UNIQUE (repo_key, pr_number, event_seq, actor)
)
"""

# Issue #6789：介入建单票据表。
# 「介入解决」选择补验/排查等动作需要建单时，按 (repo_key, pr_number, event_seq) 唯一
# 复用已有介入单，重复点击/重试不重复建单；issue_number 指向实际创建的需求。
# 与处置登记分表：建单幂等键是事件维度（谁点都一样），处置幂等键含处置人。
_PR_INTERVENTION_TICKET_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_pr_intervention_ticket (
    id           VARCHAR(64) PRIMARY KEY,
    repo_key     VARCHAR(255) NOT NULL DEFAULT '',
    pr_number    BIGINT       NOT NULL DEFAULT 0,
    event_seq    BIGINT       NOT NULL DEFAULT 0,
    scene_id     VARCHAR(255) NOT NULL DEFAULT '',
    action       VARCHAR(64)  NOT NULL DEFAULT '',
    issue_number VARCHAR(64)  NOT NULL DEFAULT '',
    actor        VARCHAR(128) NOT NULL DEFAULT '',
    created_at   VARCHAR(64)  NOT NULL DEFAULT (datetime('now')),
    UNIQUE (repo_key, pr_number, event_seq)
)
"""

_PR_READ_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_pr_read_ledger (
    id                 VARCHAR(64)  NOT NULL PRIMARY KEY,
    repo_key           VARCHAR(255) NOT NULL,
    pr_number          VARCHAR(64)  NOT NULL,
    caller_subject     VARCHAR(128) NOT NULL DEFAULT '',
    operation          VARCHAR(64)  NOT NULL,
    status             VARCHAR(32)  NOT NULL DEFAULT 'ok',
    fail_count         INTEGER      NOT NULL DEFAULT 0,
    last_status_code   VARCHAR(16)  NOT NULL DEFAULT '',
    last_failure_at    DOUBLE       NOT NULL DEFAULT 0,
    next_probe_at      DOUBLE       NOT NULL DEFAULT 0,
    pr_missing_since   DOUBLE       NOT NULL DEFAULT 0,
    created_at         DOUBLE       NOT NULL DEFAULT 0,
    updated_at         DOUBLE       NOT NULL DEFAULT 0,
    UNIQUE (repo_key, pr_number, caller_subject, operation)
)
"""

# Issue #6859：逐 (repo_key, pr_number) 的审查锚点表。
# 持久化「最近一次被审 head sha」，独立于任务工作区、跨会话可读；复评据此做增量
# diff，任务重建工作区后无需退回首审。唯一键 (repo_key, pr_number) 保证每 PR 一行，
# 重复 upsert 覆盖同一行；anchor_source/updated_by/updated_at 供来源与写入方追溯。
_PR_REVIEW_ANCHOR_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_pr_review_anchor (
    repo_key          VARCHAR(255) NOT NULL DEFAULT '',
    pr_number         BIGINT       NOT NULL DEFAULT 0,
    reviewed_head_sha VARCHAR(64)  NOT NULL DEFAULT '',
    anchor_source     VARCHAR(64)  NOT NULL DEFAULT '',
    updated_by        VARCHAR(191) NOT NULL DEFAULT '',
    updated_at        VARCHAR(64)  NOT NULL DEFAULT '',
    PRIMARY KEY (repo_key, pr_number)
)
"""
