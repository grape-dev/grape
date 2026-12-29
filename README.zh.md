<div align="center">

  <h1><a href="https://www.grapedev.cn/" target="_blank" rel="noopener noreferrer"><picture><source media="(prefers-color-scheme: dark)" srcset="assets/grape-wordmark-dark.png"><img src="assets/grape-wordmark-light.png" alt="Grape" height="56"></picture></a></h1>

  <p>
    <strong>AI Native DevOps —— 将任意 Git 项目一键变为 AI 自主驱动的开发工作流</strong>
    <br>
    人只管需求与 Review，其余交给 Agent
  </p>
  <p>
    <a href="README.md">English</a> / 中文
  </p>
  <p>
    <a href="https://www.grapedev.cn/">▶ 立即体验</a> ·
    <a href="#五快速开始">快速开始</a> ·
    <a href="docs/README.md">文档导航</a> ·
    <a href="https://github.com/grape-dev/grape/issues">Issues</a> ·
    <a href="https://github.com/grape-dev/grape/%62lob/main/CONTRIBUTING.zh.md">参与贡献</a>
  </p>
  <p>
    <a href="https://github.com/grape-dev/grape/%62lob/main/LICENSE"><img src="https://img.shields.io/github/license/grape-dev/grape?color=blue&style=flat-square" alt="License: MIT"></a>
    <a href="https://github.com/grape-dev/grape/tags"><img src="https://img.shields.io/github/v/tag/grape-dev/grape?label=latest%20tag&labelColor=black&style=flat-square" alt="latest tag"></a>
    <a href="https://github.com/grape-dev/grape/issues"><img src="https://img.shields.io/github/issues/grape-dev/grape?style=flat-square" alt="Issues"></a>
    <a href="https://github.com/grape-dev/grape/commits/main"><img src="https://img.shields.io/github/last-commit/grape-dev/grape?style=flat-square" alt="Last commit"></a>
    <a href="https://github.com/grape-dev/grape/graphs/contributors"><img src="https://img.shields.io/github/contributors/grape-dev/grape?color=c4f042&labelColor=black&style=flat-square" alt="contributors"></a>
  </p>

  <p>
    <a href="https://devstation.developer.huaweicloud.com/aidevspace?utm_source=grape&amp;dc=XM49SsRAGMbxq4SnzsJ-JbszrYXsAcRCtniTvNmNzLwzzCQpDAO2Wglews4LeJ14DsmWlg_84flNELIMjd-3z_nnNbsP5Dl75OrhhBz1EHtnuxfqOycRegJ1DY_RU83Lqq8kwgYaDY9snOeAHI2z1MmpgQYdy3VRHNv1dlvsd2VBu_1OHeigik2pSsXIYWiQ-gr9NMG70ENvlFIqnXMIc3PnpO2ChW7JRM4Re_bxFhuqbs_zx_f8_vUf7qwlWQTPrlqxjCtLQhcO2eCzy5IinVNKfwEAAP__&amp;dc_sign=98a24c0b6c5eb94b5e6d06d6847a150a5137930190d2e21dd0e9f8ed660286f0"><img src="assets/deploy-on-ai-devspace.png" alt="Deploy on AI DevSpace" height="30"></a>
    <a href="https://railway.com/deploy/grape-ai-native-devops"><img src="https://railway.com/button.svg" alt="Deploy on Railway" height="30"></a>
  </p>

  <p>
    <a href="https://www.grapedev.cn/community.html?cat=join" title="加入社区群"><img src="assets/community/feishu.svg" width="18" height="18" alt="飞书">&nbsp;飞书</a> ·
    <a href="https://www.grapedev.cn/community.html?cat=join" title="加入社区群"><img src="assets/community/wechat.svg" width="18" height="18" alt="微信">&nbsp;微信</a>
  </p>
</div>

---

## 一、Grape 是什么

Grape 把任意 Git 项目变成一支 AI 自主开发团队：需求、实现、审查、部署由多个 Agent 在同一条链上接力完成，人只写需求和做 Review。

**一句话：把你的 Git 项目变成 AI 驱动的自主开发团队。**

<p align="center">
  <img src="assets/screenshots/pipeline.png" alt="Grape Pipeline 看板：VOD → Issue → Coding → QA 四段流水线（均已完成），下方为 Issue / PR 任务表，含耗时、Agent、阶段、场景、负责人">
</p>

> **三条设计原则**
>
> - **仓是事实来源** —— 需求、决策、评审证据、交付记录都落在仓上，人员变动也不断档
> - **AI 是流程参与者** —— Agent 有角色、有上下文、有产物，彼此经 A2A 交接，人在关键节点放行
> - **经验是资产** —— 每跑一次任务，经验、决策与问答即沉淀，并被后续任务按相关性召回

## 二、Grape 能做什么

| 能力 | 具体结果 |
| --- | --- |
| **五段 Agent 流水线** | VOD 收集声音建单 → Issue 分类指派 → Coding 编码提 PR → QA 审查与安全扫描 → SRE 构建部署运维；Chat Agent 随时问答。事件进来即自动贯穿全流程。 |
| **一键托管任意 Git 项目** | 选模板或喂现有仓库 → 自动套用「Agent × Skill」场景 → 异步首次引导（分析项目、建体验部署与探索 Issue）→ 此后每个 Issue / PR 自动处理。 |
| **Skills 技能库** | 15+ 官方技能覆盖全流程（声音收集、Issue 管理、代码实现、PR 审查、构建部署运维、通知、托管引导），支持官方 / 仓库级 / 个人级三态自定义。 |
| **多租户与可审计** | GitHub / GitCode OAuth 动态建号、登录白名单、凭据按用户隔离；每次 Agent 执行留痕（日志 / 耗时 / 结论），Pipeline 可追踪。 |
| **引擎可插拔** | opencode / codearts 等多后端切换，按 online-healthy-installed 选型。 |

## 三、解决的问题

传统 DevOps 中，从需求到发布的大量工作依赖人工：Issue 要手动分诊打标签、代码要开发自己写、PR 要人肉 Review、构建部署要手动触发。项目越多，人力成本越高。

Grape 的目标是将这些环节**全部 AI 化**，让开发者从执行者变为决策者——只需定义方向、Review 结果。

| 环节 | 传统工作流 | Grape AI Native 工作流 |
|------|-----------|----------------------|
| Issue 处理 | 人工分诊、标签、指派 | VOD / Issue Agent 自动分类、分派 |
| 代码实现 | 开发者手动编码 | Coding Agent 自动实现 + 提交 PR |
| 代码审查 | 人工 Review | QA Agent 自动审查 + 安全扫描 |
| 构建部署 | 手动 / CI 触发 | SRE Agent 自动构建、部署、运维 |
| 需求收集 | 人工汇总反馈 | VOD Agent 收集开发者声音、聚类提炼 |

## 四、提效实测

### 1. 组织效能 —— 单位时间产出提升

组织日均 Agent 任务由 901 增至 3,072（3.4×）；人均日均 9.4 → 39.4（4.2×）；需求入口 98 → 733 条/日（7.5×）。三项指标均按日归一，反映产出节奏变化，而非统计窗口差异。

<p align="center">
  <img src="assets/metrics/zh/org.svg" alt="组织效能：组织日均 Agent 任务 901 → 3,072（3.4×）；每活跃人每日 9.4 → 39.4（4.2×）；新增需求 98 → 733 条/日（7.5×）">
</p>

### 2. 持续加速 —— 产能与质量同步

月度日均 Agent 任务 171 → 200 → 901 → 3,072，最近一个统计周期环比提升 3.4×；同期任务失败率由 9.1% 降至 8.0%，产能提升未伴随质量下降。

<p align="center">
  <img src="assets/metrics/zh/speedup.svg" alt="月度日均 Agent 任务 171 → 200 → 901 → 3,072；同期任务失败率 9.1% → 8.0%">
</p>

### 3. 效能来源 —— VOD 澄清与 QA 验证

Agent 任务的 59% 集中于流水线两端：VOD 将模糊需求收敛为可执行任务（≤3 轮）后经 A2A 交办；QA 验证通过方可合入 PR（8,386 条测试用例，任务完成率 90.3%）。编码环节仅占 12%，表明瓶颈不在代码生产，而在于两端工作是否交由 Agent 承接。

<p align="center">
  <img src="assets/metrics/zh/gate.svg" alt="Agent 任务构成：qa 验证 16,545（33%）、vod 需求澄清 13,019（26%）、issue 11,073、coding 编码 6,217（12%）、sre 2,918；VOD 与 QA 合计 59%">
</p>

## 五、快速开始

两种装法，任选其一 —— 交给 Agent，还是自己动手。

### ① 让 Agent 装（推荐）

把下面这段话发给你的 AI Agent，由它完成安装与启动：

**GitHub**

```text
按 https://github.com/grape-dev/grape/blob/main/SETUP.AGENT.md 里的步骤为我安装 Grape 平台并启动
```

**GitCode**

```text
按 https://gitcode.com/grape-dev/grape/blob/main/SETUP.AGENT.md 里的步骤为我安装 Grape 平台并启动
```

执行引擎与模型配置、托管首个仓库、环境自检、上线部署等其余事项，见 **[SETUP.AGENT.md](SETUP.AGENT.md)**。

### ② 本地启动

准备好 Git、Python ≥ 3.10 和自带 npm 的 Node.js（推荐 22.12 或更高版本，也支持 20.19 至 20.x）。

**首次下载**时，在终端或 Windows PowerShell 中任选一个仓库克隆。已下载源码可直接进入项目根目录。

```bash
git clone https://gitcode.com/grape-dev/grape.git
cd grape
```

也可以将仓库地址换成 [GitHub](https://github.com/grape-dev/grape.git)。

**启动服务**时，Windows 用户可直接双击 `start.bat`，或在项目根目录运行以下命令。

| 环境 | 前台启动 |
| --- | --- |
| Windows PowerShell | `python quickstart.py --foreground` |
| macOS / Linux | `python3 quickstart.py --foreground` |

首次启动会创建 `.venv`、安装依赖并构建前端。服务就绪后打开 **[http://localhost:3000](http://localhost:3000)**。按 `Ctrl+C` 停止服务。后续启动会复用已有构建，前端源码更新或登录页资源缺失时自动重建。

<details>
<summary>启动选项与白屏排查</summary>

- **仅检查环境**：运行 `python quickstart.py --check`，不会安装依赖。
- **后台运行**：去掉 `--foreground`，启动日志在 `logs/start.log`。
- **Python 依赖下载慢**：加上 `--mirror` 使用阿里云 PyPI 镜像（`mirrors.aliyun.com`）。
- **页面空白**：先检查 [服务健康状态](http://localhost:3000/api/health)。如果服务正常，但[登录脚本](http://localhost:3000/static-vue/viewjs/login-view.js)返回 HTML，停止旧服务，用上面的启动命令重新启动，再强制刷新页面。

</details>

首次登录和部署配置见 [人工安装指南](SETUP.HUMAN.zh.md)。上线前请核对[自检清单](docs/0-to-1-checklist.md)。

### 装完必做两步（自建部署）

| 步骤 | 不做的后果 | 怎么做 |
| --- | --- | --- |
| **配置 OAuth 应用凭据** | GitCode / GitHub 登录返回 400（`not_configured`），登录按钮灰 | `configs/oauth-providers.json` 填两个 provider 的 `client_id` / `client_secret`，回调须为 `https://<域名>/api/auth/callback/{gitcode,github}` |
| **配置对外可访问基址** | 回退 `localhost:3000`，OAuth 回调无法回访，登录与托管不可用 | `configs/server-config.json` 的 `server_base_url` 与 `webhook_url` 改成对外地址 |

### 生产部署前的安全配置

生产判据（`configs/security.json` 的 `env=production`、`GRAPE_HOST_ENV=production`，或目标库名/DSN 含 `prod` 段）命中后，上线前还要配好：

- `jwt.secret_keys` + `jwt.kid_current`（生产判据下必填，`configs/security.json`）：用户面签名密钥轮换池（`kid:secret,...`，每个 secret ≥32 字符、`kid_current` 命中、不能只写 `kid_current` 无池）；**池配置非法时 mgmt 在任意环境启动门禁拒绝、用户 token 签发 fail-closed**（不回退 `JWT_SECRET`/随机）；**生产判据含 `env=production` 与 DB/主机 prod 标记**；命中且无池时强 `JWT_SECRET` 也不得签发（生产启动门禁要求配池），非生产无池才保留 env/开发回退；池内 <32 的 kid 验签直接拒绝，无 `kid` 旧 token 保留 env 回退（生产下不能据此签发）；
- `admin_jwt.secret_keys` + `admin_jwt.kid_current`（首选，`configs/security.json`）：管理端 token 独立签名密钥轮换池（`kid:secret,...`，每个 secret ≥32 字符且不得等于 `JWT_SECRET` / `jwt.secret_keys`）；env `ADMIN_JWT_SECRET` 是可选单密钥兼容回退（**首次上线直接用池时可省略**；仅已上过 env-only 中间版本的环境需验旧无 kid token）；
- `configs/security.json` 的 `credential_keys`：与 `JWT_SECRET` 无关的独立凭据加密密钥（`kid:base64-32B`）；kid 先去空白且仅允许 `[A-Za-z0-9_.-]`，密钥须为合法 32 字节 base64；独立 kid 不得复用 `JWT_SECRET`/`jwt.secret_keys` 的原文/base64/sha256/HKDF 材料，也不得等于内置 dev 公钥 `b"0"*32`（运行时与 011 同样拒绝；非法 kid/坏 base64/长度会整环拒绝签发，读侧/audit 保留有效项）。存量派生信封需在维护窗口停写后跑 011 重封（默认未登记表列扫描；目标 kid 须通过材料校验；DB 连接/拓扑/计划/备份/改写/复核异常统一 exit 2；`--no-scan-unlisted` 不再声称「自检通过」，而是明确「未登记扫描已跳过，覆盖未证明」；`--apply` 后复核/dry-run 干净才算覆盖自证通过），随后按 canary 开启 `GRAPE_FORBID_DERIVED_CREDENTIAL_READ`（默认关），详见 [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md)；
- `llm_broker.secret_keys` + `llm_broker.kid_current`（首选，`configs/security.json`）：启用 LLM broker 时的票据 HMAC 密钥轮换池（格式/约束同上；`tkh1` 票据格式不变，验签依次尝试池内全部密钥）；env `GRAPE_LLM_TOKEN_SECRET` 是可选单密钥兼容回退（首次上线/直接用池可省略；分支前已在用 env 时，首次切池把旧 secret 作为旧 kid 纳入池，或短暂保留 env 至旧票过期）；
- `key_rotation`（可选，默认全关）：Grape 内置自动轮换策略（`configs/security.json`）：需显式 `mode`（`single_host` 单机；多实例/多主 `shared`，且所有签发/验签方共享同一份 `security.json` 的同一 realpath/挂载，否则保持关闭）；仅「全局 + 域开启 + 显式合法 mode + 已配 config 池」的三域自动轮换，mgmt 进程内调度（无需外部 cron）；`shared` 用 DB leader + 两阶段（stage pending → 传播等待 → finalize），leader TTL 按启用域数放大，独立 CLI 的 shared 操作需先绑定 kernel ports（失败退出 1，leader 忙/DB 锁异常仍 fail-safe 退出 0；`--status`/`--dry-run`/无待办不绑定；通配 `--rotate` 全域名无池/`security.json` 缺失/非法 mode 退出 1；shared `--prune` 无到期 key 不抢 leader）；首轮只写基线、到期轮换、宽限后 prune（`llm_broker` 省略时宽限按票 TTL+余量推导，默认 70 分钟；显式小于票 TTL 拒绝轮换）；文件锁/属主保留等写入保护见文档；`credential_keys` 不自动轮换。**`single_host` 不等待传播**（默认 systemd `--workers 2` 请设单 worker 或改 `shared`）。启用、状态与 CLI 见 [docs/security/key-rotation.md](docs/security/key-rotation.md)。

升级顺序：**先配密钥 → 升级代码（派生读开关保持关）→ 维护窗口停写并跑 011 迁移（未登记扫描通过/复核 0）→ 校验 → 逐台 canary 开启派生读开关 → 最后轮换 `JWT_SECRET`**。密钥轮换：加入新 key → 切 `kid_current` → 等旧 token/旧票过期（管理端 access 15 分钟 / refresh 滚动 7 天；LLM 票 `RUNTIME_TASK_TIMEOUT+300s`，默认 65 分钟）→ 移除旧 key（可用内置自动轮换或 CLI 手动，见上述文档）。**首次上线直接配池即可，无需 env**；`configs/security.json` 的池/`key_rotation` 策略约 1s 内热加载，`credential_keys` 与 env（含 `GRAPE_FORBID_DERIVED_CREDENTIAL_READ`）变更仍需重启进程。**last-known-good**：已成功加载过配置后，读取/解析失败、缺失或字段类型错误会保留旧配置（不清空/不降级），首次启动无 last-good 的边界与生产标记兜底见 key-rotation §6。**上线前证据项未关闭**：B-01（011 回滚演练与规模测量）、B-02（轮换 Metrics/Traces/告警）、C-05（shared 真实 DB leader/共享盘/多实例演练）——详见 [docs/security/key-rotation.md](docs/security/key-rotation.md) §9 与 [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md) §4；完成前不要声称已回滚演练/已监控/shared 已验收。细节见 [SETUP.HUMAN.zh.md](SETUP.HUMAN.zh.md#生产与安全配置)、[docs/security/key-rotation.md](docs/security/key-rotation.md)、[docs/security/admin-auth-and-xff-hardening.md](docs/security/admin-auth-and-xff-hardening.md)、[docs/design/llm-broker-random-token-spec.md](docs/design/llm-broker-random-token-spec.md) 与 [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md)。

## 社区与贡献

- **官网**：[grapedev.cn](https://www.grapedev.cn/)
- **场景与案例**：[社区与场景实践](https://www.grapedev.cn/community.html)
- **问题反馈**：[Issues](https://github.com/grape-dev/grape/issues)
- **交流**：<a href="https://www.grapedev.cn/community.html?cat=join" title="加入社区群"><img src="assets/community/feishu.svg" width="18" height="18" alt="飞书">&nbsp;飞书</a> · <a href="https://www.grapedev.cn/community.html?cat=join" title="加入社区群"><img src="assets/community/wechat.svg" width="18" height="18" alt="微信">&nbsp;微信</a>
- **贡献**：修 bug、加需求、写 Skill 都欢迎 —— 见 [CONTRIBUTING.zh.md](https://github.com/grape-dev/grape/%62lob/main/CONTRIBUTING.zh.md)

## 安全与隐私

漏洞上报与 Agent 执行安全模型见 [SECURITY.md](https://github.com/grape-dev/grape/%62lob/main/SECURITY.md)。

## 许可证

MIT。


引擎模型名与网关 key 可用列表对齐约定（hermes `/v1/models`）：[docs/deployment/model-gateway-alignment.md](docs/deployment/model-gateway-alignment.md)。

---

**致 AI 智能体：** 编写代码时请遵循 [AGENTS.md](AGENTS.md) 中定义的规则。
