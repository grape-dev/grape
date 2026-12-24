# 凭据信封密钥分离 + 存量迁移（011）

一句话：**凭据加密用的钥匙，不能和登录 token 的签名钥匙是同一把。**

## 1. 修的是什么（两个问题）

| # | 旧行为 | 后果 |
|---|---|---|
| 1 | `credential_keys` 没配时，AES-256-GCM 密钥 = `sha256(JWT_SECRET)` | 一把钥匙两用：`JWT_SECRET` 泄露（例如容器里读 `/proc/1/environ`）→ 全部存量 bot token / PAT 可解密 |
| 2 | 派生只有一轮 `sha256`，没有盐、没有域分隔 | 输入可预测（HS256 密钥就是字符串），同一起源密钥在不同安装/不同用途间派生出可复用字节 |

## 2. 改后的行为

* **生产判据命中 → 不再允许派生**（`src/kernel/security_config.py` 的 `get_credential_keys()` 直接抛错）。
  生产必须显式配置与 `JWT_SECRET` 无关的独立密钥：
  `configs/security.json` → `credential_keys = "<kid>:<base64-32B>"`；多个 kid 用逗号分隔组成密钥环
  （`<kid>:<base64-32B>,<kid2>:<base64-32B>`）。kid 会先 `strip`，要求非空且仅含
  `[A-Za-z0-9_.-]`；密钥必须是合法 base64 且解码为 32 字节。配置顺序决定签发 kid：生产判据下跳过
  `dev` / `derived` / `derived-*` / `hkdf2-*` 家族后取第一个可用项。
  应急开关（仅迁移窗口）：
  * `GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY=1`：只放行「由 `JWT_SECRET` 派生」；
  * `GRAPE_ALLOW_DEV_ENVELOPE=1`：只放行内置 `dev` 常量信封，不放行派生。
  两个开关互不串扰；且都不是「允许生产长期用派生密钥」的许可，只用于迁移窗口。
* **密钥材料必须独立**（运行时与 011 共用 `credential_key_material_error_for(kid,key)`）：对环内
  **独立签发 kid** 的 32 字节密钥与以下材料做常量时间比较，命中即拒绝签发/迁移：
  * env `JWT_SECRET`：原文 32 字节、base64 解码 32 字节、`sha256`、`HKDF(JWT_SECRET,
    credential_kdf_salt)`；
  * `security.json` `jwt.secret_keys` 各 secret：原文 32 字节、base64 解码 32 字节、`sha256`、`HKDF`；
  * **内置 dev 公钥常量 `b"0"*32`**（公开可知，换 kid 名也不得作为独立密钥）。
  把派生结果或任一 JWT 密钥原文换个 kid 名写进 `credential_keys` 不算密钥分离；历史 `dev` / 派生
  条目只用于读旧信封、不参与签发，不在此检查范围。**运行时不依赖 mgmt 启动门禁**：worker/runtime 等
  未经启动门禁的进程也会在签发时拒绝复用材料/dev 公钥（`KeyringConfigError`），读侧仍保留该 kid 以解
  历史信封。
* **非法 kid/条目整环拒绝签发**：`credential_keys` 中任一空 kid、含空白/非法字符（仅允许字母/数字/_ . -）、
  缺 `kid:`、坏 base64、解码非 32 字节 → 生产启动门禁报错；运行时签发整环拒绝（`KeyringConfigError`，
  开发/生产同口径）；读侧/audit 保留有效项以解历史信封。日志只记录序号/kid/原因，**不回显密钥材料**。
* 派生路径（仅非生产）改 **HKDF-SHA256**（extract + expand，带盐与 info 域分隔），
  kid 从历史的 `derived` / `derived-<8hex>` 改为 `hkdf2-<8hex>`，与 JWT 签名用途在密码学上分开。
  安装级盐可用 `configs/security.json` 的 `credential_kdf_salt` 覆盖（盐不是秘密，也不是环境变量）。
* 历史 kid 的读兼容只读，读到时打一条 WARNING；但 **`dev` 与派生家族的回退规则不同**：
  * `derived` / `derived-<8hex>` / `hkdf2-<8hex>`：环里没有该 kid 时，默认按 env `JWT_SECRET` 自动回落
    派生（只读 env，不读 `security.json` 的 `jwt.secret_keys`，见 §3.7）；
  * `dev`：**不会自动回落**（`derived_credential_key_for_kid` 不处理 `dev`）。要解 `dev` 信封，必须在环里
    保留 `dev` 条目，或先跑 011 把它重封走；环里没有 `dev` 时按未知 kid 处理。
  * 上述环外派生回落可用 **`GRAPE_FORBID_DERIVED_CREDENTIAL_READ`** 显式关闭（默认关；见 §2.1）。
* 存量由迁移脚本 011 重封到独立密钥；**只有**同时满足「MANIFEST 复核 0 残留」「未登记表列扫描通过
  （0 命中，或命中已排查/登记并显式接受）」「apply 期间停写/多轮收敛确认无并发新增」时，才能认定存量
  （含 JSON 列里内嵌的信封）与 `JWT_SECRET` 无推导关系；详见 §3 与 §3.3（`--accept-unlisted` /
  `--no-scan-unlisted` / `--accept-undecodable` 都**不能**作为“完全脱钩”的证明）。
* 盐（`credential_kdf_salt`）只影响派生路径，且**写出第一个 `hkdf2-` 信封后不可再改**——
  改盐 = 旧信封 kid 对不上 = 解不开（见 §3.6）。

### 2.1 派生只读开关：`GRAPE_FORBID_DERIVED_CREDENTIAL_READ`（默认关）

* 真值口径：`1` / `true` / `yes` / `on`（忽略大小写与空白）开启；其它值/未设置=关闭。**env 变更需重启**
  进程才生效（环境变量按进程读取；运行中改本进程环境不算部署变更）；回滚 = 取消该 env 并重启。
* 关闭（默认）：保持迁移/回滚窗口兼容——环里没有的历史 `derived` / `derived-<8hex>` / `hkdf2-<8hex>`
  仍按 env `JWT_SECRET` 派生回落读取（只读 WARNING 提醒仍在派生上）；`dev` 仍不自动回落。
* 开启：**密钥环未命中时不再按 `JWT_SECRET` 派生回落**，返回 `None` → `decrypt()` 抛 `UnknownKeyError`
  （调用方按凭据不可用/未知 key 处理，任务 env 可能按空/失败处理）并打一条一次性 WARNING（不含密钥
  材料）。`dev` 环外同样按未知 kid 处理。
* **环内命中优先于一切开关**：`credential_keys` 中显式配置的 kid（包括显式写进环里的 `derived` /
  `derived-<8hex>` / `hkdf2-<8hex>` / `dev` 条目）仍按环内密钥解；该开关只关闭“环外派生回落”。
* 与 `GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY` / `GRAPE_ALLOW_DEV_ENVELOPE` 相互独立：后者控制生产判据下
  允许签发/放行的家族，本开关控制读路径的环外派生回落；不要用本开关替代 011 迁移。
* **风险**：011 未清零（或未登记表列仍有历史派生信封、或新写入仍产生派生信封）时开启，会直接导致
  这些凭据解不开（`UnknownKeyError` / 凭据缺失）；`dev` 信封环外无论开关与否都需环内保留 `dev` 条目或
  先经 011 重封。开启前必须先完成 §3.3 的迁移与覆盖自证。
* 推荐推进顺序：**发布代码（开关关，保持默认）→ 011 dry-run/apply 清零（含未登记扫描通过）→ 逐台
  canary 开 `GRAPE_FORBID_DERIVED_CREDENTIAL_READ` 并重启 → 观察/验收 → 全量**；全量后旧 `JWT_SECRET`
  仍要保留到 011 残留/回滚窗口结束，再按 §3.7/§3.3 轮换。
* 回滚：取消该 env 并重启即恢复派生回落；若已有数据只依赖环内独立密钥，回滚不影响已重封数据。

## 3. 存量迁移（脚本）

`scripts/migrations/011_rewrap_derived_credential_envelopes.py`

部署侧要配的项与上线顺序见 `SETUP.HUMAN.zh.md`「生产与安全配置」：管理端密钥首选
`configs/security.json` 的 `admin_jwt.secret_keys` + `kid_current`（env `ADMIN_JWT_SECRET` 为**可选**兼容
回退：首次上线直接用池时可省略；仅已上过 env-only 中间版本或需兼容旧无 kid token 时使用）；LLM broker
票据密钥首选 `llm_broker.secret_keys` + `kid_current`（env `GRAPE_LLM_TOKEN_SECRET` 为**可选**兼容回退：
首次上线或直接用池时可省略，或把旧 env secret 作为旧 kid 纳入池）；凭据密钥为 `credential_keys` /
`credential_kdf_salt`。`jwt` / `admin_jwt` / `llm_broker` 三域的池可由内置 `key_rotation` 策略自动轮换
（默认关闭；需 config 池 + 显式 `mode`；多实例/多主用 `shared` 且所有签发/验签方共享同一份
`security.json`；见 `docs/security/key-rotation.md`）；**`credential_keys` 不纳入自动轮换**。

* 默认 dry-run，`--apply` 才写库；写前把将要改写的旧/新值整批备份到
  `grape_t_rewrap_011_bak_<UTC>_<pid>`（UUID 主键 `bak_id`、有序非唯一列 `row_seq`/表名/列名/主键值 `row_pk`/旧值/新值/备份时间）；
* `--rollback <BACKUP_TABLE>`：按备份表反向恢复；有 `row_pk` 时走 `WHERE pk=? AND BINARY col=新值`
  主键定位，旧版备份表无 `row_pk` 时回退 `WHERE BINARY col=新值`；只恢复 MANIFEST/JSON_MANIFEST
  覆盖的表列，按 `--batch-size` 批量提交；扫描阶段按 `_SCAN_FETCH_BATCH_SIZE`（默认 1000 行）分批 `fetchmany`，与 `--batch-size` 职责分离；
* 只处理 kid 白名单：`derived` / `derived-<8hex>` / `hkdf2-<8hex>` / `dev`；
* 支持两种容器：裸信封 `<kid>:<nonce>:<ct>` 与任务信封 `enc:v1:<kid>:<nonce>:<ct>`；
* 另外处理 JSON 内嵌形态（如 `oauth_states.data_json` 的 `{"oauth_access_token_enc": "<信封>"}`），
  按 JSON 解析后逐字符串叶子重封；dry-run 的「命中/可重封/解不开」单位是**信封**，
  一行 JSON 可能贡献多个。`oauth_states` 行有 10 分钟 TTL + 懒删除，残留会自然消退，
  但 dry-run 必须把它列出来——否则「迁移后无推导关系」是过度承诺；
* 覆盖范围以脚本内的 `MANIFEST` / `JSON_MANIFEST` 为准：只列由 `credential_crypto` 落库的信封列；
  `kernel.crypto` 加密的列与存量明文行不在本脚本范围。
* **未登记表列扫描（默认开启，覆盖自证）**：`MANIFEST`/`JSON_MANIFEST` 是手工白名单，新增凭据表/列若
  漏登记会被当普通列跳过。脚本在 dry-run/apply 之前默认扫描**当前库**所有基表的文本/JSON 列（含清单表
  里未列出的列）：
  * 粗筛 `derived:` / `derived-` / `hkdf2-` / `dev:` 形态（含 `enc:v1:` 包装与 JSON 字符串叶子），再按
    信封形态精判；命中数按信封计；逐列只输出 `table.column=count`，**不打印值**；
  * 排除备份表 `grape_t_rewrap_011_bak_*`（以及历史/演练遗留前缀 `grape_rewrap_011_bak_*`）、SQLite `sqlite_*` 内部表与迁移台账 `grape_t_schema_migrations`；
    不扫视图与非文本列；JSON 只认字符串叶子；kid 只认脚本 `_is_legacy_kid` 覆盖的家族；
  * 命中且未显式接受 → 报告 `table.column=count` 并**退出 2**，不进入 MANIFEST 迁移；
    `--accept-unlisted` 表示知悉未登记命中仍继续（结果只能称「MANIFEST 范围干净」，**不能**称完全脱钩）；
    `--no-scan-unlisted` 跳过扫描（结果不再证明覆盖完整）；扫描失败（SQL/权限/元数据异常）同样退出 2，
    不会误报「干净」；
  * 扫描成本为全库文本/JSON 列 LIKE + 精判，随未登记文本列与数据量增长；大库请在维护窗口执行，
    并把已知凭据列登记进 `MANIFEST`（登记列不再进入未登记扫描）；
  * 三库拓扑下脚本只扫描**当前连接的域库**：需按 mgmt/runtime/insight 各库分别执行（各自扫描/迁移），
    结论也按库分别成立；新增 kid、容器格式或承载方式时，必须同时更新清单与扫描模式，否则扫描也会漏。
* **并发写入与维护窗口**：`--apply` 对单列主键表按 `WHERE pk=<row_pk> AND col=<旧密文>` 更新
  （主键索引定位，避免大表逐条全表扫描；同时保留旧值并发保护；无单列主键才回退 `WHERE col=<旧密文>`），
  计划之后并发写入的新信封、
  或计划与 UPDATE 之间被改写的旧值都会漏改；apply 后的复核只覆盖清单内列，发现可迁移残留会以 **exit 1**
  提示，需重跑直至复核与 dry-run 都干净；未登记列在扫描之后新增的写入也不会被本次 apply 覆盖。
  **apply 期间必须停写**（至少停掉会落凭据信封的进程，如 mgmt/runtime/event 及写任务快照的 worker）；
  无法停写时按「apply → 复核 → 再 dry-run」多轮收敛，不能以单次 dry-run 0 命中作为脱钩证明。
* **目标签发 kid 必须真正独立**：脚本复用 `credential_key_material_error_for` 校验目标密钥材料——
  kid 须先 strip 且符合 `[A-Za-z0-9_.-]+`；属 `dev`/`derived`/`derived-*`/`hkdf2-*` 家族、等于内置
  dev 公钥 `b"0"*32`、或复用 env `JWT_SECRET`/`jwt.secret_keys` 的原文/base64/sha256/HKDF 材料 →
  **拒绝执行（exit 2）**；只有校验通过后才打印 `目标签发 kid=...（独立密钥）`（不再先打印成功标记再失败）；
* MySQL 下按当前库 `DATABASE()` 自动识别拓扑：当前库含清单裸表（按域单库，生产三库）时，
  脚本内部把 `GRAPE_SCHEMA_MODE` 置为 `0`，`qualify_sql` 直通、SQL 里的表名保持裸名——
  **不需要**运维手工设置 `GRAPE_SCHEMA_MODE=0`；清单表只落在 `grape_mgmt`/`grape_runtime`/
  `grape_insight` schema 时拒绝执行（exit 2，提示改连各域库或改用对应 schema 迁移方案）；
  当前库与这些 schema 都没有清单表时同样报错 exit 2（避免连错库后误报「无需变更」）。SQLite 路径
  不探测，保持既有行为；
* 表/列确实不存在时自动跳过（三库拓扑共用一份清单）；MySQL 元数据查询异常、连接未选库、拓扑
  不匹配等 DB 异常会直接失败（非零退出），不会被当成「表不存在」静默跳过；SQLite 的 `PRAGMA`
  对缺表返回空集，按「不存在」处理；
* 依赖预检：`cryptography` 缺失时在扫描前直接失败（exit 2），不会把每个信封都误记成「解不开」；
* 幂等：干净迁移后再 dry-run 应为 0 命中、0 可重封，且未登记扫描 0 命中（或命中已登记/排查并接受）；
* 解不开的行（换过 `JWT_SECRET`、且无旧密钥副本）保持原样，**必须让账号重配凭据**（见 §3.4）；
  不能为了让脚本继续而伪造成功；
* **「干净/与 `JWT_SECRET` 脱钩」的结论边界**：仅当 MANIFEST 复核 0 残留、apply 后 dry-run 干净、
  未登记扫描通过（0 命中；有命中则已补齐登记/清理，或显式 `--accept-unlisted` 且如实限定为
  「MANIFEST 范围」），并且 apply 期间停写/多轮收敛排除了并发新增，才可认定存量与 `JWT_SECRET` 无推导
  关系。仅 `--accept-unlisted`、`--no-scan-unlisted` 或 `--accept-undecodable` 的 exit 0 都**不**构成该
  结论。

**退出码与「自检通过」口径**：

| 情形 | 退出码 | 行为/文案 |
|---|---|---|
| dry-run 完成（未登记扫描通过或已显式接受；无论是否发现不可解信封） | 0 | 打印「命中 / 可重封 / 解不开 / 重封失败」与未登记扫描统计，不改数据；不可解明细在 stderr |
| 未登记表列命中疑似信封且未加 `--accept-unlisted` | 2 | 打印未登记扫描统计与 `table.column=count` 清单（**不打印值**）；不进入 MANIFEST 迁移、不写库 |
| 未登记表列扫描失败（SQL/权限/元数据异常） | 2 | 报「无法证明覆盖完整」；不会误报「干净」；可排查后重跑或显式 `--no-scan-unlisted` |
| 参数冲突、依赖预检失败、当前签发 kid 不可用或属派生/dev 家族、**目标 kid 材料不独立（复用 JWT 材料/等于 dev 公钥）/kid 非法**、重封失败且无可迁移项 | 2 | 直接失败，不写库；材料校验通过前不打印「目标签发 kid=…（独立密钥）」 |
| DB 连接/元数据异常：连接失败、拓扑探测 DB 异常、`--plan` 查询异常、备份/`--apply`/复核查询异常 | 2 | 明确报 DB 错误并退出 2；备份/改写阶段异常提示「部分数据可能已提交，请停写复核后重跑」；不再把 DB 异常误报为 0 命中/干净 |
| MySQL 拓扑不匹配：清单表只在 `grape_*` schema，或当前库没有任何清单裸表 | 2 | 不执行数据扫描；stderr 打印「数据库拓扑检查失败」及可操作提示（改连各域库/改用 schema 迁移方案/确认连对库） |
| `--apply` 后仍有可迁移残留（并发写入） | 1 | 提示重跑脚本；复核发现残留即 exit 1，需重跑直至复核与 dry-run 都干净 |
| `--apply` 后仅剩不可解残留（无可迁移项或无 ready） | 3 | 打印「无需迁移/已迁移…」并给出残留不可解 N 个（需重配凭据），**不打印**「自检通过」 |
| `--apply` 后 MANIFEST 0 残留、未登记扫描通过、无已接受的未登记命中 | 0 | 打印「自检通过：无未迁移的派生/dev 信封」 |
| `--apply` 后 MANIFEST 0 残留，但 `--accept-unlisted` 已接受未登记命中 | 0 | 打印「自检通过（MANIFEST 范围）…」并明确未登记表列仍有 N 处（已接受）；**不代表完全脱钩** |
| 上述仅剩不可解残留 + `--accept-undecodable` | 0 | 打印「已确认接受残留不可解信封」；只表示运维接受残留，**不表示迁移完成** |
| **跳过未登记扫描（`--no-scan-unlisted`）**：MANIFEST 干净/迁移完成 | 0 | 不再打印「自检通过」；明确「未登记表列扫描已跳过（--no-scan-unlisted），覆盖未证明——不能据此认定与 JWT_SECRET 完全脱钩」。apply 仍可 exit 0，但结论只限 MANIFEST；若有可迁移残留仍 exit 1、仅不可解残留 exit 3（或 `--accept-undecodable` 0） |

口径：**MANIFEST 复核到 0 残留 + 未登记扫描通过（0 命中，或命中已登记/解释并如实限定范围）**才算
覆盖自证通过。有不可解残留时输出残留数量并返回非零（3）；dry-run 只报数、不改变数据，也不对残留作
「通过」结论；`--accept-*` 的 exit 0 只表示运维显式接受对应残留/未登记命中。

### 3.1 开发环境演练

开发环境已做过 dry-run / `--apply` 演练。上线前仍建议先在开发环境按生产同款步骤演练：一个域一个库时，
按域的 `DEVOPS_DB_*` 分别连 mgmt/runtime/insight 域库各跑一次；单库拓扑只跑一次。先 dry-run 对账，
再 `--apply`，最后复核到 0 残留。演练的命中/重封/解不开数量、账号归属与处置记录保存在内部运维记录中，
不写进本文档。

```bash
set -a && . <deploy-env> && set +a

# 按域连接（示例：mgmt 域库；库名/账号/主机均为占位符；runtime/insight 换连接参数各跑一次）
DEVOPS_DB_BACKEND=mysql DEVOPS_DB_HOST=<db-host> DEVOPS_DB_PORT=3306 \
DEVOPS_DB_NAME=<mgmt-db> DEVOPS_DB_USER=<db-user> DEVOPS_DB_PASSWORD=<db-password> \
  <repo>/.venv/bin/python3 \
  scripts/migrations/011_rewrap_derived_credential_envelopes.py            # 先 dry-run，再 --apply
```

MySQL 下脚本按当前库自动识别拓扑：库内有清单裸表就内部固定 `GRAPE_SCHEMA_MODE=0`，**不需要**手工设置
`GRAPE_SCHEMA_MODE=0`。若表只在 `grape_*` schema，或当前库没有清单表，脚本以 exit 2 结束并提示，
按提示改连域库或改用对应 schema 迁移方案；不要用 `GRAPE_SCHEMA_MODE=0` 绕过该报错——该开关只决定
脚本改不改写表名，不会把 schema 里的表搬到当前库。

### 3.1.1 演练环境要求（先测试环境，禁止直接在生产试跑）

**必须在测试/预发环境完成演练，再动生产；但"测试环境"要满足 MySQL 真实性要求，不能只用 SQLite 单测代替。**

分层演练口径：

1. **本地/CI（SQLite）**：只验证脚本逻辑、参数、幂等、退出码和单元测试；不能作为生产 MySQL 上线依据。
2. **测试环境（MySQL，必须）**：使用与现网同大版本 MySQL、同 schema 模式（`grape_*` schema 或清单裸表）、
   同 utf8mb4/collation、含 JSON 内嵌信封与 BINARY/字符集敏感列的代表性数据；完整跑一遍
   `--preflight` → `--import-db --dry-run` → 隔离库 `--import-db` → 011 `dry-run` → `--apply` → 再 `dry-run`；
   同时验证错误 KEK/损坏密文 fail-closed、重复导入幂等、`--force` 拒绝覆盖、DB leader lock/两阶段轮换
   （文件模式再验证 leader 争用）。测试库不要复用生产账号，演练输出不得包含 secret。
3. **预发/准生产（强烈建议）**：把生产库的备份恢复到隔离实例，用同一批脚本、`--batch-size`、账号权限与
   连接方式演练 011 全流程，核对命中/重封/不可解数量、备份表行数、重跑幂等、抽样回滚匹配、耗时与磁盘
   占用；记录结果作为上线 go/no-go 证据。若数据敏感，可脱敏但需保留表结构、列类型、索引和信封分布特征。
4. **生产切换**：只在测试/预发演练通过后执行；先停写（或等价隔离写入）、做可回滚快照/备份；再按
   `dry-run` → `--apply` → 复核 `dry-run` 0 残留的停写窗口顺序执行；确认无需回滚后再手工清理
   `grape_t_rewrap_011_bak_<UTC>_<pid>`。**禁止在现网直接试跑 `--apply`、`--force` 或反复覆盖 `security_keyring`。**

演练最少覆盖清单：

- 011 的 MySQL 方言路径：备份表 DDL（含 `row_pk`）、JSON 内嵌信封列、主键定位 apply/rollback 与
  旧备份表 BINARY 值匹配回退、分批提交、重跑幂等；
- DB 真源：`grape_t_security_keyring` 加密导入/回读、upsert、错误 KEK/密文损坏、无缓存/有缓存回退、轮换只写 DB；
- 性能与容量：`--batch-size` 分批耗时、备份表占用、长事务/锁等待、DB 轮询开销（默认 1s，可调
  `GRAPE_SECURITY_DB_RELOAD_SECONDS`，但不要大于 `key_rotation.propagation_seconds`）；
- 运维口径：日志/CLI 输出无 secret；回滚步骤、备份表保留与清理权限、各节点 KEK 一致性。

**已知边界（上线前确认）**：DB 行存在但解密失败/KEK 不一致且进程无 DB 缓存时，当前兼容路径可能保留并回退旧
`security.json`（有缓存则保留上次成功 DB 配置并告警）；DB 中空值行当前按无行处理，可能静默回退文件。上线前
必须确认所有节点 KEK 一致；若采用更严格口径，应先在预发验证"DB 行损坏/为空即告警或 fail-closed"的升级行为。

### 3.1.2 011 性能与回滚设计（实测/优化记录）

**优化前问题（隔离库实测，非生产）**：runtime 隔离库 39,799 条 `agent_tasks`（103 张表，掺 3000 条
派生信封，含 `derived` / `derived-<hash8>` / `enc:v1:` 三种）：

| 演练 | 优化前结果 |
|---|---|
| 全库 dry-run | 143s（主要成本：未登记文本/JSON 列扫描） |
| `--apply --batch-size 500` | 641s（6 批，3000/3000 重封；备份表 3000 行/约 1.5MB；退出码 0） |
| 复核 dry-run | 145s，命中 0；3000 条抽样 k1 解密回原明文；100 条 k1 对照行未改动 |
| 根因 | `_update_ready_rows` 逐条 `UPDATE ... WHERE BINARY col=旧密文`；`agent_tasks.env_extra` 无索引，每条 UPDATE 全表扫描（40k 行下约 0.21s/条）；`--batch-size` 只减少提交次数，不减少单条扫描成本 |

mgmt 隔离库（500 行 JSON 内嵌）：apply 9s，备份表回滚 0.32s，退出码 3 为原有 7 条不可解残留；
insight 隔离库（1000 行）：dry-run 14s、apply 19s（5 批），备份表回滚 4.34s，回滚后 dry-run 恢复
1000 条可重封。上述结果证明功能路径、幂等与抽样正确性，但优化前 runtime apply 性能不满足生产窗口。

**优化设计（已落地）**：

1. **按单列主键定位更新**：apply 扫描一次取 `(pk, 旧密文)` 映射；对单列主键表（如 `agent_tasks.id`）
   更新 SQL 改为 `UPDATE ... SET col=? WHERE pk=? AND BINARY col=旧密文`（MySQL）/ `WHERE pk=? AND
   col=旧密文`（SQLite），走主键索引；旧值条件保留并发写保护（计划后被改写则不覆盖）。无单列主键/
   复合主键表回退原按值匹配逻辑，保持兼容与幂等。
2. **备份表记录主键**：备份表新增 `row_pk` 列，按行记录原主键；同一旧密文重复出现在多行时逐主键
   更新并逐行备份，不丢行。
3. **自动回滚命令**：`--rollback <BACKUP_TABLE>` 优先 `WHERE pk=row_pk AND BINARY col=新值` 主键定位；
   旧版无 `row_pk` 的备份表回退 `WHERE BINARY col=新值`；严格校验备份表名前缀与受管表列。新备份表
   UUID 主键 `bak_id` + 有序非唯一列 `row_seq`，按 `--batch-size` 使用
   `(row_seq, bak_id)` 键集分页（每批独立读游标取完即关闭再写），避免 `LIMIT/OFFSET` 深分页
   累积扫描与并列排序键翻页不稳，也满足 A12 不自增主键规范；仅旧版无 `row_seq/bak_id`
   备份表兼容回退排序 `LIMIT/OFFSET`。内存上界 O(batch_size)，避免回滚
   再次逐条全表扫描或因全量取回备份行占用内存。
4. **`--batch-size` 语义**：仍只控制每批备份+更新/回滚+提交，不改变单条定位方式；主键定位后单条
   成本从全表扫描降为索引查找。

**验证与待办**：自动化新增覆盖主键定位 SQL、重复旧密文按多主键更新/备份、无主键回退、`--rollback`
主键恢复、旧备份表回退与非法表名拒绝（`tests/kernel/test_migration_011_unlisted_scan.py`）。
SQLite `EXPLAIN QUERY PLAN` 实测旧 SQL 为 `SCAN agent_tasks`，新 SQL 为
`SEARCH agent_tasks USING INTEGER PRIMARY KEY (rowid=?)`。优化后的 MySQL 40k 行等规模 apply/rollback
耗时与锁等待仍需重跑并留档（B-01 未关闭前不得视为生产性能验收完成）。

### 3.2 单机 SQLite 部署（容器内 `data/sessions.db`）

同一脚本也支持 SQLite（按 `DEVOPS_DB_BACKEND` 选择方言，占位符自适应）：

```bash
DEVOPS_DB_BACKEND=sqlite DEVOPS_DB_PATH=/app/data/sessions.db \
  python3 scripts/migrations/011_rewrap_derived_credential_envelopes.py          # dry-run 后 --apply
```

对正式库执行前，先用库副本演练一遍（dry-run → `--apply` → 再 dry-run 复核）。

### 3.3 生产步骤（顺序不能反）

1. **先配独立密钥**（不能与 `JWT_SECRET` 有任何关系）：
   ```bash
   openssl rand -base64 32        # 生成 32 字节随机密钥
   # configs/security.json
   # { "env": "production",
   #   "credential_keys": "ck1:<上一步的 base64>" }
   ```
   * 环内顺序决定签发 kid；回滚窗口内把旧 kid 也留在同一个环里（如 `ck1:...,derived-<hash8>:...`）。
   * kid 会先 `strip`，须非空且仅含 `[A-Za-z0-9_.-]`；密钥必须合法 base64 且解码 32 字节。**空/非法
     kid、坏 base64、长度不对都是非法项**：生产启动门禁报错、运行时签发整环拒绝（`KeyringConfigError`），
     读侧/audit 仍保留有效项；不要用 `dev :<公钥>` 之类伪装 kid。独立 kid 的材料不得复用 `JWT_SECRET`/
     `jwt.secret_keys` 原文/base64/sha256/HKDF，也不得等于内置 dev 公钥 `b"0"*32`（运行时与 011 同样
     拒绝；详见 §2）。
   * 同一窗口还要配管理端 token 独立签名密钥：首选 `admin_jwt.secret_keys` + `admin_jwt.kid_current`
     （轮换池，每个 secret ≥32 字符且不得等于 `JWT_SECRET` / `jwt.secret_keys`）；首次上线直接用池即可，
     env `ADMIN_JWT_SECRET` 可省略（仅已部署过 env-only 中间版本、需验无 kid 旧 token 时短暂保留，见 §3.5 与
     `docs/security/admin-auth-and-xff-hardening.md`）。启用 LLM broker 时还要配票据密钥：首选
     `llm_broker.secret_keys` + `llm_broker.kid_current`；若分支前已在用 env `GRAPE_LLM_TOKEN_SECRET`，
     建议把旧 secret 作为旧 kid 纳入池（无需 env，一个票 TTL 后移除），或短暂保留 env 至旧票过期（见 §6.4）。
   * **用户 JWT 池（`jwt.secret_keys` + `jwt.kid_current`）也要配好**：生产判据下启动门禁要求显式配置
     该池；每个 secret ≥32 字符、`kid_current` 必须在池内，且不能只写 `kid_current` 无池。池配置非法时
     mgmt 在**任何环境**启动失败、用户 token 签发 fail-closed（不回退 `JWT_SECRET`/随机），详见
     `docs/security/admin-auth-and-xff-hardening.md` §1.4。`JWT_SECRET` 仍要保留用于历史无 `kid` token
     兼容、011 解历史信封与回滚窗口（见 §3.7）。
   * 历史信封的 kid 是 `derived-<hash8>`，不是 `derived`——环里写 `derived:<旧密钥>` 只覆盖更早的
     无版本信封，解不了版本化后的存量。两种办法任选其一（推荐第一种）：
     1. 迁移窗口内把旧 `JWT_SECRET` 放进进程环境，运行时与脚本按 env 回落还原 `derived-<8hex>`；
     2. 在环里按**真实 kid 名**加一条：`derived-<hash8>:<base64(sha256(JWT_SECRET))>`，
        `hash8` 用下面命令算：

        ```bash
        python3 -c "import hashlib,base64; k=hashlib.sha256(b'<旧JWT_SECRET>').digest(); \
        print('derived-'+k.hex()[:8]+':'+base64.b64encode(k).decode())"
        ```
   * `dev` 信封不会被自动回落：环里保留 `dev`，或先跑 011 重封。
   * **所有会写/解信封的进程与每一台仍走本地解密的 worker 机型都要读到同一份**（见 §3.5）。
2. **再升级代码**（`src/kernel/security_config.py` / `src/domains/mgmt/auth/credential_crypto.py` 及
   相关进程），重启所有进程。此后生产不再派生，写出的信封 kid 一定是环里的独立 kid。
   **此时不要开启 `GRAPE_FORBID_DERIVED_CREDENTIAL_READ`**（保持默认关，保留迁移/回滚兼容）。
   启动门禁只在 mgmt（`main.py`/`grape_server.py`）；上线前按 §3.5 清单逐进程核对配置一致。
3. **停写并跑迁移**（mgmt/runtime/insight 三个域库各自连接执行）：**apply 期间必须停写**（至少停掉会落
   凭据信封的进程；无法停写则按「apply → 复核 → 再 dry-run」多轮收敛）；每库先 dry-run 对账（默认会跑
   未登记表列扫描），再 `--apply`；按退出码与残留清单处置。MySQL 下脚本按当前库自动切裸表模式，无需
   手工设 `GRAPE_SCHEMA_MODE=0`，表只在 `grape_*` schema 或当前库无清单表时会 exit 2 并提示：
   ```bash
   set -a && . <deploy-env> && set +a      # 需要 JWT_SECRET 解历史信封
   DEVOPS_DB_...=... <repo>/.venv/bin/python3 scripts/migrations/011_rewrap_derived_credential_envelopes.py
   # 未登记扫描命中（exit 2）时：先补 MANIFEST/排查清理；确认接受才加 --accept-unlisted（仅 MANIFEST 范围）
   # 只有明确接受“覆盖不完整”时才用 --no-scan-unlisted 跳过扫描
   ```
   输出里 `解不开 N` 是损伤面：可能是历史上换过 `JWT_SECRET`，也可能是运行环境没拿到当时那份
   `JWT_SECRET`（见 §3.7）。`--apply` 后返回 3 表示仍有不可解残留，不是「迁移完成」；返回 1 表示仍有
   可迁移残留（并发写入？），需重跑；DB 连接/拓扑/计划/备份/改写/复核异常统一 exit 2（备份/改写阶段
   异常提示部分数据可能已提交，请停写复核后重跑）；逐项按 §3.4 处置，或确认接受后加
   `--accept-undecodable`（此时退出码 0 仅表示接受残留）。未登记表列命中的 `table.column=count` 清单
   要逐项核对，补齐 MANIFEST 或清理后重跑；`--accept-unlisted` 的 0 只能称「MANIFEST 范围干净」。
   `--no-scan-unlisted` 会明确「未登记扫描已跳过，覆盖未证明」，**不再打印**「自检通过」（apply 仍可
   exit 0，但结论不得超出 MANIFEST）；有可迁移残留仍 exit 1、仅不可解残留 exit 3（或接受后 0）。
4. **收尾与覆盖自证**：`/api/admin/bot-token-health` 与仓库列表抽查（凭据能解、能拉仓）；再跑一次
   011 dry-run，确认 MANIFEST 命中 0 **且未登记扫描 0 命中**（或命中已登记/解释并如实记录范围）；
   确认无并发新增后，才可认定存量与 `JWT_SECRET` 脱钩。使用 `--no-scan-unlisted` 或
   `--accept-unlisted` 时只能按相应边界记录，不能声称完全脱钩。之后再把历史 kid 从 `credential_keys`
   环里摘掉；备份表 `grape_t_rewrap_011_bak_<UTC>_<pid>` 确认无需回滚后再删。
5. **逐台 canary 开启派生只读开关**（`GRAPE_FORBID_DERIVED_CREDENTIAL_READ=1`，见 §2.1）：011 清零与
   未登记扫描通过后，先选一台/一个实例设置该 env 并重启（env 变更需重启），验证凭据解密、任务 `/env`、
   claim、OAuth 回跳等关键路径；观察无 `UnknownKeyError`/凭据缺失后，再逐台全量开启。任何失败：取消该
   env 并重启即可回滚（恢复派生回落）；确认无残留后再进入下一步。
6. **同时轮换 JWT_SECRET**：换掉会让所有登录 token 失效，需在低峰期做。**必须在迁移复核到 0 残留、
   未登记扫描通过且派生只读开关已完成 canary/全量验证（第 3–5 步）之后**：可迁移残留（退出码 1）绝不能
   在轮换前留下，否则这些行在轮换后永久不可解；不可解残留须已确认处置并登记；未登记命中未清零前也
   不要轮换。轮换后旧 `derived` 信封将彻底不可解。

### 3.4 迁移后仍解不开的行

白名单家族里仍解不开的行，通常是历史上用过另一份 `JWT_SECRET` 写入（当前密钥无法还原），且没有旧
密钥副本；也可能是跑脚本的环境没拿到当时那份 `JWT_SECRET`（见 §3.7）。前者**明文不可恢复**；后者补上
`JWT_SECRET` 重跑即可。脚本 dry-run 会把它们按 `表.列(kid)` 列在 stderr，`--apply` 保持原样并计入
`undecodable`。开发环境演练中遇到过的行数、账号归属与重配记录保存在内部运维记录中。

处置（任选其一）：

* 让对应账号在「账号 → 凭据」页重存一次 PAT，或重新做一次 OAuth 授权（等价重封，用当前独立密钥）；
* 若能找到历史 `JWT_SECRET` 副本，把它补进运行环境后重跑 011。

这不是修代码能解决的。生产同理：脚本 dry-run 输出的 `解不开 N` 与 `表.列(kid)` 清单就是待办；
确认接受前不要轮换 `JWT_SECRET`，也不要把 `--accept-undecodable` 的 0 当成「无残留」。

### 3.5 部署前置条件：密钥要下发到每一个会写/解信封的进程

先区分两类容易混淆的进程名：

* **四进程里的 worker（`grape-worker-server`，runtime API）**：提供 `/env`、claim 等 runtime API，
  会写任务快照 `agent_tasks.env_extra`，也要在 `/env` / claim 出口解快照——**需要凭据密钥**；
* **执行任务的 worker（执行端，含远程 worker 机型）**：领取任务后跑 agent，新架构下从 `/env` 取明文
  快照——**不需要凭据密钥**（见 §6）。

| 进程 | 需要什么 | 缺了会怎样 |
|---|---|---|
| mgmt（单进程 `src/api/main.py` 或四进程 `src/api/grape_server.py`） | `configs/security.json` 的 `credential_keys`（环内至少一个独立 kid）+ 管理端签名密钥（`admin_jwt` 轮换池，或 env `ADMIN_JWT_SECRET` 兼容回退）+ 用户 `jwt` 池（生产判据必须显式配置；非法时任何环境拒绝启动） | 生产判据命中时**启动门禁失败**（`_startup_security_check` 把 `credential_keys`、管理端密钥与 `jwt` 池校验收进同一个 errors 聚合并 `SystemExit`，提示该配哪一项；管理端密钥弱/复用/池非法、`jwt` 池非法同样拒绝）；`startup_audit()` 另对密钥环与盐 pin 告警（不阻断） |
| runtime（`src/api/grape_worker_server.py`，:38082；承载 `/env`、claim、任务写入） | 同一份 `credential_keys`；解历史 `derived*` 信封还需 env `JWT_SECRET`（派生读开关关闭时）；用户 JWT 池/`JWT_SECRET`（验签） | **不跑启动门禁/`startup_audit`**；缺凭据密钥在首次读写时暴露（`/env`/claim 解快照、写任务 env）；`jwt` 池非法时首次签发/验签 fail-closed |
| event（`src/api/grape_event_server.py`，:38081；webhook / A2A 入队） | 同一份 `credential_keys`；用户 JWT 池/`JWT_SECRET`（验签） | **不跑启动门禁**；缺凭据密钥在首次加密任务 `env_extra` 时暴露；`jwt` 池非法时首次签发/验签 fail-closed |
| insight（`src/api/grape_insight_server.py`，:38083） | 不直接读写凭据信封（只导出 `env_extra` 相关指标）；用户 JWT 池/`JWT_SECRET`（验签） | 凭据不涉及；同样不跑启动门禁；`jwt` 池非法时首次签发/验签 fail-closed |
| 执行端 worker（新 worker + 新服务端） | **不需要** `credential_keys` | `/env` 返回 `env_extra_plain`，worker 不再本地解密；旧 worker 或需要本地解密密文快照的回退路径仍需同一份 `credential_keys` |
| 迁移脚本 011 | env `JWT_SECRET`（解历史信封）+ 当前签发密钥（重封目标，来自 `configs/security.json`） | 见 §3.7 |

**启动门禁只在 mgmt 进程运行**（`src/api/main.py` 与 `src/api/grape_server.py`）。四进程里的 worker
（runtime）、event、insight 不跑它：配置缺失不会在启动时拦下，而是在第一次读写凭据信封时失败
（runtime 的 `/env`/claim 与任务写入、event 入队加密；insight 不涉及）；用户 `jwt` 池非法在这些进程里
表现为首次签发/验签 fail-closed，也不会在启动时拦下。

**上线前逐进程核对清单（评审 #6）**：

1. 列出实际部署的全部进程/机型：mgmt（单进程或四进程 mgmt）、runtime、event、insight、external LLM
   broker 数据面、Rust 数据面、各执行端 worker 机型。
2. 逐进程确认 `configs/security.json` **同一内容**（或首次部署先执行
   `scripts/rotate_security_keys.py --import-db` 把配置加密写入 DB `grape_t_security_keyring`，之后
   全部节点读同一 DB 真源，无需本地文件）：`env`、`jwt` / `admin_jwt` / `llm_broker` 池与
   `kid_current`、`key_rotation`（`enabled` / `mode` / `propagation_seconds` / 域开关 / 宽限）、
   `credential_keys` / `credential_kdf_salt`、运行态 `last_rotated_at` / `retire_after` / pending
   （shared 多主须同一 realpath/挂载，见 `docs/security/key-rotation.md` §3.3/§9）。
3. 逐进程确认 env 一致：`JWT_SECRET`、`ADMIN_JWT_SECRET`、`GRAPE_LLM_TOKEN_SECRET`、
   `GRAPE_FORBID_DERIVED_CREDENTIAL_READ` 等；env 变更需重启，不能靠热加载。
4. 不能只依赖 mgmt 启动日志：mgmt 过了门禁不代表 runtime/event/insight 配置正确；上线前用健康检查或
   实际读写路径验证各进程（尤其凭据解密、`/env`、claim、任务入队加密）。
5. 迁移/回滚期间额外确认：011 停写完成、未登记扫描通过、派生读开关按 canary 顺序推进（§2.1/§3.3）。

配置生效与热加载：`jwt` / `admin_jwt` / `llm_broker` 池与 `key_rotation` 策略变更约 1s 内热加载（见
`docs/security/key-rotation.md` §6）。**last-known-good**：已成功加载过 `security.json` 后，读取/解析
失败、文件缺失、stat 失败、顶层非对象或已知字段类型错误时保留上次成功配置并告警，不清空、不降级生产
判据；`reload()`/`reload_if_changed()` 只有成功才替换；文件恢复后自动重读。**首次启动无 last-good** 时，
缺失→按空配置（development），坏 JSON→返回空且下次重试；因此生产判据不能只靠 `security.json` 的
`env=production`，须同时配置 `GRAPE_HOST_ENV=production` 和/或 prod DB/DSN 标记兜底（见下）。
**但本节的 `credential_keys` 受 `credential_crypto` latch 约束，首次配置/变更仍需重启相关进程**（且变更
密钥环属于存量重封场景）；`JWT_SECRET` / `ADMIN_JWT_SECRET` / `GRAPE_LLM_TOKEN_SECRET` /
`GRAPE_FORBID_DERIVED_CREDENTIAL_READ` 等 env 变更同样需重启。**启动门禁 / `startup_audit` 只在启动时
执行**：热改 `security.json`（如把 `env` 改为 `production`、调整 `credential_keys`/池）不会重新跑门禁；
坏 `jwt`/`admin_jwt` 池在运行路径仍会 fail-closed（见下），确认生产配置后应重启复验。

### 3.5.1 权威存储：DB 真源（mgmt 表 `grape_t_security_keyring`，加密落库）

**部署首次可把 `security.json` 导入 DB，之后以 DB 为唯一真源，运行时不再需要 `security.json` 文件。**

- 存储：mgmt 域自有表 `grape_t_security_keyring`（UUID 主键 + `key_name=security_keyring` 唯一键，迁移 `202612200001` 创建；mgmt 进程只读写本域表，不再读 runtime `meta`），值为 AES-256-GCM 密文；跨域读写统一经 `MgmtService` 契约（`src/domains/contracts/mgmt_service.py` 的 `get_security_keyring_raw` / `save_security_keyring_raw` / `ensure_security_keyring_table` / `verify_security_keyring_table`，mgmt 恒由 Local Provider 执行），kernel/其他域不再直连 mgmt DB；写/DDL 契约方法在 Local Provider 内按调用方域校验：仅允许 mgmt 域，或 `caller_domain() is None` 且本地运维能力上下文显式开启（能力实现统一在 `src/kernel/security_audit.py`：`local_admin_context()` 同时开启进程内能力标志并设置 `KEYRING_LOCAL_ADMIN_ENV`；`keyring_local_admin_enabled()` 要求进程内能力与 env 同时满足，**仅继承 env 的子进程不能授权**；`fork` 子进程由 `os.register_at_fork` 清空进程内能力，`exec` 子进程不继承进程内能力；轮换 CLI 仅写/DDL 动作进入上下文、status/preflight/dry-run 不提权，单进程 `main.py` lifespan/测试夹具显式开启；`spawn_detached`、`main.py` 模板同步、`plugin_runner._child_env` 与运行期 agent 探针/升级子进程继续经 `strip_keyring_local_admin_env()` 剥离该环境变量作为额外卫生措施）；runtime/insight/worker 或未配置域角色的进程调用抛 `PermissionError`（部署约束：四进程 systemd 服务必须分别设置 `GRAPE_PROCESS_ROLE=server/event/worker/insight`，`grape_server.py` 默认 mgmt）；旧 runtime `meta` 行不再由 mgmt 自动跨域读取：由运维在维护窗口执行 `scripts/migrate_legacy_security_keyring.py --apply` 一次性搬运到新表（默认 dry-run；旧行保留便于回滚；脚本自带仓库路径引导，可从仓库根直接执行）
  （前缀 `secenc1:`，加密密钥复用 `src.kernel.crypto` 的 `GRAPE_DB_ENCRYPTION_KEY`；生产应从
  环境/密钥管理注入，不能用密钥环自身或 `JWT_SECRET` 充当 KEK）。DB 中不含明文密钥/明文 JSON。
- 首次导入（部署步骤，显式执行；不会在读写热路径自动写 DB）：
  ```bash
  python3 scripts/rotate_security_keys.py --import-db --config configs/security.json --dry-run
  python3 scripts/rotate_security_keys.py --import-db --config configs/security.json
  ```
  命令读取 `security.json`，整份配置加密写入 mgmt 自有表 `grape_t_security_keyring`，并回读比对；输出只含键名/kid 等非敏感摘要。
  导入成功后所有进程（mgmt/runtime/event/insight 及需本地解密的 worker）从同一 DB 行读取，**可删除
  `security.json`**（建议保留离线备份到回滚窗口结束）。之后改配置仍走编辑后 `--import-db`（幂等覆盖）
  或由轮换写 DB；不要再靠本地文件热改。
  **防误覆盖**：DB 已有同内容行时幂等返回 `already_present=True` 不重写；DB 已有不同内容/无法解密时
  默认拒绝并提示，确认覆盖必须显式加 `--force`（避免拿旧文件把轮换后的新密钥回滚掉）。
- **部署前只读检查**：`python3 scripts/rotate_security_keys.py --preflight [--json] [--config PATH]`
  复用现有启动门禁/池校验/轮换状态，输出 `ok/checks/errors/warnings`（只报 secret 是否存在，不输出值）；
  有错误退出 1，适合迁移/上线前一键自查。
- **合理性**：DB 是全体进程天然共享的权威源，leader 锁也在 DB，一次解决多主分叉/shared 文件同步/
  本地备份旧 key 残留；密钥环存放在 mgmt 域自有表 `grape_t_security_keyring`（单行加密配置表），不新增服务/新协议。
  跨域调用采用契约模式：所有域（含 kernel 内的 `security_keyring_store`）只调用 `MgmtService` 契约，不直接访问 mgmt DSN/表；Local Provider 在 mgmt 域内执行自有表的 SQL（同一实例跨 schema 路由）。mgmt Remote 未启用且矩阵恒强制 Local，因此 Remote 上四个密钥环方法全部显式失败、不在 mgmt `/internal/*` 暴露密钥环密文端点（避免无谓扩大高敏配置的 HTTP 攻击面）；写/DDL 方法另做调用方域校验，只允许 mgmt 域或显式本地运维能力上下文（共享能力在 `security_audit.py`；授权需进程内能力+env 同时满足，fork/exec 子进程不继承进程内能力，CLI 仅写动作开启；已知派生子进程另剥离该环境变量）。`verify_table` 包装层对 Local 层已告警的 DB 异常不重复告警并按 fail-closed 返回 False，对 ports 未装配（`PortNotBound`）/Remote fail-closed 补一条限频 warning。
- **性能**：稳态每个进程按 DB 轮询间隔（默认 1s，`GRAPE_SECURITY_DB_RELOAD_SECONDS` 可调大）只做一次
  按唯一键的 `SELECT value FROM grape_t_security_keyring WHERE key_name=?`；密文未变直接复用内存配置，不重复 AES 解密/JSON 解析；
  写/轮换低频且仅 leader 执行（两阶段原有 propagation 等待不变）；DB 读失败不参与热路径重试风暴。
- **兼容**：无 DB 行/DB 不可用/测试环境回退原 `security.json`；旧版本节点只读文件，滚动升级时保留文件
  到全节点升级并完成导入后再删；回滚可恢复旧文件（配合备份）；配置字段/信封/token/011 语义均不变。
- **安全**：DB 仅存 AES-256-GCM 密文（`secenc1:`），KEK 独立于被加密密钥（不能用 `JWT_SECRET`/密钥环
  自身）；密文损坏/KEK 不匹配时 rotation 直接拒绝、缓存进程保留上次配置；日志/CLI/摘要不输出 secret；
  DB 行写权限仅 leader/导入命令；旧 key prune 后从 DB 环移除，不再有 `.bak-key-rotation` 明文残留。
  KEK 轮换属独立运维操作（需先重加密/重新导入，不能直接换 env 后重启）；建议从环境变量/密钥管理注入。
- 兼容/回退：DB 行存在且可解密时优先于 `security.json`；无该行/本进程无 DB 连接（测试/滚动升级）时
  保持旧文件读取逻辑不变。滚动升级先升级全部节点再把密钥迁入 DB/删文件，旧节点仍读旧文件。
- 轮换：DB 真源模式下 `key_rotation` 无论 `mode` 均使用 DB leader 锁（固定锁 key `security-rotation:db`）
  + 两阶段，只更新 DB 密文（不再写本机 `security.json`、不生成 `.bak-key-rotation`/本地 `.rotation.lock`），
  多主天然共享同一份密钥环；旧 key 到期 prune 即从 DB 环移除，不再有明文备份残留。
- 失败语义：DB 行存在但解密失败/DB 异常时有内存缓存则保留上次成功配置，否则回退旧文件配置（无文件时
  由启动门禁按 fail-closed 处置）；`rotation` 读 DB 行解密失败直接报错，不拿旧文件继续轮换。
- `security.json` 从存在变为不可读/被删的旧文件回退路径仍保留“保留上次成功配置”的 sticky 语义
  （见下）；但 DB 真源导入后该文件已非权威源。

**security.json 读取失败/消失的 fail-closed 语义**：进程已成功加载过文件配置后，若文件解析失败
（非法 JSON/读取错误）或从存在变为被删，`security_config._load()` 保留上次成功配置（不降级为空配置、
不把 `is_production()` 翻成 False），打限频 WARNING；文件恢复/重新出现后下一轮自动重载。首次加载即
失败（从未成功加载过）仍按原行为不缓存、返回空配置并重试。若确需删除配置使变更生效，请遵循变更
流程重启相关进程，而不是依赖运行期删文件。

判据是**叠加**的，不单看 `security.json`：

* `security.json` 的 `env` 为字面 `production`；
* 生产主机：`GRAPE_HOST_ENV=prod|production`，或引擎主机标识命中 prod 段；
* 目标库来源命中 prod 段：`GRAPE_DSN_RUNTIME` / `GRAPE_DSN_MGMT` / `GRAPE_DSN_INSIGHT` /
  `DEVOPS_DB_URL` / `DEVOPS_DB_NAME` / `GRAPE_RUNTIME_DB_NAME` / `DEVOPS_DB_HOST` / `DEVOPS_DB_PATH`，
  以及 `configs/db-backend.json` 的 `mysql.host` / `mysql.database`。

「prod 段」按词边界匹配 `prod` / `production`（如 `<domain>_prod_db`、`prod-db-01` 命中；
`productbox`、`reproduction` 不命中）。所以**连着生产库的开发机**（`env=development` 但库名/DSN
含 prod 段）也会拒绝派生 → 必须配 `credential_keys`。这不是误伤，是防止「以为在开发、实际在写生产库」。

启动门禁的校验口径：

* 环内至少一个独立 kid（非 `dev` / `derived` / `derived-*` / `hkdf2-`）；没有独立 kid 时，只有
  环内实际存在的家族与对应应急开关**同时匹配**才放行（`dev` 只认 `GRAPE_ALLOW_DEV_ENVELOPE=1`，
  派生家族只认 `GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY=1`），否则报错并列出环内家族与所需开关；
* 环内**独立签发 kid** 的材料不得等于 env `JWT_SECRET`（原文 32 字节、base64 32 字节、`sha256`、`HKDF`
  派生）、`jwt.secret_keys` 任一 secret（原文 32 字节、base64 32 字节、`sha256`、`HKDF` 派生），也不得
  等于内置 dev 公钥 `b"0"*32`；命中即报错，即使开了对应应急开关也一样（运行时与 011 共用
  `credential_key_material_error_for`，未经启动门禁的 worker/runtime 同样拒绝签发，见 §2）。
  回滚期把旧 `derived` / `dev` 条目与新独立 kid 同置环内是允许的（旧条目只读解密；待 011 覆盖自证通过
  且派生读开关完成 canary/全量后再移除）；
* **kid 严格规范化**：环内任一 kid 空/含空白或非 `[A-Za-z0-9_.-]`、缺 `kid:`、坏 base64、解码非 32 字节
  → 生产启动门禁报错；运行时签发整环拒绝（`KeyringConfigError`，开发/生产同口径）；读侧/audit 保留
  有效项。日志只记录序号/kid/原因，不回显密钥材料；
* 管理端签名密钥（`security_config.admin_jwt_startup_error()`，**启动与运行时共用
  `admin_jwt_config_error`**）：
  * `admin_jwt.secret_keys` 非空时：格式 `kid:secret`、kid 不重复、`kid_current` 必须在池内、池内每个
    secret ≥32 字符且不得等于 env `JWT_SECRET` 或 `jwt.secret_keys` 任一 secret；
  * env `ADMIN_JWT_SECRET` **即使池已配置**，只要设置了也做 ≥32 / 不复用校验；
  * 池与 env 都未配置时，生产判据下报错（首选轮换池；首次上线直接用池时可省略 env）。
  * **运行时校验**：生产判据下签发、验签与热加载复用同一校验——热改池为复用材料（如
    `a1:<JWT_SECRET>`）后签发抛错、旧/伪造 admin token 验签拒绝（不回退 dev/复用密钥）；开发态无池无
    env 的 dev 域分离兼容保留。缓存按原始输入（池原文、`kid_current`、env、`JWT_SECRET`、`jwt` 池原文、
    生产判据）键控，任一变化即重算。该项与 `credential_keys` 一起由 mgmt 启动门禁校验；LLM broker
    票据密钥**不在**启动门禁内（见 §6.4）。
* **用户 JWT 池**（`jwt.secret_keys` / `jwt.kid_current`）：与 `admin_jwt` 同口径——池非空时校验语法、
  `kid_current` 命中、每个 secret ≥32；只有 `kid_current` 无池、`kid_current` 拼错/缺失、池语法错均报
  明确错误。**任何环境**下 mgmt 启动门禁发现该错误都会拒绝启动（`JWT 密钥池配置错误：...`）。
  **生产判据 = `is_production()` 或 DB/主机 prod 标记**（`dev_envelope_forbidden_reasons()`）：命中且
  **无池** → `validate_jwt_secret()` False、签发抛 `RuntimeError`（强 `JWT_SECRET` 也不放行）；非生产
  无池保留 `JWT_SECRET`/开发随机回退；生产判据下仍要求显式配置 `jwt` 池。**验签**：池内 secret <32 的
  kid 即使命中/被 `kid_current` 指向也拒绝验签；≥32 旧 kid 仍可验；无 `kid` 旧 token 保留 env
  `JWT_SECRET` 回退（生产下不能据此签发）。详见 `docs/security/admin-auth-and-xff-hardening.md` §1.4。

### 3.6 盐不可变（`credential_kdf_salt`）

* `credential_kdf_salt` 是 `configs/security.json` 的字段（不是环境变量）。盐只影响**派生**路径
  （`hkdf2-<8hex>`）；显式 `credential_keys` 不受影响。
* 一旦写出过 `hkdf2-` 信封，盐就是密钥的一部分：改盐 → 派生字节变 → 旧信封 kid 后缀对不上 →
  unknown kid → 解不开，**不可逆**。
* 所以：盐必须在第一个 `hkdf2-` 信封落库前定下来；之后要动，只能先配独立 `credential_keys` 并把 011
  跑到 0 残留。
* 默认盐是应用级常量；只有「同一起源密钥要跨安装隔离」时才需要覆盖。
* **代码侧保护**：启动自检（`credential_crypto.startup_audit()`；mgmt 进程的 `main.py` /
  `grape_server.py` 调用，其它进程不跑）把当前盐的指纹与
  `$WORKSPACE_DIR/data/.credential_kdf_salt.pin`（`WORKSPACE_DIR` 为工作区根，可用
  `DEVOPS_WORKSPACE_DIR` 指定；pin 路径可用 `GRAPE_CREDENTIAL_KDF_SALT_PIN` 覆盖）
  比对：不一致就告警「旧 `hkdf2-` 信封会变成未知 kid」。只告警不阻断——已配显式 `credential_keys`
  的部署不受盐影响；确认无 `hkdf2-` 残留后可删 pin 文件。
* pin 的语义是「**该实例首次启动时**记录的盐指纹」，不保证是「首次派生时」：即使只配显式
  `credential_keys`、从未写 `hkdf2-` 信封，首次启动也会写下当前盐的 pin。它只能发现该实例
  「首次记录之后」的改动；多主机/无持久盘的容器场景不能依赖它做全局检测，历史已改过的盐它也看不出来。

### 3.7 `JWT_SECRET` 从哪来（迁移与兼容读）

* `derived_credential_key_for_kid()` 只读 **env** `JWT_SECRET`，**不读** `security.json` 的
  `jwt.secret_keys`（密钥池里有多份，无法判断历史信封用的是哪一份）。
* 若某环境只把 JWT 密钥放在 `security.json` 的 `jwt.secret_keys`、进程 env 没有 `JWT_SECRET`：
  历史 `derived*` 信封会被 011 判成「解不开」，运行时也无法按 env 回落。脚本会显式提示这一点——
  **此时「解不开 N」不等于「换过密钥 / 凭据损坏」**。
* 迁移前必须让跑脚本的进程拿到「写历史信封时用的那份」`JWT_SECRET`（从实际部署的 env 文件加载；
  例如 `set -a && . <deploy-env> && set +a`）；拿不到就先别下「凭据不可恢复」的结论。
* 注意区分：`security.json` 的 `jwt` 池配置非法会让 mgmt 在任何环境启动失败、用户 token 签发
  fail-closed（见 `docs/security/admin-auth-and-xff-hardening.md` §1.4），但 011 脚本仍只读**运行环境的
  env `JWT_SECRET`**；`jwt` 池合规不等于脚本拿得到历史派生密钥，反之迁移环境仍需保留旧 `JWT_SECRET`。
* 011 的「命中 0 / 迁移完成」只针对当前扫描覆盖：MANIFEST + 未登记表列扫描（或显式接受的边界）+
  停写/多轮复核；不能把任一单独 0 命中扩大为「所有凭据与 `JWT_SECRET` 完全脱钩」。

## 4. 回滚

* **代码回滚**：旧代码只按 `get_credential_keys()` 给出的密钥环查找 kid：配了显式
  `credential_keys` 时环就是配置里的条目，**不会**像新代码那样按 env `JWT_SECRET` 回落派生；
  未配显式密钥时旧代码才会从 env `JWT_SECRET` 派生 `derived-<hash8>` 并把这个别名放进环。
  回滚窗口内环里同时保留新独立 kid（如 `ck1`）与历史 kid 条目，旧代码就能读新信封与旧信封：
  历史 `derived-<hash8>` 需按真实 kid 名给出 `base64(sha256(旧 JWT_SECRET))` 材料，`dev` 需保留
  `dev` 条目；某进程的环缺条目时，旧代码按未知 kid 处理（读侧「不可用 → 回落下一档」，不会硬失败）。
* **数据回滚**：备份表 `grape_t_rewrap_011_bak_<UTC>_<pid>` 有 `table_name` / `column_name` /
  `row_pk` / `old_value` / `new_value`；推荐用 `--rollback <备份表>`：
  ```bash
  python3 scripts/migrations/011_rewrap_derived_credential_envelopes.py --rollback grape_t_rewrap_011_bak_<UTC>_<pid>
  ```
  有 `row_pk` 时按 `WHERE pk=row_pk AND BINARY col=new_value` 主键定位恢复（SQLite 用普通比较）；
  旧版备份表无 `row_pk` 列时回退 `WHERE BINARY col=new_value` 值匹配（MySQL 逐字节，SQLite 普通
  比较），顺序无依赖；只允许恢复 MANIFEST/JSON_MANIFEST 表列，非法表名/结构不完整返回 2。
  `--import-db` 非 dry-run 会在写入前幂等建表（空库首次部署不依赖 mgmt 进程先迁移）；备份只包含被重封的值，
  解不开的行本来就没动；备份表建在当前连接的域库内（裸表名
  `grape_t_rewrap_011_bak_<UTC>_<pid>`）；回滚时连同一个域库执行。确认无需回滚后再删备份表。

### 3.3.1 备份表清理策略（A6）

- **命名与识别**：新脚本创建的备份表统一为 `grape_t_rewrap_011_bak_<UTC>_<pid>`，与主控表同前缀；未登记表扫描同时排除旧版本/演练遗留前缀 `grape_rewrap_011_bak_*`（仅防御测试/旧快照库残留，不承诺旧前缀表 `--rollback` 兼容，生产未执行 011 时通常无此旧表）。巡检/权限模板按 `grape_t_` 前缀纳管，不再出现未登记大表。
- **清理时机（必须满足全部）**：`--apply` 返回 0；随后一次 dry-run 在 MANIFEST 与未登记扫描均 0 残留（或残留已登记并说明范围）；保留观察窗口 **7 天**（无回滚需求、业务验证通过；如需延长必须由安全/运维负责人在变更单记录原因）。
- **责任人与动作**：由该域库 owner（DBA/运维）执行，先在对应域库列出匹配 `grape_t_rewrap_011_bak_%` 的表并核对 `table_name/column_name/old_value` 回滚需求，再 `DROP TABLE`；禁止跨库盲删、禁止用敏感值作为表名输入。清理后复查 `information_schema.tables` 无该前缀残留。
- **数据处置**：备份表含旧/新凭据信封（密文），属敏感数据；超过保留窗口不得继续留存或复制到备份盘之外，清理动作记入变更/审计台账（只记表名、时间、操作人，不记信封信封值）。
- **自动化**：当前由迁移输出表名 + 本策略人工清理；后续如补自动化清理脚本，必须复用同一前缀白名单与「dry-run 0 残留 + 观察窗口」门禁，并写审计。
* **时序**：`JWT_SECRET` 轮换后，旧 `derived` 信封不可恢复；数据回滚到依赖派生的状态也需要轮换前
  那份 `JWT_SECRET`。回滚窗口内保留旧 `JWT_SECRET` 副本，且不要提前删旧 kid 条目。
* **派生只读开关回滚**：开启 `GRAPE_FORBID_DERIVED_CREDENTIAL_READ` 后若出现 `UnknownKeyError`/凭据
  缺失，取消该 env 并重启进程即恢复环外派生回落（已重封到独立密钥的数据不受影响）；不要靠改代码或
  手工删环条目回滚。
* **迁移残留的回滚边界**：用 `--accept-unlisted` / `--no-scan-unlisted` / `--accept-undecodable` 接受
  过的残留/未登记命中不是「已迁移」；回滚或重跑 011 时仍须按 §3/§2.1 处置（补登记/清理/重配凭据），
  否则关闭派生回落或轮换 `JWT_SECRET` 后它们会变成不可解。

**待完成 / 上线前证据项（arch 审查 B-01/B-02/C-05；未关闭，不声称已通过）**：

* **B-01（011 回滚演练 + 生产规模测量）**：已有 `--rollback <BACKUP_TABLE>` 自动回滚与自动化用例（主键
  `row_pk` 定位、旧备份表值匹配回退、非法表名拒绝）；隔离库功能演练（优化前数据见 §3.1.2）已完成
  runtime 39,799 行/103 表/3000 信封、mgmt 500 行、insight 1000 行的 apply/复核/抽样验证；仍缺：
  **优化后**（主键定位 apply + `--rollback`）在目标 MySQL/SQLite 等规模副本重跑并留档「apply → 备份表
  回滚 → dry-run 恢复 → 再 apply」、锁等待/主从延迟、优化后耗时与备份表体积。**上线前必须补做**，否则
  不得认为迁移在生产窗口已具备生产级性能/回滚验收证据。
* **B-02（轮换可观测性）**：已接入 Prometheus Metrics（`grape_security_rotation_runs_total` /
  `errors_total` / `duration_seconds` / `last_success_timestamp_seconds` /
  `keys_pruned_total` / `grape_security_keyring_writes_total`）、Tempo `feature_span`
  （`security_rotation.rotate/prune/run_due`）、feature 级 Pyroscope 标签
  （`feature=security_rotation`，`GRAPE_PYROSCOPE_ENDPOINT` 开启时生效）与 `deploy/alerts.yml`
  告警规则；剩余待补的是生产阈值实测基线/演练记录（规则阈值已注明推导与占位来源），
  详见 `docs/security/key-rotation.md` §9。
* **C-05（shared 真实 DB leader/共享盘/多实例演练）**：`shared` 轮换的真实环境演练（DB leader 竞争/
  释放/过期、共享盘 rename/fsync、多实例并发、NTP、崩溃恢复、CLI ensure_bound）尚未完成并留档；详见
  `docs/security/key-rotation.md` §9。**完成前生产不得开启 `shared`**；迁移证据（B-01）与轮换证据
  （C-05）是两件事，互不替代。

## 5. 场景用例

| # | 场景 | 期望行为 | 怎么验 |
|---|---|---|---|
| 1 | 生产首次启用，mgmt 未配 `credential_keys`，判据命中 | 启动门禁报错、不启动，提示配 `credential_keys` | 启动聚合 errors 里有「凭据加密密钥不可用」或「生产环境必须配置凭据加密密钥」；非 mgmt 进程不做此门禁 |
| 2 | 生产已配 `ck1`，还有旧 `derived-<8hex>` 信封 | 新写入 kid=`ck1`；旧信封仍可读（env `JWT_SECRET`，或环里按真实 kid 配） | 加密一次看 kid；解一条旧信封；`dev` 信封需环内保留 `dev` 或已迁移 |
| 3 | 开发机 `env=development` 但连生产库 | 同样拒绝派生（判据叠加，不只看 security.json） | `DEVOPS_DB_NAME=<domain>_prod_db`（或 `DEVOPS_DB_URL` / `configs/db-backend.json` 命中 prod）时调 `get_credential_keys()` 应抛错 |
| 4 | 迁移窗口应急 | 只有 `GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY=1` 能放行派生 | 不设开关抛错；设了返回 `hkdf2-<8hex>`；`GRAPE_ALLOW_DEV_ENVELOPE=1` 不放行派生 |
| 5 | 同时设 `GRAPE_ALLOW_DEV_ENVELOPE=1` | **不得**放行「禁止派生」——两个开关互不串扰；启动门禁按环内实际家族匹配开关 | 回归测试 `test_production_derivation_stays_forbidden_when_dev_override_set`；环内只有 `dev` 且只开派生开关时门禁不应放行 |
| 6 | 迁移 dry-run | 按信封计数（JSON 一行可含多个），不改数据；默认先跑未登记表列扫描 | 输出 `命中/可重封/解不开/重封失败` 与未登记扫描统计；无未登记命中时退出码 0（依赖/配置/拓扑/DB 连接/未登记命中/扫描失败时为 2）；库值不变 |
| 7 | 历史上换过 `JWT_SECRET` 的行 | 报「解不开」，保持原样，列入重配清单 | dry-run/apply 的 `解不开 N` 与 `表.列(kid)` 清单；`--apply` 退出码 3 |
| 8 | apply 后复核 | MANIFEST 0 残留且未登记扫描通过（0 命中）才输出「自检通过」并 exit 0；有可迁移残留 exit 1；仅不可解残留输出残留数量并 exit 3（`--accept-undecodable` 才 0，且不代表无残留）；`--accept-unlisted` 时只输出「自检通过（MANIFEST 范围）」；`--no-scan-unlisted` 时**不输出「自检通过」**，明确「未登记扫描已跳过，覆盖未证明」（apply 仍可 exit 0）；DB 连接/计划/备份/改写/复核异常 exit 2 | 再跑 dry-run：干净时为 0 命中且扫描 0 命中；有残留时按退出码与文案判断；`--no-scan-unlisted` 时确认输出含「覆盖未证明」 |
| 9 | 回滚代码到旧版 | 旧代码按环读取新/旧 kid（环里同时保留）；数据按备份表回滚 | **回滚演练（B-01 待完成）** + `old_value` 反向覆盖；旧代码缺少环条目时按未知 kid 处理 |
| 10 | 新 worker 机型没有 `security.json` / `credential_keys` | 用 `/env` 的 `env_extra_plain` 与 claim 的明文 dict，不本地解密；旧 worker 或需要本地解密密文快照的回退路径仍需同一份 `credential_keys` | 检查 worker 版本与服务端版本；见 §6.3 兼容矩阵 |
| 11 | 改了 `credential_kdf_salt` 再重启 mgmt | 启动自检告警「盐指纹不一致」，旧 `hkdf2-` 信封解不开 | 看 WARNING；pin 文件路径 `$WORKSPACE_DIR/data/.credential_kdf_salt.pin`；只告警不阻断 |
| 25 | 独立 credential kid 复用 JWT 材料/dev 公钥，或未经 mgmt 启动门禁的 runtime/worker 签发 | `credential_key_material_error_for` 命中：启动门禁报错；运行时（含 worker/runtime）签发抛 `KeyringConfigError`；读侧保留该 kid 以解历史信封，不用于签发 | 测试：`tests/api/test_security_review_fixes.py` 的 `test_credential_key_material_error_for_dev_public_key_and_families` / `..._jwt_secret_materials` / `..._jwt_pool_materials`；`tests/kernel/test_credential_key_separation.py` 的 `test_runtime_signing_rejects_reused_or_dev_key_material`、`test_signing_helpers_reject_reused_material` |
| 26 | `credential_keys` 中 kid 空/含空白/非法字符、缺 `kid:`、坏 base64/长度不对 | 生产启动门禁报错；运行时签发整环拒绝（`KeyringConfigError`，开发/生产同口径）；读侧/audit 仍保留有效项；日志只记序号/kid/原因，不回显密钥 | 测试：`tests/api/test_security_review_fixes.py` 的 `test_credential_startup_gate_rejects_dev_key_and_malformed_kids`；`tests/kernel/test_credential_key_separation.py` 的 `test_parse_keyring_strips_kids_and_rejects_empty_or_malformed`、`test_startup_gate_enforces_kid_and_material_rules` |
| 27 | 011 目标签发 kid 属派生/dev 家族、等于 dev 公钥、复用 JWT 材料，或 kid 非法 | 目标材料校验失败 → exit 2、不写库；校验通过前不打印「（独立密钥）」 | 测试：`tests/kernel/test_credential_key_separation.py` 的 `test_migration_refuses_target_key_material_reuse`、`test_migration_refuses_invalid_kid_ring`、`test_target_kid_calls_public_material_validator` |
| 28 | 011 运行中 DB 连接/元数据/拓扑/计划/备份/改写/复核异常 | 统一 exit 2 并明确报错；备份/改写阶段异常提示「部分数据可能已提交，请停写复核后重跑」，不再误报 0 命中/干净 | 测试：`tests/kernel/test_migration_011_unlisted_scan.py` 的 `test_db_connection_failure_exits_2`、`test_topology_db_error_exits_2` 等 |
| 29 | security.json 热加载坏 JSON/被删除/字段类型错误；或首次启动即缺失/坏 JSON | 已成功加载过 → 保留 last-known-good（不清空、不降级生产判据），修复后自动重读；**首次无 last-good** → 缺失按空配置（dev）、坏 JSON 返回空并重试，生产判据依赖 `GRAPE_HOST_ENV`/DB 标记兜底 | 测试：`test_security_hot_reload.py` 的 `test_malformed_config_keeps_last_known_good_and_recovers`、`test_delete_and_read_failure_keep_last_known_good`、`test_config_field_type_errors_safe_and_retain_last_known_good` |

### 5.1 盐改动的启动自检

* `startup_audit()` 只在 mgmt 进程（`main.py` / `grape_server.py`）执行：读 pin 文件与当前盐指纹比对，
  不一致即 WARNING；
* 场景：改盐后重启 → 日志出现「credential_kdf_salt 与首次派生时不一致」，旧 `hkdf2-` 信封将解不开；
* 只告警不阻断；确认已迁移到显式 `credential_keys` 后可删 pin 文件，或把盐改回原值；
* pin 是每实例本地文件，只覆盖「首次记录之后」的改动（见 §3.6）。

## 6. worker 侧解密收敛

### 6.1 服务端下发的快照契约

| 出口 | 字段 | 语义 |
|---|---|---|
| claim（`service.get_task` 出口） | `env_extra` | `agent_tasks.env_extra` 在出参前已解密为 **dict**；解密失败时 `env_extra={}` 且带 `env_extra_error`（`ENV_EXTRA_KEY_UNKNOWN` / `ENV_EXTRA_DECRYPT_FAILED` / `ENV_EXTRA_CRYPTO_UNAVAILABLE` / `ENV_EXTRA_PLAINTEXT_INVALID`）。claim 响应不再返回密文串 |
| `GET /api/runtime/tasks/{id}/env` | `env` | 本次新鲜 env（不含快照键；Issue #990 契约） |
| 同上 | `env_extra_included` / `env_extra_plain` | 服务端解密后的任务快照。`included=true` 表示快照可用（空 dict 也是合法快照）；解密失败时 `included=false`、`plain={}` |
| 同上 | `llm_cred_missing` / `env_error` / `error_code` | LLM 凭据准备或 LLM broker 换票失败标记（见 §6.4） |

`/env` 在 `ensure_task_access` 之后组装：先做任务归属校验，再读任何 env/密钥；跨账号 404 掩码，
拒绝路径不组装任何 env。`env_extra_plain` 在 `sync_task_session_token` 之后解密，避免下发轮换前的旧
token。`/env` **不返回** `env_extra_error` 字段：快照解密失败只体现为 `env_extra_included=false`、
`env_extra_plain={}`；原因码在 claim 的 `env_extra_error`、任务详情与 `takeover-context` 中透出。

worker 进程里曾用到凭据密钥的位置（收敛后只有旧回退路径还会走到本地解密）：

| 位置 | 用途 |
|---|---|
| `engine/agent.py` / `engine/cloud_worker.py` | 任务快照 `env_extra`：优先 `/env` 明文；claim 的 dict 直接可用；只有字段仍是密文串时才本地解 |
| `agents/sandbox/sandbox_context.py`、`engine/deploy_evidence.py` | 读内存里的任务快照；新 worker 已把 `task["env_extra"]` 换成明文 dict，`decrypt_env_extra` 收到 dict 直接返回 |
| `agents/sandbox/token.py` | LLM 代理票据 HMAC 密钥：`llm_broker` 轮换池 > env `GRAPE_LLM_TOKEN_SECRET` > 开发/测试 keyring 派生；生产判据下缺/弱/复用报错；`tkh1` 格式不变（无 kid），验签 try-all；池/策略约 1s 热加载，自动轮换见 `docs/security/key-rotation.md` |

### 6.2 新 worker 的消费顺序与显式失败

* `/env`：`env_extra_included=true` 时以 `env_extra_plain` 为准（空 dict 也是合法快照），不再本地解密；
* 回落：`/env` 没给明文快照时，claim 的 `env_extra` 已是明文 dict 可直接用（无需密钥）；只有任务字段
  仍是密文串（旧服务端/历史形态）时才本地解密——这条路径才需要 worker 配 `credential_keys`；
* **显式失败（不再静默空 env）**：任务有快照意图（`env_extra` 非空，或 claim 带 `env_extra_error`）
  但拿不到可用快照时：
  * `agent.py` 不把 claim 失败后的 `{}` 当合法空快照本地解；`/env` 没给 `env_extra_plain` 且 claim 带
    `env_extra_error`（或本地解密失败）时，`_res.dispose()` 后返回 `{"_error": "...env_extra_error=... task=..."}`
    并 `_started=False`，由外层 `_run_loop` 调 `client.fail` 上报失败（agent 本身不直接 `client.fail`）；
  * `cloud_worker.py` 同样识别 `env_extra_error`，记录 `env_snapshot_unavailable` 并调用
    `client.fail(..., error_code="ENV_SNAPSHOT_UNAVAILABLE")`，返回 `_error`；
  * 若 `/env` 返回 `env_extra_included=true`（即使 `env_extra_plain={}`），以服务端结果为准，忽略 claim
    侧的 `env_extra_error`，不误失败；
* `engine/client.py`：`get_task_env_full_with_extra`（cloud worker 用）会把 `/env` 顶层的
  `llm_cred_missing` / `env_error` / `error_code` 等标记注入返回的 `env`；`get_task_env_with_extra`
  （agent 用）只返回 `(env, env_extra_included, env_extra_plain)`，不注入这些标记。两者结果都按调用
  返回、不存实例状态（并发任务安全）；
* 下游消费者（`sandbox_context` / `deploy_evidence`）不再需要密钥：新 worker 把内存里的
  `task["env_extra"]` 换成明文 dict，它们的 `decrypt_env_extra` / `_parse_env_extra` 收到 dict 直接返回。

### 6.3 兼容矩阵

| worker | 服务端 | claim `env_extra` | `/env` 快照 | 行为 |
|---|---|---|---|---|
| 新 | 新 | dict 或 `{}`+`env_extra_error` | 有 `env_extra_plain`（含空 dict） | 用 `/env` 明文，**不需要** `credential_keys`；`/env` 无明文时用 claim dict；两侧都拿不到时显式失败；`/env` 报 `included=true` 时忽略 claim 错误 |
| 新 | 旧 | dict 或 `{}`+`env_extra_error`（旧服务端 claim 同样解密） | 无 `env_extra_plain` | claim 已给明文 dict 时直接使用、无需密钥；claim 失败（`env_extra_error`）且无明文时显式失败；仅当任务字段仍为密文串时才本地解密（需 key） |
| 旧 | 新 | dict 或 `{}`+`env_extra_error` | 有但旧 worker 忽略新字段 | 行为不变：claim 的 dict 直接解（无需密钥）；claim 失败时按旧逻辑继续，不显式失败 |
| 旧 | 旧 | dict 或 `{}`+`env_extra_error` | 无 | 不变 |

注意：claim 与 `/env` 可能由不同进程（甚至不同密钥环）处理。只要其中一侧能给出可用快照（优先
`/env` 明文，其次 claim dict），任务就能继续；两侧都解不开时才触发显式失败。`/env` 的快照为空 dict
但 `included=true` 时按合法空快照处理，不算失败。

### 6.4 票据密钥与 broker 失败路径

* **密钥配置（与用户 JWT / 管理端密钥同构）**：`configs/security.json` 的 `llm_broker.secret_keys` +
  `llm_broker.kid_current`（轮换池，`kid:secret,...`）> env `GRAPE_LLM_TOKEN_SECRET`（**可选**兼容回退：
  单密钥、无 kid 轮换；首次上线直接用池时可省略）> 开发/测试 keyring 派生（仅 embedded）。每个 secret
  ≥32 字符，不得等于 `JWT_SECRET` 或 `jwt.secret_keys` 任一 secret；`secret_keys` 非空时 `kid_current`
  必须在池内（结构错误直接报错，不静默回退 env）；生产判据下缺/弱/复用拒绝，开发/测试短值可用。该项
  **不在** mgmt 启动门禁内：首次签发/校验票据时校验；external 数据面进程启动时校验「config 池语法 +
  `kid_current` 在池内」或「env 非空」二选一（两者都空直接失败）。池与 `key_rotation` 策略约 1s 热加载
  （env 变更需重启）；可开启 `key_rotation.domains.llm_broker` 自动轮换（默认关；需显式 `mode`，多实例
  用 `shared` 且所有验签方共享同一份 `security.json`；`grace_minutes` 须 ≥ 最大票 TTL（省略时默认由票 TTL 推导 ≈70 分钟，显式小于票 TTL 会拒绝轮换）；
  见 `docs/security/key-rotation.md`）。
* **需要它的进程**：签发/校验 LLM 代理票据的进程（服务端 `/env` 签发、`llm_proxy` 验签、external
  数据面；四进程布局下由 `grape-worker-server` 承载，单进程 `main:app` 同进程；本机嵌入式
  `is_local=True` 与服务端同进程同一份）。远程 worker 经 HTTP 由服务端处理、只判断票据形态，
  **不需要**配这个变量。
* **`tkh1` 格式不变（无 kid）**：仍是 5 段 `tkh1.<task_id>.<backend>.<exp>.<hmac>`；签名只用当前
  签发密钥（`kid_current` 对应 secret，无池时用 env），验签方对候选集合（`llm_broker` 池内**全部**
  密钥 + 如仍设置的 env 旧密钥；无配置时开发派生单密钥）逐一尝试，任一匹配即通过。`ctr1` 控制面票
  同样无 kid、TTL 30s，共用同一候选集合。
* **轮换顺序（不能反）**：所有签发/验签进程（服务端/embedded、`llm_proxy` 所在进程、external 数据面
  与 Rust 数据面）先把新 kid 加入 `llm_broker.secret_keys` → 切 `llm_broker.kid_current` → 等最大票
  TTL（用户票 `RUNTIME_TASK_TIMEOUT+300s`；ctrl 票 30s）→ 移除旧 kid（如仍设置 env 旧密钥，此时一并
  撤掉）。external 数据面与 `llm_proxy` 必须看到**同一密钥集合**；`scripts/grape-broker-run.py` 支持
  config 池或 env 二选一（两者都空直接拒绝启动，嵌入 keyring 回退跨进程不可用）。
  * **自动轮换**：`key_rotation.domains.llm_broker`（默认关；仅已配 `llm_broker` 池时，env 回退域跳过；
    需显式声明 `key_rotation.mode`：单机 `single_host`，多实例/多主 `shared`）按同一顺序执行：新 key
    入池 → 切 `kid_current` → 宽限期保留旧 key → 到期 prune；`shared` 下为 leader + 两阶段（stage 追加
    新 key/pending → 等 `propagation_seconds` → finalize 切 current/prune），leader 不可用/DB 异常时
    fail-safe 停摆不写。宽限 `grace_minutes` 省略时默认由票 TTL 推导（`RUNTIME_TASK_TIMEOUT + 300s` 再加
    300s 余量，默认 70 分钟）；显式配置小于最大票 TTL 时该域轮换被拒绝并报 `grace_ttl_error`，需调到
    `≥ ceil(票 TTL/60)` 或同步调整 `RUNTIME_TASK_TIMEOUT`（见 `docs/security/key-rotation.md` §2）。多机
    不自动分发配置：所有验签方（含 external/Rust）必须共享同一份 `security.json`（同一 realpath/挂载）
    并能在传播窗口内读到新池；否则保持自动关闭（见 `docs/security/key-rotation.md` §3、§7）。
  * **热加载**：`llm_broker` 池 / `kid_current` / `key_rotation` 约 1s 内自动生效（external 数据面读取
    同一份 `configs/security.json` 时同样生效；独立主机需先同步文件）；env 变更仍需重启；启动门禁只在
    启动时执行（热改配置不会重跑）。管理台 LLM broker 设置接口的 `secret_configured` 反映 config 池或
    env 任一已配置（只回布尔，不回显 secret）。
* **首次切到轮换池（分支前已在用 env 的旧票）**：`GRAPE_LLM_TOKEN_SECRET` 在分支前可能已是既有生产 env
  （external/embedded broker 已用）。首次切到 `llm_broker` 池时，在途旧票 TTL ≤
  `RUNTIME_TASK_TIMEOUT+300s`（ctrl 票 30s）；任选其一：
  1. **推荐**：把旧 env secret 作为旧 kid 纳入 `llm_broker.secret_keys`（无需 env）→ 等一个票 TTL 后从池
     中移除旧 kid；
  2. 短暂保留 env `GRAPE_LLM_TOKEN_SECRET` 至旧票过期，再从所有进程撤掉；
  3. 接受至多一个 TTL 的旧票验签失败（任务侧失败重试）。
  这不是长期迁移窗口；**首次上线**（分支前无 broker env / 无在途旧票）直接用池即可，env 可省略。
* **换票失败（含缺 `llm_broker` 配置）**：
  * `/env` 从返回的 `env` 中**移除真实 `_LLM_API_KEY`**（保留 `_LLM_PROVIDER` / `_LLM_MODEL` /
    `_LLM_BASE_URL` 等非敏感元数据），并带 `llm_cred_missing=true`、`llm_cred_source="env_error"`、
    `env_error=true`、`error_code="LLM_BROKER_TOKEN_ISSUE_FAILED"`、`llm_cred_hint`；
    `env_extra_included/plain` 不变；
  * `cloud_worker` 看到 `llm_cred_missing` 立即 fail-closed（不建箱，`client.fail` 带该 `error_code`）；
  * `agent.py` 不消费 `llm_cred_missing` / `env_error`（`get_task_env_with_extra` 也不注入这些
    marker）；它依赖「真实 key 已从 `/env` 剥离」保证无法直连上游，agent/嵌入式路径拿不到 key，任务会
    在引擎侧 LLM 调用时失败，**不是**入口即时显式失败。agent 的显式失败守卫只覆盖 claim
    `env_extra_error`（以及 `/env` 无 `env_extra_plain` 且本地解失败）这条快照链；
  * `llm_proxy` 的 external 数据面与 `llm_broker_control` 的 ctrl 票路径把密钥配置错误（缺/弱/复用/
    池非法）映射为可操作错误：external 转发返回 503（`error_code=LLM_TOKEN_SECRET_UNAVAILABLE`），
    control-plane 票据签发/校验返回 503（提示配置 `llm_broker.secret_keys` 或
    `GRAPE_LLM_TOKEN_SECRET`），不再返回裸 500；embedded 验签经 `verify_proxy_token` 包装仍为 401
    （既有行为）；正常 invalid / expired / used 仍 401、object_mismatch 仍 403；
  * broker 关闭（直连）时保留真实 `_LLM_API_KEY`，行为不变。
* 结论：**新 worker + 新服务端 + LLM broker 票据密钥已配置（`llm_broker` 轮换池或 env）→ worker 侧不再
  需要 `credential_keys`**；凭据密钥只留在服务端。

### 6.5 越权检查

| 检查点 | 结论 |
|---|---|
| `/tasks/{id}/env` | `_require_credential`（运行时凭据）+ `ensure_task_access`，**任务归属校验先于任何 env 组装**；跨账号 404 掩码，拒绝路径不组装任何 env |
| `ensure_task_access` | runtime 锚（任务所在 runtime 的 credential_id == 调用凭据）或同 owner 才放行；否则 fail-closed（404/403） |
| claim 系列端点 | 仅 `rta_` 运行时凭据可过（D2 凭据隔离）；任务按池/标签/凭据过滤 |
| `takeover-context` | env_extra 解密后 `redact_env_extra` 脱敏再出网 |
| `env-audit` | 只返回字段级「注入成功/丢失」状态，不返回值 |
| `env_extra_plain` | 与 `/env` 同一鉴权（`_require_credential` + `ensure_task_access`）；只向任务归属方（runtime 锚或同 owner）下发；禁止写日志（worker 的 env 不打印） |

### 6.6 场景补充

| # | 场景 | 期望 |
|---|---|---|
| 12 | 新 worker + 新服务端 | `/env` 返回 `env_extra_plain`；worker 不本地解；无 `credential_keys` 也能跑 |
| 13 | 新 worker + 旧服务端 | 旧服务端 claim 已返回明文 dict（或 `{}`+`env_extra_error`）；无 `env_extra_plain`：claim 给明文 dict 时直接可用、无需密钥；claim 报 `env_extra_error` 时显式失败；仅密文串回退才需要 key |
| 14 | 快照解密失败（kid 不在环） | claim 返回 `env_extra={}` + `env_extra_error`，`/env` 返回 `included=false`、`plain={}`；两侧都拿不到明文 → 新 worker 显式失败（不把空 env 当成功）。若 claim 与 `/env` 分属不同密钥环且一侧能解，则以能解的一侧为准（优先 `/env` 明文）；`/env` 报 `included=true`（含空 dict）时按合法快照处理 |
| 15 | 新 worker 无 `credential_keys` + 生产判据 | `/env` 给明文，worker 不本地解、下游读明文 dict；可正常跑 |
| 16 | **服务端**未配置 LLM broker 票据密钥（`llm_broker` 池与 env 均无）+ 生产判据（启用 LLM broker 时） | 签发/校验票据时报错（要求配置），不会静默从 keyring 派生；`/env` 移除真实 key 并带 `llm_cred_missing` / `env_error` 标记；`cloud_worker` 立即 fail-closed（不建箱）；`agent` 路径不消费 marker、也拿不到真实 key（引擎侧 LLM 调用失败，不能直连绕过）；external/ctrl 通道返回 503 可操作提示而非 500；远程 worker 不受影响（它不签发/验签） |
| 17 | 新 worker 无 `credential_keys` + 旧服务端 + 任务快照解密失败 | claim 返回 `{}`+`env_extra_error`、`/env` 无 `env_extra_plain` → 显式 fail：`agent.py` 返回 `_error`（由外层上报 failed）、`cloud_worker.py` 上报 `ENV_SNAPSHOT_UNAVAILABLE`；不带着空 env 继续跑。若 claim 能给出明文 dict 则不需要密钥即可运行 |
| 18 | `llm_broker` 池首次启用（旧 env 票）与轮换 | 首次从 env 切池：旧 env secret 纳入池（或短暂保留 env）时旧票可验，接受至多一个 TTL 失效亦可；切 `kid_current` 后新票用新 key；旧 kid 仍在池内时旧票仍可验（try-all），移除旧 kid 后旧票验签失败；`tkh1` 仍为 5 段无 kid；首次上线无旧票时直接用池、env 可省略；开启 `key_rotation.domains.llm_broker` 时按同一顺序自动执行（默认关；需显式 `mode`；多实例 shared 走 leader+两阶段；宽限 `grace_minutes` 省略时默认由票 TTL 推导（默认 70 分钟）且 ≥ 票 TTL，显式小于票 TTL 拒绝轮换；详见 `docs/security/key-rotation.md`）（测试：`test_config_pool_rotation_keeps_old_ticket_until_key_removed`、`test_config_pool_signs_with_current_kid_and_verifies`、`test_config_pool_precedes_env_but_env_old_secret_still_verifies`；自动轮换/热加载见 `tests/kernel/test_security_key_rotation.py`、`test_security_hot_reload.py`） |
| 19 | 011 未登记表/列命中疑似历史信封 | 默认扫描输出 `table.column=count`（不打印值）并 exit 2，不进入迁移；`--accept-unlisted` 继续但结论只限「MANIFEST 范围」；`--no-scan-unlisted` 明确「未登记扫描已跳过，覆盖未证明」、**不再显示「自检通过」**（apply 仍可 exit 0）；扫描失败/DB 连接/拓扑异常 exit 2；备份表/internal 表不扫；清单表未列出的列也扫；目标 kid 复用材料/dev 公钥/非法 kid → exit 2（测试：`tests/kernel/test_migration_011_unlisted_scan.py` 及凭据目标材料用例） |
| 20 | 011 apply 期间并发写入 | apply 对单列主键表按 `pk + 旧值` 定位（无主键回退旧值匹配）；计划后被并发改写的旧值不覆盖/可能漏改，复核/再 dry-run 发现可迁移残留 exit 1，需停写/重跑直至干净；未登记列在扫描后新增写入不被本次 apply 覆盖；单次 dry-run 0 不能证明脱钩（验证方式：维护窗口停写 → apply → 复核 → 再 dry-run → 核对未登记扫描统计） |
| 21 | 派生只读开关 `GRAPE_FORBID_DERIVED_CREDENTIAL_READ` | 默认关：环外 `derived*`/`hkdf2-*` 仍按 env `JWT_SECRET` 回落；开启：环外返回 `None`→`decrypt` 抛 `UnknownKeyError` 并告警一次；环内显式 kid（含显式 `dev`/derived 条目）仍可解；`dev` 环外本就不回落；env 变更需重启；取消 env 重启即回滚（测试：`tests/kernel/test_credential_derived_read_gate.py`） |
| 22 | 011 未清零就开启派生读开关 | 环外历史派生信封解不开：`UnknownKeyError`/凭据缺失、任务 env 失败；`dev` 环外本就不可解（需环内 `dev` 或 011 重封）。必须先 011 清零（MANIFEST+未登记扫描+停写确认）再逐台 canary 开启 |
| 23 | 用户 JWT 池非法 + 011 迁移环境 | mgmt 在任何环境启动失败、签发 fail-closed；011 脚本仍只读 env `JWT_SECRET`，与 `jwt` 池是否合规相互独立；`jwt` 池合规不代表 011 拿得到历史派生密钥（测试：`tests/kernel/test_user_jwt_pool_validation.py`、`tests/kernel/test_migration_011_unlisted_scan.py`） |
| 24 | 启动门禁覆盖范围（评审 #6） | 只有 mgmt（`main.py`/`grape_server.py`）跑启动门禁；runtime/event/insight 首次读写凭据或首次签发/验签才失败；**未经门禁的 worker/runtime 也拒绝材料复用/dev 公钥/非法环签发（`KeyringConfigError`），读侧保留有效项**；上线前逐进程核对 `security.json`/env 同一（本文件 §3.5 清单；`docs/security/key-rotation.md` §9） |
| 25 | 运行期把 `admin_jwt.secret_keys` / `ADMIN_JWT_SECRET` 配成与 `JWT_SECRET` 或 `jwt.secret_keys` 同值（含热加载撞值） | admin 签发路径抛 `RuntimeError` 拒绝，验签路径按无效密钥拒绝；材料快照变化后缓存失效，不粘旧结果；与 `admin_jwt_startup_error()` 同口径（测试：`tests/api/test_admin_jwt_separation.py::test_admin_pool_runtime_rejects_jwt_secret_reuse`、`test_admin_env_runtime_rejects_jwt_secret_reuse`、`test_admin_pool_runtime_rejects_jwt_pool_reuse_after_reload`、`test_admin_verify_rejects_pool_reusing_jwt_secret`） |
| 26 | 已加载 `security.json` 后被写坏 JSON 或删除 | 保留上次成功配置：`is_production()` 不降级、生产判据与密钥池不回退开发默认；管理端无独立密钥仍 fail-closed；限频 WARNING；文件恢复/重新出现后下一轮自动重载；需要清池应写合法空池配置，而非删文件（测试：`tests/kernel/test_security_hot_reload.py`） |
| 27 | 首次部署把 `security.json` 导入 DB 后删除文件 | `scripts/rotate_security_keys.py --import-db` 加密写入 `grape_t_security_keyring`，DB 仅密文；删文件后所有进程仍从 DB 读到同一配置；改 DB 行自动热更新；重复导入同内容幂等，不同内容默认拒绝需 `--force`（测试：`tests/kernel/test_security_db_source.py`） |
| 28 | DB 真源模式下自动/手动轮换 | 只更新 DB 密文，不创建 `.bak-key-rotation`/`.rotation.lock`/本地 `security.json`；leader 锁固定 `security-rotation:db`；prune 后旧 key 不再留在 DB 或备份（测试：`tests/kernel/test_security_db_source.py::test_rotation_writes_db_only_no_file_or_lock_or_backup`） |
| 29 | DB 密钥环密文损坏 / KEK 不匹配 / 无 DB 行 | 密文损坏/KEK 错误：`security_keyring_store.decode_config` 抛错/DB 状态 error，保留上次成功 DB 配置并告警，轮换拒绝继续；无 DB 行/DB 不可用：回退旧 `security.json` 文件逻辑（测试：`test_db_decrypt_failure_is_fail_closed_for_store`、`test_no_db_row_keeps_file_source_compatible`） |
| 30 | 011 大表 apply/rollback（`--batch-size`） | 单列主键表 apply 按主键定位更新（无主键回退值匹配）；`--rollback` 按 `row_pk` 主键恢复（旧备份表回退值匹配）；按站点流式扫描 + 每批备份/更新/提交，输出进度；备份表行数覆盖全部重封值/行，重跑幂等不新建备份表；dry-run 不保留全量 ready 内存；`--batch-size <=0` 返回 2（测试：`test_apply_batch_size_streams_backup_and_is_idempotent`、`test_apply_keyed_by_primary_key_backup_row_pk_and_duplicate_values`、`test_rollback_old_backup_without_row_pk_falls_back_and_bad_table_rejected`） |
| 31 | 部署/迁移前 `--preflight` 配置检查 | 只读输出 `checks/errors/warnings`：凭据环独立 kid、JWT 池、admin/llm 配置、历史派生 kid、JWT_SECRET 存在性、轮换模式/grace/pending/存储源；缺项返回 1；不写配置、不输出任何 secret（测试：`tests/kernel/test_security_db_source.py::test_cli_preflight_reports_missing_production_keys_without_secrets`） |
| 32 | PR 固定安全检查命令 | `scripts/check-security-pr.sh origin/dev`：import/lint 类静态门禁 + 架构/脱敏/OpenAPI/文档 + 安全核心 pytest；dev 基线 `check_async_blocking` 单独列为 BASELINE；实测核心 pytest 341 passed（2026-12-20，含 rebase 后远端评审修复用例与 admin whitelist 24 例约 27s） |
| 33 | 演练环境与顺序 | 先本地/SQLite 单测，再 **MySQL 测试环境**完整演练（预发用生产库备份恢复最真实），最后才允许生产停写窗口 `dry-run → apply → dry-run`；禁止现网试跑 `--apply`/`--force`；最少覆盖 MySQL 方言、DB 真源导入/轮换、KEK 不一致、备份表与容量（§3.1.1） |
| 34 | 性能与安全边界复核 | 稳态每进程每轮询周期一条 `grape_t_security_keyring` 单行查询、密文不变不重复解密；admin 验签只查命中 kid、签发池校验有材料快照缓存；已知边界：无缓存时 DB 解密失败回退旧文件、DB 空值行按 absent、DB 抖动时 TTL 刷新同步等待一次查询；上线前确认 KEK 一致并在预发演练观测 |
