# Issue #4474 验证记录：PR #2323 遗留项收口

> 目标分支 `weekly-13-sandbox`，合入基线 head `6a8aa4bd2`（PR #2323）。
> 本记录只写真实执行到的证据；无环境执行的项一律显式标注「未验证」并说明缺环。

## 1. 文档运营数据脱敏（已执行，代码级可查）

| 项 | 结果 |
|---|---|
| `docs/issue-4453/spec.md` 现网数值（建箱量级、凭据 id、平台资源错误码、sandbox_id/task id） | 已泛化 / 改占位，并加注「数值已脱敏，原始出处见内部 QA 报告」 |
| `docs/issue-4453/task.md` AC24/25/29 行平台资源错误码 | 改为「平台「资源不足」错误码」，用例名同步改为 `test_ac29_resource_busy_backs_off` |
| `docs/issue-4453/plan.md` 收割段落平台资源错误码 | 同上口径 |
| 复核命令 | 复核关键词见内部 QA 报告（含明文值的 grep 命令不入公开仓） |
| 设计 rationale | 保留（只泛化数值与标识，不删设计结论/链路描述） |

说明：`src/domains/runtime/engine/cloud_worker.py` 内的 `130597` 是**平台返回的错误字符串匹配**，
属运行时判据而非运营数据，未改；文档侧已不再出现该运营编号。

## 2. 架构守护 3.x Informational ×3（已修复 + 用例）

| 项 | 修复 | 用例 |
|---|---|---|
| ① `agents/sandbox/ledger.py::state_dir()` 注释与 X4「无锚不落盘」不一致 | docstring 明确：无锚进程 `get_ledger()` 返回 `None`、不写账本；全局路径仅是 `ledger_path()` 的防御性默认值。**行为零变更** | `test_ac19_no_instance_anchor_means_no_ledger`（既有） |
| ② `engine/cloud_worker.py::_SWEEP_RETRY_AFTER` 无淘汰上限 | 新增 `_SWEEP_RETRY_AFTER_MAX = 1000` + `_put_sweep_backoff()`：超限先清到期条目，再按「下次尝试时间」淘汰最旧；收割循环改走该函数 | `test_qa_info_sweep_backoff_table_evicts_expired_first`、`test_qa_info_sweep_backoff_table_evicts_oldest_when_all_live`、`test_qa_info_sweep_backoff_max_default_is_bounded` |
| ③ `engine/cloud_worker.py::_pcfg_for_ledger_row` 多 provider 同平台取首个匹配 | 命中顺序显式化：①`provider_id` 精确命中 → ②`platform` 唯一命中 → ③同平台多命中返回 `None`（不猜测，上层只报告不 kill）→ ④单配置兜底 → ⑤其余 `None` | `test_qa_info_pcfg_provider_id_hit`、`test_qa_info_pcfg_platform_unique_hit`、`test_qa_info_pcfg_platform_ambiguous_returns_none`、`test_qa_info_pcfg_single_config_fallback`、`test_qa_info_sweep_ambiguous_platform_reports_only` |

## 3. 前端构建（已执行，本地实测）

```
cd src/api/frontend/app && npm ci --no-audit --no-fund --prefer-offline && npm run build
→ ✓ built in 3.26s   (exit 0)
```

构建产物落在已被忽略的 `src/api/frontend/static-dist/`，`git status` 无新增变更；本次未改动前端源码
（409 二次确认分支沿用 PR #2323 已合入实现），故以本地 `npm run build` 绿为证据，不以自述代替。

## 4. 真机复核 4 项 —— **未验证**（缺环：无 CubeSandbox 实例环境）

本任务运行环境无常驻 CubeSandbox 实例（无 `provider-configs.json` / 无 whoami 锚 / 无沙箱平台凭据），
以下平台级观测项**均未执行**，不按「默认通过」处理：

| # | 待观测项 | 状态 | 缺环说明 |
|---|---|---|---|
| 4.1 | 任务箱 `idle timeout=960`、探针箱 `360`，续租 180s 后仍为该值 | **未验证** | 需真实 `Sandbox.get_info()` 返回的 timeout 实值 |
| 4.2 | `kill -9` 重启后残留箱在「租约+120s」宽限内被收割；AC23「60s 收掉」措辞与实际语义的偏差 | **未验证** | 需可 kill 的 worker 进程 + 平台侧箱状态回读 |
| 4.3 | 409 弹窗 `confirm=true` 强制吊销后服务端 `log.warning` 留痕 | **未验证** | 需运行中的服务端实例与前端交互 |
| 4.4 | 重启后可领取任务耗时（含 200 个陌生箱场景） | **未验证** | 需 200 个真实平台箱与重启窗口 |

建议在有沙箱实例的环境由 sre Agent 按上表逐项回填实测值；在回填前，上述 4 项不得标注为通过。

## 5. 代码级验收执行证据（本次实测）

```
python3 -m pytest tests/runtime/test_issue_4453_cloud_worker_hardening.py -q
→ 83 passed

python3 -m pytest tests/runtime/test_repogit.py \
    tests/runtime/test_issue_3482_workspace_order.py \
    tests/runtime/test_issue_2245_git_writable.py -q
→ 66 passed

python3 scripts/check-arch.py   → RESULT: PASS
make lint                       → exit 0
```

## 6. QA 复审（流程遗留第 5 项）

`6a8aa4bd2` 的复审结论由 QA Agent 出具，本 PR 已通过 A2A 交办 QA 复审；本次不改写 #4453 的
验收编号与设计结论（W1-W10 / S-C1~C8 / ACxx）。