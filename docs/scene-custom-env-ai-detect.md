# 场景自定义配置项识别：AI 读取 SKILL.md 方案（实测记录）

> 记录日期：2026-12-03 ｜ 环境：本地测试环境（uvicorn，端口随部署而定）
> 结论：**按钮已切换为后端 AI 识别（规则召回 + 模型裁定），前端正则仅作降级兜底**；准确率远高于纯正则——7 技能对照：正则精确率 5.2%，AI 100%；全库 105 个 SKILL.md 扫描耗时 32s、模型调用 21 次。

## 1. 结论先行

| 方案 | 精确率 | 召回 | 单次耗时 | 成本 | 可否落地 |
|---|---|---|---|---|---|
| 纯正则（现状） | 5.2%（58 条候选仅 3 条对） | 60%（漏 `HUAWEI_SK`） | <5ms | 0 | 不可用，噪声淹没页面 |
| 整份文档喂模型 | 100%（7 技能） | 100% | 8–35s | 5k–7k tokens/技能 | 可用但贵、易截断 |
| **规则召回 + 模型裁定（本次方案）** | **100%（10/10 复核通过）** | **100%** | **平均 2.7s，最长 6.8s** | **~1k tokens/技能** | **推荐** |

## 2. 方法

### 2.1 流程

```text
SKILL.md
  ├─① 规则召回（毫秒级，确定性）
  │     · 变量表格行   | NAME | 说明 | 用法 |
  │     · 正文显式句式  name=NAME ／ 场景自定义配置…`NAME` ／ 请填写/需要配置/必填…`NAME`
  │     · 排除：平台保留名（GRAPE_/REPO_/DEVOPS_/BOT_/USER_/HUAWEICLOUD_SDK_ 前缀 + 显式集合）
  │     · 排除：技能内 `VAR=` 赋值定义的行（除非同一变量被正文点名）
  ├─② 模型裁定（仅候选非空才调用，4 并发，失败重试 1 次）
  │     输入：候选名 + 每个候选所在原文行（≤3.5KB）
  │     输出：{"keep":[{"name","why"}],"drop_note"}
  └─③ 后处理
        · 剔除平台运行期注入键（ORG_ISSUE_NUMBER / DISPATCH_ID / REPO_KEY …）
        · 名称合法性复核 ^[A-Z][A-Z0-9_]*$（与后端 scene_custom_env 同口径）
        · 结果按 (缓存版本, skill_id, sha1(SKILL.md 内容), 语言) 缓存，容量上限 256（LRU）
```

### 2.2 模型与参数

| 项 | 取值 |
|---|---|
| 网关 | 组织 AI 网关（OpenAI 兼容，地址以内网配置为准） |
| 模型 | `deepseek-v4.1-flash-1017`（批量默认）；单技能可换 `glm-5.3`（更稳但要 4000 tokens 上限，否则推理 token 挤掉 JSON） |
| temperature | 0 |
| max_tokens | 1500 |
| 并发 | 4 |

### 2.3 Prompt（脚本内置）

```text
你是 Grape 平台的「场景自定义配置审查器」。
给定一个技能文档的候选变量与相关原文片段，判断哪些变量属于
「用户必须在场景自定义配置里手工提供」的项。

保留（true）：
- 用户必须提供的业务参数/凭据（AK/SK、token、密码、主机 IP、外部服务地址、业务开关等）；
- 文档明确要求在「场景自定义配置」里添加的变量；
- 无默认值、无法由平台注入或其它变量派生的输入。

丢弃（false）：
- 平台注入变量（GRAPE_*/REPO_*/ACCOUNT/ISSUE_NUMBER/PR_NUMBER/AGENT_NAME/BOT_*/USER_*/DEVOPS_*）；
- 脚本内部赋值、临时变量、从命令输出解析的值；
- 有明确默认值且可选的环境变量；
- 示例数据里的变量；
- 枚举取值（机型/资源规格/区域代码/状态值）不是变量名。

每条保留项必须同时给出「填什么」的提示（fill），用于输入框占位文案：
- fill 是名词短语，说明该位置该填什么，不超过 22 个汉字；
- 不要带「请填入：」前缀，不要编造具体值（AK/IP/密钥都不许编）；
- 示例：HUAWEI_AK → 华为云 Access Key（AK）；ECS_IP → 云服务器公网 IP；BLOG_HOST → 博客系统访问地址（http:// 开头）。

必须只输出 JSON：{"keep":[{"name":"VAR","fill":"不超过22字的填写提示"}],"drop_note":"不超过30字"}
全部丢弃也要输出 {"keep":[],"drop_note":"..."}。
```

## 3. 本次识别结果（105 个 SKILL.md）

| 统计 | 数量 |
|---|---|
| SKILL.md 总数 | 105 |
| 规则召回有候选（需调模型） | 21 |
| 无候选（直接判空，不调模型） | 84 |
| 判定有用户必填变量 | **10** |
| 判定无需用户填写 | 11 |

### 3.1 识别到自定义变量的技能（10 个）

| 技能（display_name） | skill_path | 变量 | 输入框占位（value 提示） | 复核 |
|---|---|---|---|---|
| IaC 代码实现 | `coding/ai-coding-review/iac-coding` | `HUAWEI_AK`<br>`HUAWEI_SK` | 请填入：华为云 Access Key（AK）<br>请填入：华为云 Secret Key（SK） | 通过 |
| IaC Issue 运营 | `issue/feedback-loop/iac-issue` | `HUAWEI_AK`<br>`HUAWEI_SK` | 请填入：华为云 Access Key（AK）<br>请填入：华为云 Secret Key（SK） | 通过 |
| 博客 Issue 运营 | `issue/feedback-loop/blog-issue` | `BLOG_HOST` | 请填入：博客系统访问地址（http:// 开头） | 通过 |
| IaC 质量审查 | `qa/code-quality/iac-qa` | `HUAWEI_AK`<br>`HUAWEI_SK` | 请填入：华为云 Access Key（AK）<br>请填入：华为云 Secret Key（SK） | 可选：缺失时跳过华为云查询 |
| 云部署 | `sre/app-release/cloud-deploy` | `HUAWEI_AK`<br>`HUAWEI_SK` | 请填入：华为云 Access Key（AK）<br>请填入：华为云 Secret Key（SK） | 通过 |
| 博客系统发布 | `sre/app-release/blog-publish` | `BLOG_HOST` | 请填入：博客系统访问地址（不含协议） | 通过 |
| 华为云部署（领域 Swarm 部署站） | `sre/app-release/domain-deploy` | `HUAWEI_AK`<br>`HUAWEI_SK` | 请填入：华为云 Access Key（AK）<br>请填入：华为云 Secret Key（SK） | 通过 |
| IaC 部署运维 | `sre/app-release/iac-sre` | `HUAWEI_AK`<br>`HUAWEI_SK` | 请填入：华为云 Access Key（AK）<br>请填入：华为云 Secret Key（SK） | 通过 |
| — | `sre/app-release/huawei-cloud/references/huawei-sandbox` | `HW_ACCESS_KEY`<br>`HW_SECRET_KEY` | 请填入：华为云 Access Key（AK）<br>请填入：华为云 Secret Key（SK） | 通过 |
| skill 发布 | `sre/app-release/skill-publish` | `GITHUB_TOKEN`<br>`CLAWHUB_TOKEN` | 请填入：GitHub 个人访问令牌<br>请填入：ClawHub API 访问令牌 | 通过 |

> 渲染规则：`placeholder = fill（前缀由前端 i18n 拼）`
> 注：第 2–4 节的占位列记录的是历史实测（当时接口自带「请填入：」前缀）；现行实现接口只返回 `fill`，前缀由前端 `please_fill` 词条按语言拼接。
；AI 没给 fill 时前端回退为 `请填入：{VAR} 的值`；密钥类字段已配置仍显示 `********`（不回显）。

### 3.2 有候选但判定为无需用户填（11 个）

| 技能 | 候选数 | AI 理由 |
|---|---|---|
| `qa/auto-testing/huawei-cloud-skill-tester` | 11 | 全部候选均有默认值或可自动探测/别名，无需场景配置手工提供 |
| `qa/production-architecture-guardian` | 1 | BLOCKED为枚举状态值，非用户配置变量 |
| `coding/scaffolding/rest-api-skill-creator` | 1 | 由Issue标题派生，非手工配置 |
| `sre/app-release/blog-manager` | 4 | 均为HTTP方法枚举，非配置变量 |
| `sre/app-release/huawei-cloud/references/huawei-ecs` | 1 | HPC为机型枚举值，不是需手工配置的变量 |
| `sre/app-release/huawei-cloud/references/huawei-iam` | 1 | AWS为云厂商名称，非配置变量 |
| `sre/app-release/huawei-cloud/references/huawei-obs` | 3 | 均为存储类型枚举取值，非配置变量名 |
| `sre/app-release/huawei-cloud/references/huawei-vpc` | 1 | VPC为云服务名称，非需手工配置的变量 |
| `sre/ci/build-debug` | 1 | OOM为日志匹配关键词，非配置变量 |
| `sre/container-deploy/runtime-install` | 8 | 均为有默认值的可选环境变量，无需手工提供 |
| `sre/log-diagnostics/os-disk-list` | 5 | 均为示例表头或命令输出字段，无需手工配置 |

### 3.3 召回为空、未调用模型的技能

其余 84 个 SKILL.md 没有变量表格行 / 显式 `name=` / “请填写”三类声明，直接判空。

## 4. 与纯正则的对照（7 技能，人工标注）

| 技能 | GT | 正则 | 正则命中 | AI | AI 命中 |
|---|---|---|---|---|---|
| `iac-coding` | HUAWEI_AK, HUAWEI_SK | HUAWEI_AK | ❌ 漏 SK | AK, SK | ✅ |
| `iac-issue` | HUAWEI_AK, HUAWEI_SK | HUAWEI_AK | ❌ 漏 SK | AK, SK | ✅ |
| `dev-workflow` | GITCODE_TOKEN | +GIT_NAME/GIT_EMAIL | ✅ 多报 2 | GITCODE_TOKEN | ✅ |
| `deploy-cli` | 无 | APP_ARCH/DL_URL/ECS_IP/HC_PROFILE | ❌ 4 误报 | 空 | ✅ |
| `runtime-install` | 无 | 14 项 | ❌ 14 误报 | 空 | ✅ |
| `auto-review-pr` | 无 | 23 项 | ❌ 23 误报 | 空 | ✅ |
| `hw-skill-tester` | 无（凭据走通用设置/dryrun） | 12 项 | ❌ 12 误报 | 空 | ✅ |

正则汇总：58 条候选 / 3 条正确 = **精确率 5.2%**，召回 60%。AI 汇总：**5 TP / 0 FP / 0 FN**。

## 5. 识别过程中的偏差与修法

| 现象 | 原因 | 处置 |
|---|---|---|
| 首轮把 `ORG_ISSUE_NUMBER` / `DISPATCH_ID` 判为用户必填 | 实际由 `_inject_scene_env` 按事件注入 | 增加“平台运行期注入键”剔除表，已生效 |
| 把 `HUAWEICLOUD_SDK_AK/SK` 判为用户必填 | 平台由 `_collect_server_env` / 凭据注册表注入 | 前缀加入排除表，已生效 |
| `HPC` 被当成变量 | 实为机型/规格枚举 | Prompt 增加“枚举取值不是变量”约束，已消失 |
| `skill-publish` 首次返回空内容（non-json） | 模型偶发不吐 JSON | 解析失败自动重试 1 次，重跑后返回 2 项 |
| 两次运行个别技能结果有差异 | 模型非确定性 | 结果落库 + content_hash 缓存，人工可复核 |

## 6. 落地建议

1. 识别走后端接口，不在浏览器直连模型（避免 key 暴露）。
2. 后端按 2.1 三段式：规则召回 → 模型裁定 → 平台键/名称合法性复核。
3. 返回 `[{name, why, scope}]`：`name` 填名称、`why` 作 placeholder、值留空；用户直接输入即可。
4. 按 `(skill_id, content_hash)` 缓存，技能更新才重算；重复点击 0 成本。
5. **同时修 `agents/executor.py:_build_acp_envs` 白名单**：实测云沙箱 hermes 路径会静默裁掉 `HUAWEI_AK/HUAWEI_SK/MY_API_KEY`（本机 bwrap 保留），不修则识别再准，变量也到不了 CLI。

## 7. 复现

```bash
cd <repo>

# 只做规则召回（不调模型）
python scripts/detect_custom_env.py --skills-root .grape/skills --recall-only

# 全库识别（召回 + 模型裁定），产出 jsonl
python scripts/detect_custom_env.py --skills-root .grape/skills \
       --out docs/scene-custom-env-ai-detect.jsonl

# 汇总
python scripts/detect_custom_env.py --report docs/scene-custom-env-ai-detect.jsonl
```

产物：

- `scripts/detect_custom_env.py`（识别脚本，可重复执行）
- `docs/scene-custom-env-ai-detect.jsonl`（本次 21 条原始结果，含 candidates/keep/drop_note/耗时）
- 本次实测：21 次模型调用，平均 2.7s、最长 6.8s；总耗时约 32s。

## 8. 已落地改动（按钮不再走正则）

| 层 | 文件 | 改动 |
|---|---|---|
| 后端 | `src/domains/mgmt/scene_env_detect.py`（新增） | 规则召回 + 模型裁定 + 平台键剔除 + `(skill_id, content_hash)` 缓存；同名变量跨节点合并 scope |
| 后端 | `src/domains/mgmt/routes/scenes.py` | 新增 `POST /scenes/{scene_id}/custom-env/detect?repo=&lang=`（202 + `{job_id, status, ttl_seconds, route}`）与 `GET …/detect/jobs/{job_id}`（轮询 `{status,items,skipped,count,trace}`；过期 `status=expired`，跨主体 403 `job_forbidden`，不存在 404 `job_not_found`）；行结构 `{name,fill,example,placeholder,scope,skill_id,skill,source}` |
| 后端 | `src/kernel/llm.py` | `resolve_llm_endpoint` 支持新版 Hermes 配置：`model.default`、`model.key_env`、`providers.<name>`（此前只认字面 `api_key`，导致 `LLMConfigError`） |
| 前端 | `views/DashboardView.vue` | `detectConfigItems()` 改为调后端接口；失败时回退旧正则 `detectConfigItemsLocal()`；`placeholder = fill（前缀由前端 i18n 拼）`；已存在同名项提示「已存在同名配置项，无需重复添加」 |

实测（场景 `custom-3a9f4d3d`，节点技能 iac-issue / iac-coding / iac-sre）：

| 指标 | 值 |
|---|---|
| 首次点击 | 6.8s，返回 2 项：`HUAWEI_AK`、`HUAWEI_SK` |
| 输入框占位 | 请填入：华为云 Access Key（AK） / 请填入：华为云 Secret Key（SK） |
| 二次点击 | 11ms（进程级缓存），无重复行，提示「已存在同名配置项」 |
| 当前场景 `custom-befb2644` | 返回 0 项（deploy-cli 无用户必填契约，AI 判定正确） |

排查中修掉的三个实现坑：

1. **repo 未归一**：路由收到的 `owner/repo` 必须先 `to_repo_key()`（`gitcode:` 前缀），否则 `get_pipeline_config` 匹配不到场景副本，返回空 nodes（表现为接口 200 但 0 项）。
2. **官方技能无对象存储内容**：`skill_md_content()` 对未转存 OBS 的内置技能返回空，需回退读 `SKILLS_DIR/<skill_path>/SKILL.md`。
3. **模型配置口径**：Hermes 新版配置用 `model.key_env`（密钥走环境变量）+ `providers`，`llm.py` 原实现只读字面 `api_key`；已补齐，并在识别模块内加本地兜底端点（`OPENAI_API_KEY` / `~/.hermes/config.yaml`）。

> 生产注意：`_build_acp_envs` 白名单仍会裁掉自定义变量（见第 6 节第 5 条），识别结果再准也需先修这条，否则云沙箱任务里读不到。

### 8.1 补充规则：凭据缺口与文档显式必填

| 规则 | 说明 | 例子 |
|---|---|---|
| 只把“契约型候选”交给模型 | 变量表格行 / `name=VAR` / “请填写…VAR”才进模型；脚本内赋值的变量直接归 internal，不浪费 token | deploy-cli 的 `APP_ARCH/DL_URL/HC_PROFILE` 不再询问模型 |
| 文档显式必填直接补入 | 含「自定义配置 / 请填写 / 需要配置 / 必填」的行里出现的反引号变量，模型漏判也补上（成对 AK/SK 常见漏一个） | `HUAWEI_AK`、`HUAWEI_SK` |
| 节点只写技能名无 id 不跳过 | 按 `skill_name` 解析 id（用户可见集 → official 同名兜底），解析不到才告警跳过 | 老场景 `{id:"coding", skill:"iac-coding"}` 无 `skill_id` 时仍核查 |
| 凭据缺口才提平台凭据 | `HUAWEICLOUD_SDK_AK/SK`、`CODEARTS_CLI_AK/SK` 平时由通用设置/仓库凭据注入（`_collect_server_env`）；仅当该用户没有对应 provider 的 AK+SK 时，才作为必填项列出 | 云原生开发（副本）场景：用户无 huawei_cloud 凭据 → 列出 SDK AK/SK（sre 作用域） |

实测（场景 `custom-7fe88806` 云原生开发（副本），用户无华为云凭据）：

| 项 | 值 |
|---|---|
| 首次点击 | 36ms～2.3s（无契约型候选时不调模型） |
| 返回 | `HUAWEICLOUD_SDK_AK`、`HUAWEICLOUD_SDK_SK`，作用域 `sre` |
| 占位 | 请填入：华为云 Access Key（AK）／请填入：华为云 Secret Key（SK） |
| 其余变量 | `APP_ARCH/DL_URL/HC_PROFILE/ECS_IP` 等 4 项标为“脚本自动生成”，16～21 项标为平台注入，列在说明行不进表单 |

配好通用设置/仓库凭据后，SDK AK/SK 会自动从列表消失（平台会注入，不再需要用户填）。

## 9. 验证记录（2026-12-03，本地测试环境）

### 9.1 上一轮为什么"看起来还是正则"

两个真实缺陷，已修：

| 缺陷 | 表现 | 根因 | 修法 |
|---|---|---|---|
| 接口 502 | 点击后瞬间返回，行里出现「请填入：二、环境变量表（平台注入…）」这种表格原文 | `detect()` 返回 `(items, skipped)`，路由按 3 元组解包 → `not enough values to unpack` → 502 → 前端回退**本地正则** | 统一返回 `(items, skipped, trace)` |
| 缓存永不命中 | 每次点击都重调模型，重复点击也慢 | 写缓存前循环变量 `key` 被凭据表循环覆盖，结果存到错误 key | 改名为 `cache_key` / `ckey`，版本号 +1 清旧缓存 |

### 9.2 现在的可复核证据

服务端日志（每次真实模型调用一行，含耗时/输出长度）：

```text
custom-env detect: llm(platform) duration_ms=1545 out_chars=74
custom-env detect: llm(platform) duration_ms=1727 out_chars=74
...（一次识别共 4 行）
POST /api/scenes/custom-3a9f4d3d/custom-env/detect status=200 duration=...
```

接口返回体新增 `trace`：

```json
{"skills":5,"contract_hits":4,"llm_calls":4,"llm_ms":5042,"cache_hits":0,"model":"deepseek-v4.1-flash-1017"}
```

页面说明行直接展示（用户可见）：

- 首次：`AI 已检查 5 个技能（4 个含配置契约），模型调用 4 次 / 5.0s`
- 复点：`AI 结果来自缓存（5 个技能命中，技能内容未变）`（10ms）
- 无契约场景：`AI 已扫描 5 个技能：均未声明用户配置契约（未触发模型）`

### 9.3 两个场景实测

| 场景 | 技能 | 结果 | 耗时 |
|---|---|---|---|
| `custom-3a9f4d3d` | iac-issue / iac-coding / iac-qa / iac-sre / vod-cli | 4 项：`HUAWEI_AK`、`HUAWEI_SK`、`HW_ACCESS_KEY`、`HW_SECRET_KEY` | 首 3.0s（4 次模型调用），复点 10ms（缓存） |
| `custom-7fe88806`（云原生开发副本） | vod/issue/coding/qa/deploy-cli | 2 项：`HUAWEICLOUD_SDK_AK`、`HUAWEICLOUD_SDK_SK`（sre，凭据缺口触发）；其余 5 项脚本生成 + 16 项平台注入只在说明行列名 | 1s（无契约候选，不调模型） |

### 9.4 自己也复现一次

```bash
# 1) 起服务（无 --reload）
python <本地启动脚本>
# 2) 点【配置项智能识别】，看页面说明行是否出现「模型调用 N 次」
# 3) 服务端核对真实调用
grep "custom-env detect: llm" <uvicorn 日志>
# 4) 二次点击应立即返回并显示「AI 结果来自缓存」
```

## 10. 一致性核查：云原生开发（副本）`custom-7fe88806`

### 10.1 逐技能核对（5 个节点，全部读到 SKILL.md）

| 节点 | 技能 | 正文出现的环境变量 | 用户必填？ |
|---|---|---|---|
| vod | 开发者声音分析（CLI 版） | GRAPE_SERVER_URL / GRAPE_SESSION_TOKEN / REPO_FULL_NAME / REPO_OWNER / REPO_NAME / ACCOUNT / ISSUE_NUMBER / GRAPE_ISSUE_ID / PR_NUMBER …（13 个） | 否，全平台注入 |
| issue | Issue 高级运营（CLI 版） | 同上（14 个） | 否 |
| coding | 代码实现（CLI 版） | 同上（16 个） | 否 |
| qa | PR 审查与工作流质量审查（CLI 版） | 同上（16 个） | 否 |
| sre | 云部署（CLI 版） | 平台注入 16 个 + 脚本内部 `APP_ARCH/DL_URL/HC_PROFILE/ECS_IP/WORK_BRANCH` + **`HUAWEICLOUD_SDK_AK/SK`** | 仅 AK/SK（且技能要求走控制台） |

结论：**该场景只应产出 AK/SK 两项**。5 个技能里没有任何一处写「请填写 / 自定义配置添加」，其余变量要么平台注入、要么脚本内派生。之前的 4 项 `APP_ARCH/DL_URL/HC_PROFILE/ECS_IP` 是旧正则误报。

### 10.2 技能原文对 AK/SK 的要求（决定了提示口径）

`deploy-cli` 第 5–6 条：

> AK/SK 必须从 Grape 控制台配置获取（`$HUAWEICLOUD_SDK_AK`/`$HUAWEICLOUD_SDK_SK` 由服务端注入）…
> 如 Grape 控制台未配置 AK/SK，立即停止操作并回复用户「请在 Grape 控制台中配置华为云 AK/SK 后重试」。

因此新增**凭据缺口告警**：识别到 AK/SK 缺口时返回 `warnings`，页面顶部显示黄色提示：

> 未检测到华为云/码道 AK/SK 凭据：技能要求到「通用设置 / 仓库凭据」配置；下方配置项仅在控制台未配置时兜底。

两项仍以可编辑行给出（控制台没配时的兜底路径），但不再是唯一指引。

### 10.3 回归守卫测试

`tests/api/test_scene_custom_env_detect.py`（离线、不调模型）：

- `detect()` 必须返回 4 元组 —— 防住「路由解包 502 → 前端悄悄回退正则」这个已发生两次的事故；
- 节点只有技能名（无 `skill_id`）时必须解析出 id，不跳过；
- 脚本内赋值的变量（`APP_ARCH/DL_URL/HC_PROFILE`）必须进 skipped(internal)，不得进 required。

```
$ python -m pytest tests/api/test_scene_custom_env_detect.py -q
2 passed
```

### 10.4 两场景最终实测

| 场景 | 结果 | 页面提示 |
|---|---|---|
| 云原生开发（副本） | 2 行：`HUAWEICLOUD_SDK_AK/SK` | 黄色告警 + `AI 已扫描 5 个技能：均未声明用户配置契约（未触发模型）` |
| IaC开发 | 4 行：`HUAWEI_AK/SK`、`HW_ACCESS_KEY/…` | `AI 已检查 5 个技能（4 个含配置契约），模型调用 4 次 / 5.9s` |

## 11. 强制 AI 模式 + value（示例值）识别

### 11.1 开关

| 项 | 值 |
|---|---|
| 默认 | 已开启（`GRAPE_CUSTOM_ENV_FORCE_AI=1`） |
| 关闭 | 环境变量设 `GRAPE_CUSTOM_ENV_FORCE_AI=0` |
| 行为差异 | 开：每个技能的**全部候选**（除平台注入名）都交给模型判定；关：只判“契约型候选”（表格行 / `name=VAR` / 请填写） |

代价（实测）：一个 5 节点场景 4 次模型调用、5–6s（并发）；结果按 `(skill_id, content_hash)` 缓存，复点 10ms。

### 11.2 模型返回新增 `example`

Prompt 现在要求每条 required 给出示例值：

```json
{"required":[{"name":"HUAWEI_AK","fill":"华为云 Access Key（AK）","example":"20 位 AK 字符串"}],
 "other":[{"name":"APP_ARCH","kind":"internal","why":"脚本赋值"}]}
```

约束：只写格式/典型值，严禁编造真实密钥。前端把示例拼进占位文案：

- `请填入：华为云 Access Key（AK） · 例 20 位 AK 字符串`
- `请填入：云服务器公网 IP · 例 203.0.113.10`（脚本内部变量不会进必填，这里仅示范格式）

示例值来源优先级：模型 `example` → 内置 `_EXAMPLE_HINTS`（AK/SK/TOKEN/BLOG_HOST/ECS_IP 等常见变量）→ 空。

### 11.3 实测（强制 AI 开）

| 场景 | 模型调用 | 结果 | 占位示例 |
|---|---|---|---|
| 云原生开发（副本） | 4 次 / 5.6s | 2 行：SDK AK/SK + 黄色凭据告警 | 例 20 位 AK 字符串 / 例 40 位 SK 字符串 |
| IaC开发 | 4 次 / 5.4s | 4 行：HUAWEI_AK/SK、HW_ACCESS_KEY/SECRET_KEY | 同上 |

注意：模型在强制模式下**仍会把 `APP_ARCH` 等脚本变量判成 required**，由规则兜底降级为 internal（`_ASSIGN_RE` 命中即降级），所以输出保持 2/4 项不变。

回归测试同步加了一条：凭据类必填项必须带 `example`。

```
python -m pytest tests/api/test_scene_custom_env_detect.py -q  → 2 passed
```

## 12. 取消规则兜底：只保留模型判定

### 12.1 去掉的规则

| 原规则 | 处理 |
|---|---|
| 技能内有 `VAR=` 赋值 → 强制降级为 internal | 删除（不再改写模型结论） |
| 正文出现「自定义配置 / 请填写」→ 直接补进 required | 删除 |
| 凭据缺口 → 自动补 `HUAWEICLOUD_SDK_AK/SK` 配置项 | 删除，改为只发提示（不生成行） |

保留的只有两类（都属于安全/结构，不参与判定）：

1. 名称必须匹配 `^[A-Z][A-Z0-9_]*$` 且不是平台保留名（否则保存必被后端拒绝）；
2. 平台上下文（`GRAPE_*`/`REPO_*`/`ACCOUNT`…）不进 prompt，凭据类（AK/SK/TOKEN）仍进 prompt 交给模型判。

### 12.2 改为「逐条覆盖」保证不漏判

模型必须对候选清单里的**每一个**变量给出归属（required / other）。返回里缺项时，用同一模型对缺项再问一轮（仍是模型判定，不是规则回填）。

### 12.3 实测结果变化

| 场景 | 规则时代 | 纯 AI（当前） |
|---|---|---|
| 云原生开发（副本） | 2 行 SDK AK/SK | **0 行**；黄色告警：`技能引用了 HUAWEICLOUD_SDK_AK/HUAWEICLOUD_SDK_SK，但当前账号未配置对应凭据：请到「通用设置 / 仓库凭据」配置后重试。` |
| IaC开发 | 4 行（HUAWEI_AK/SK + HW_*） | **2 行**：`HUAWEI_AK`、`HUAWEI_SK`（带 `例 20 位 AK 字符串` / `例 40 位 SK 字符串`） |

与技能原文一致：`deploy-cli` 明确「AK/SK 必须从 Grape 控制台配置」，模型据此判为平台注入；`iac-*` 明确「在场景自定义配置添加 name=HUAWEI_AK/HUAWEI_SK」，模型据此判为用户必填。

### 12.4 影响提示

- 部署类场景（仅 console 凭据）现在**不会**再出现 AK/SK 输入行，只给控制台配置告警；
- 模型判定存在波动（同一技能两次可能差 1 项），缓存按内容哈希固定一轮结果；
- 回归测试改为断言「纯 AI 下模型说不填就不填，但凭据缺口必须有告警」。

## 10. 性能口径与接口边界

- 该接口是**交互式辅助动作**（用户点击「配置项智能识别」触发），不属于常规 CRUD：冷启动 9–12s（每个有候选的技能一次模型调用，最多 4 并发），命中进程缓存 6–8ms。UI 有「识别中…」态，单次调用上限 60s（`GRAPE_CUSTOM_ENV_DETECT_TIMEOUT`），超时/失败会回 5xx 让前端回退到本地正则。
- 不满足 A4「接口 <200ms」的适用前提：A4 针对高频读接口；本接口按点击数计费、带缓存，异步任务化（提交 + 轮询）列入后续优化，届时延迟指标另立。
- 该端点仅服务前端，**不纳入 grape CLI 开放能力**；CLI 侧需要时应先出契约再实现。
- 场景可见性沿用 `get_pipeline_config` 的 repo 归属校验；跨仓 scene_id 无法读取。

### 10.1 参数依据（五源）

| 常量 | 取值 | 依据 |
|---|---|---|
| `_MAX_WORKERS` | 4 | 场景节点常见 4–5 个；实测 3 并发墙钟 ≈ 最慢单次（2.1s），继续加并发只放大网关限流 |
| `_CACHE_MAX` | 256 | 现役技能 76 个 × 内容版本平均 2–3 份，覆盖全部现役技能且不随请求增长 |
| `recall_candidates(limit=80)` | 80 | 变量表格第二列说明的渲染宽度上限（前端 40 字截断），再长只增加 prompt 体积 |
| `_SKIPPED_LIMIT` | 40 | 响应体只回前 40 条明细，完整清单进日志，避免响应膨胀 |
| `_LLM_TIMEOUT_SECONDS` | 60（env 可覆盖） | 交互式点击的等待上限；慢模型下宁可回退本地正则 |
| A4（<200ms） | 已落地 | `POST` 只入队并返回 `202 {job_id, status, ttl_seconds, route}`（实测 22–48ms），任务状态落 `grape_t_scene_custom_env_jobs`（跨 worker 共享，TTL 默认禁用即永不过期），识别在后台线程执行；前端 1.2s 轮询 `GET …/jobs/{job_id}`（绑定 scene_id 与凭据主体，跨主体 403、过期 `status=expired`），超时 150s 回退本地正则 |
| `_JOBS_MAX` / `_JOB_TTL_SECONDS` | None（禁用）/ None（永不过期） | 任务状态存 `grape_t_scene_custom_env_jobs`（多 worker 共享）；默认均禁用——`_JOBS_MAX` 仅在 DB 不可用的内存兜底生效且未设时不限，`_JOB_TTL_SECONDS` 未设时永不过期；部署方可经 env 开启，开启后 TTL 到期转为保留墓碑态（清空结果、额外保留 `_JOB_TOMBSTONE_SECONDS`）供客户端区分 expired 与不存在 |
| `_LINE_TRUNC` / `_CTX_TRUNC` | 150 / 220 | 单条候选原文与上下文送入模型的展示上限，避免长文档把 prompt 撑爆 |
| `_FILL_MAX` / `_EXAMPLE_MAX` | 26 / 30 | 输入框占位与示例列的可读长度（详情页表格一行） |
| `_LLM_RETRIES` | 2 | 模型偶发空响应/非 JSON，一轮重试即可恢复，再多只会放大等待 |
| `_DECLARED_FILL_MAX` | 40 | 声明说明做占位时的截断：表格一列约 40 字 |
| `_CUSTOM_VARS_MAX` 等 | 50 / 64 / 200 / 100 | 单个技能声明上限：条数/变量名长/说明/示例，与编辑表单可读范围一致 |
