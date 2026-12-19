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
    <a href="https://github.com/grape-dev/grape/%62lob/main/CONTRIBUTING.md">参与贡献</a>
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

## 社区与贡献

- **官网**：[grapedev.cn](https://www.grapedev.cn/)
- **场景与案例**：[社区与场景实践](https://www.grapedev.cn/community.html)
- **问题反馈**：[Issues](https://github.com/grape-dev/grape/issues)
- **交流**：<a href="https://www.grapedev.cn/community.html?cat=join" title="加入社区群"><img src="assets/community/feishu.svg" width="18" height="18" alt="飞书">&nbsp;飞书</a> · <a href="https://www.grapedev.cn/community.html?cat=join" title="加入社区群"><img src="assets/community/wechat.svg" width="18" height="18" alt="微信">&nbsp;微信</a>
- **贡献**：修 bug、加需求、写 Skill 都欢迎 —— 见 [CONTRIBUTING.md](https://github.com/grape-dev/grape/%62lob/main/CONTRIBUTING.md)

## 安全与隐私

漏洞上报与 Agent 执行安全模型见 [SECURITY.md](https://github.com/grape-dev/grape/%62lob/main/SECURITY.md)。

## 许可证

MIT。


引擎模型名与网关 key 可用列表对齐约定（hermes `/v1/models`）：[docs/deployment/model-gateway-alignment.md](docs/deployment/model-gateway-alignment.md)。
