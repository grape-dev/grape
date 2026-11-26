# Issue #3906 方案设计

## 为什么要「指标 + 告警」而不是只补日志

现有拒绝日志（Issue #3897 已补 token 指纹）能回答「两边 token 是否一致」，但回答不了
「这个仓到底丢了多少事件、要不要现在叫醒人」——分母（该仓总投递）只在日志里，没有指标就
没有比率。所以本方案分四层：**日志可定位 → 指标可计算 → 告警可触发 → 文档可执行**，
校验逻辑本身（#860 的恒定时间比较）一行不改。

## 1. 拒绝日志：hook 两级定位

`src/domains/runtime/routes/webhook.py`

- `_webhook_hook_id(headers, payload)`：请求头（`x-gitcode-hook-id` / `x-gitee-hook-id` /
  `x-gitlab-webhook-id` / `x-github-hook-id` / `x-hub-hook-id` / `x-hook-id` / `x-webhook-id`）
  → payload（`hook_id` / `hook.id`）→ `absent`。GitCode 实测多数不带 hook id，此时指纹是区分手段。
  取值经 `re.sub(r"[\x00-\x1f\x7f]", "", …)` 过滤控制字符（payload 外部可构造，防 Loki 行注入）。
- `_webhook_config(repo, provider)`：经 GSB 读 mgmt 的 `get_repo_webhook_config()`，**一次读**同时
  拿到 `webhook_token` 与 `webhook_id`；`_hook_id_label(cfg)` 输出 `managed_hook=<id|absent>`。
  这是**唯一能告诉运维「哪条 hook 是平台建的」**的字段。拒绝路径不再为 hook id 二次打 GSB。
- 三个验签入口（gitcode / github / generic）的拒绝日志统一带 `hook=`；token mismatch 另带
  `expected= / actual= / managed_hook=`。脱敏口径沿用 #3897：只输出 `sha256:` 前 12 位，绝不回显明文。
- generic 入口的 `reason` 由平台卡 `webhook_verify` 决定（`_verify_reject_reason`）：
  `token_compare` 卡（Gitee/GitLab 明文密码）失败 → `token_mismatch`（方言文案也叫
  "signature mismatch"，不能按文案猜）；请求只带 HMAC 签名头 → `signature_mismatch`；
  `missing*` → `missing_credentials`。

`src/domains/contracts/local/mgmt_local.py`：`get_repo_webhook_config()` 返回值补 `webhook_id`
（整行 `SELECT *` 已在手里，纯加法；远程契约是 dict 直透，无需改路由）。该列历史有字符串写入
（weekly-08 FR-23），取值走 `_as_int()` 宽松归一落 0——鉴权读路径上 int() 直抛会让整份配置归空、
该仓投递全变 unmanaged 404。

## 2. 指标：kernel 定义 + insight 注册

`src/kernel/webhook_metrics.py`（新增，与 `comment_metrics` / `startup_metrics` 同形态）：

| 指标 | 类型 | labels | 语义 |
|---|---|---|---|
| `grape_webhook_deliveries_total` | Counter | `provider` | 已解析出仓库、进入验签的投递数（比率分母） |
| `grape_webhook_rejected_total` | Counter | `provider`,`reason` | 被拒数 |

- `reason` 限枚举：`token_mismatch` / `signature_mismatch` / `missing_credentials` / `unmanaged` / `other`；
  **repo 不进 label**（单仓基数会随仓库数线性膨胀），repo 只在日志里。
- `install(registry)` 按 registry 幂等；未安装（worker 包无 prometheus_client / 未开 `METRICS_ADDR`）
  时 `record_*` 是 no-op；`install` 自身也把 `ImportError`（进程不带 prometheus_client）与
  `ValueError`（同一 registry 重名）一并降级为 `False`——`observability/__init__.py` 顶层就调
  `install()`，漏捕会把 ModuleNotFoundError 打到进程启动期。record 对所有已注册收集器同步计数
  （测试各自 new registry）。
- 注册点：`src/domains/insight/observability/__init__.py`（CollectorRegistry 归 insight 域持有，kernel 不 import domains）。

打点位置（三入口一致：解析出 repo 后记投递，每个拒绝分支记一次）：

| 入口 | 投递 | 拒绝 reason |
|---|---|---|
| `gitcode_webhook` | ✔ | `unmanaged` / `missing_credentials`（token 为空）/ `token_mismatch` |
| `_process_github_webhook` | ✔ | `unmanaged` / `missing_credentials` / `signature_mismatch` / `token_mismatch` |
| `generic_vcs_webhook` | ✔ | `unmanaged` / `missing_credentials`（方言 `missing*`）/ 由卡 `webhook_verify` 决定：`token_compare` → `token_mismatch`，`hmac` → `signature_mismatch` |

## 3. 告警：`deploy/alerts.yml`（grape-business 组）

- `GrapeWebhookRejected`：`increase(grape_webhook_rejected_total[10m]) > 0`（by provider,reason），`for: 5m`。
  拒绝不该是常态，出现即报；reason 直接给出分派依据。命名不限定 token——expr 覆盖全部
  reason，叫 `GrapeWebhookTokenMismatch` 会让值班误判「只与 token 有关」。
- **与基线 `GrapeWebhookTokenMismatch`（#3750，`alerts.yml` 下方 grape-business 组）的分工**：
  基线合入后同文件已存在 #3750 的同名规则（`sum by (repo)(increase(grape_webhook_token_mismatch_total[1m])) > 10`），
  本单**没有**改它的名（改名叙述只指本单新增规则的早期草稿名）。两条并行且互补：
  - `GrapeWebhookRejected`：provider+reason 维度**第一响应**，任何 reason、任何量级都报——
    现场 148 拒绝/h ≈ 2.5/min，不会触发 #3750 的 >10/min 阈值，靠本条才能被发现；
  - `GrapeWebhookTokenMismatch`：repo 维度**量级升级**，单仓 >10/min 持续 5 分钟才报，
    用于区分「某个仓在疯投」并直接给出仓名。
  同一次 403 被两个独立计数器各记一次是有意的（`grape_webhook_rejected_total` 与
  `grape_webhook_token_mismatch_total`）：粒度不同、响应不同；合并会让 provider 维度丢失
  或把 repo 放进 label 导致基数膨胀。
- `GrapeWebhookRejectRatioHigh`：15 分钟窗口内「拒绝条数 / 投递条数」> 0.05（by provider），`for: 15m`：
  ```
  sum by (provider) (increase(grape_webhook_rejected_total[15m]))
  / clamp_min(sum by (provider) (increase(grape_webhook_deliveries_total[15m])), 1) > 0.05
  and sum by (provider) (increase(grape_webhook_deliveries_total[15m])) >= 10
  ```
  **计数口径**（`increase`），不是速率口径：`clamp_min(分母, 1)` 的下限是「1 条投递」。
  旧写法用 `rate()` + `clamp_min(…, 1)`，rate 单位是每秒 → 下限实为 3,600 次/小时，
  现场 353 投递/h + 148 拒绝/h 被稀释成 4.1% < 5%，规则永不触发。
  低样本仓由 `>= 10` 条投递闸门抑制（取代旧 clamp_min 的「低基数放大」职责）；
  15m 代入现场（拒绝 ≈37 / 投递 ≈88）→ 41.9% 命中。

## 4. 文档

`docs/issue-3906/webhook-token-rotation.md`：双 token 并存窗口期的顺序（先加新 hook → 观察转正 →
再删旧 hook）、`managed_repos.webhook_token` 侧同步与回滚、以及「拒绝日志怎么读」的操作手册。
`docs/issue-3906/{spec,plan,task}.md` 三件套中 `task.md` 记录切片与提交对应关系。

## 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 新增日志字段踩 #860/#3897 脱敏红线 | 高 | 只输出 sha256 指纹，hook id 是平台内部 id 非凭据 |
| label 基数膨胀 | 中 | provider/reason 均枚举；repo 不入 label |
| 低投递量比率误报 | 中 | `for: 15m` + 15m 投递 `>= 10` 条闸门（`increase` 计数口径） |
| 指标不可用（worker 包） | 低 | install 失败降级 no-op，webhook 主流程零影响 |
| `get_repo_webhook_config` 加字段破坏契约测试 | 低 | 纯加法，现有断言只取已知键（`tests/contracts/test_issue_699_phase5_contracts.py` 无需改动） |

## 任务拆解

1. `src/kernel/webhook_metrics.py`（新增）+ insight 注册；
2. `webhook.py`：`_header_get` / `_webhook_hook_id`（控制字符过滤）/ `_webhook_config` /
   `_hook_id_label` / `_verify_reject_reason` + 三入口打点与日志字段；
3. `mgmt_local.py` / `mgmt_service.py`：`webhook_id` 透出（`_as_int` 宽松归一）；
4. `deploy/alerts.yml`：两条规则（`GrapeWebhookRejected` / `GrapeWebhookRejectRatioHigh` 计数口径）；
5. `docs/issue-3906/*`：spec / plan / task / 轮换手册；
6. `tests/runtime/test_issue_3906_webhook_reject_observability.py`：指纹、hook id 优先级、
   指标递增、reason 卡分派、告警规则口径、单次读与脏值容错；
7. `.github/workflows/lint.yml`：把上述用例纳入 CI（此前只在本地跑 = 回归无门禁）。
