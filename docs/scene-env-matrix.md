# 全部场景的环境变量需求（AI 逐技能核查）

> 生成时间：2026-12-04 ｜ 数据源：`devops_pipeline_scene`（17 个 active 场景）
> 方法：每个场景遍历全部节点技能 → 读取 SKILL.md → 模型逐条判定（强制 AI、无规则改写）→ 按场景聚合

## 结论

- 需要配置环境变量的场景：**4 / 17**
- 无需任何自定义配置的场景：**13**（变量全由平台注入或脚本内部生成）

## 1. 需要配置的场景

| 场景 | scene_id | 需要配置 | 作用域 | 来源技能 | 示例值 |
|---|---|---|---|---|---|
| Hello World 部署 | `custom-36b8d938` | `DEPLOY_PORT` | sre | DevBridge 隧道部署 | 8080 |
| Hello World 部署（副本） | `custom-8aa54abf` | `DEPLOY_PORT` | sre | DevBridge 隧道部署 | 8080 |
| IaC开发 | `custom-3a9f4d3d` | `HUAWEI_AK` | coding/issue/sre | IaC Issue 运营, IaC 代码实现, IaC 部署运维 | 20 位 AK 字符串 |
| IaC开发 | `custom-3a9f4d3d` | `HUAWEI_SK` | coding/issue/sre | IaC Issue 运营, IaC 代码实现, IaC 部署运维 | 按控制台/文档格式填写 |
| 通用Skill开发（标准API管理） | `custom-193e4b79` | `GITHUB_TOKEN` | sre | skill 发布 | ghp_ 开头的令牌字符串 |
| 通用Skill开发（标准API管理） | `custom-193e4b79` | `CLAWHUB_TOKEN` | sre | skill 发布 | 按控制台/文档格式填写 |

## 2. 不需要配置的场景

| 场景 | scene_id | 节点数 | 说明 |
|---|---|---|---|
| Grape Skill 开发流程 | `custom-5c5f5cfc` | 5 | 变量全部为平台注入 / 脚本内部 |
| Grape Skill 开发流程（副本） | `custom-144fd902` | 5 | 变量全部为平台注入 / 脚本内部 |
| 云原生开发 | `custom-7fe88806` | 5 | 变量全部为平台注入 / 脚本内部 |
| 云原生开发（副本） | `custom-0b514da7` | 5 | 变量全部为平台注入 / 脚本内部 |
| 插件开发流水线 | `custom-0676c6b0` | 5 | 变量全部为平台注入 / 脚本内部 |
| 通用开发 | `custom-0c296f8f` | 5 | 变量全部为平台注入 / 脚本内部 |
| 通用开发（副本 2） | `custom-befb2644` | 5 | 变量全部为平台注入 / 脚本内部 |
| 通用开发（副本 3） | `custom-1e4c5713` | 5 | 变量全部为平台注入 / 脚本内部 |
| 通用开发（副本 4） | `custom-9d9b7140` | 5 | 变量全部为平台注入 / 脚本内部 |
| 通用开发（副本 5） | `custom-026d7282` | 5 | 变量全部为平台注入 / 脚本内部 |
| 通用开发（副本 6） | `custom-81ad26a1` | 5 | 变量全部为平台注入 / 脚本内部 |
| 通用开发（副本 7） | `custom-2c580cce` | 5 | 变量全部为平台注入 / 脚本内部 |
| 通用开发（副本） | `custom-e68caefe` | 5 | 变量全部为平台注入 / 脚本内部 |

## 3. 技能维度明细（26 个被引用技能）

| 技能 ID | 技能 | 候选变量 | 判定需要用户填 |
|---|---|---|---|
| 8 | Issue 高级运营 | 9 | — |
| 24 | skill 发布 | 12 | GITHUB_TOKEN, CLAWHUB_TOKEN |
| 31 | Skill Issue 运营 | 10 | — |
| 32 | 通用REST API skill生成器 | 8 | — |
| 33 | 通用REST API skill功能验证 | 8 | — |
| 35 | IaC 需求分析 | 6 | — |
| 36 | IaC Issue 运营 | 9 | HUAWEI_AK, HUAWEI_SK |
| 38 | IaC 代码实现 | 9 | HUAWEI_AK, HUAWEI_SK |
| 39 | IaC 质量审查 | 9 | — |
| 40 | IaC 部署运维 | 8 | HUAWEI_AK, HUAWEI_SK |
| 44 | 开发者声音分析（CLI 版） | 13 | — |
| 45 | 代码实现（CLI 版） | 16 | — |
| 47 | Issue 高级运营（CLI 版） | 14 | — |
| 48 | PR 审查与工作流质量审查（CLI 版） | 16 | — |
| 56 | 云部署（CLI 版） | 20 | — |
| 58 | 开发者声音分析（严格版） | 9 | — |
| 59 | DevBridge 隧道部署 | 22 | DEPLOY_PORT |
| 60 | 开发者声音（VOD）分析与 Issue 审视（grape CLI） | 11 | — |
| 62 | Grape Skill 开发 · Issue 运营（含危险操作门控） | 12 | — |
| 64 | Grape Skill 生成器（grape-cli skill） | 14 | — |
| 65 | Grape Skill 合规检查器 | 12 | — |
| 66 | Grape Skill 上传注册 | 10 | — |
| 72 | 插件封装生成器 | 6 | — |
| 73 | 插件测试与契约校验 | 6 | — |
| 74 | 插件上架发布 | 8 | — |
| 76 | 333 | 0 | — |

## 4. 备注

- `76` 号技能（名称为 `333`）没有读到 SKILL.md 内容，未参与判定；若场景引用它需先补齐技能文件。
- 同一技能被多个场景引用时只判定一次，结果复用；判定口径为强制 AI（`GRAPE_CUSTOM_ENV_FORCE_AI=1`）。
- 凭据类（华为云/码道 AK/SK）是否算“需用户填”取决于技能原文：`deploy-cli` 要求去控制台配置 → 不计入；`iac-*` 要求写在场景自定义配置 → 计入。
- 结果会随技能内容变化失效（按 content_hash 缓存）；技能更新后重新跑一遍即可。
