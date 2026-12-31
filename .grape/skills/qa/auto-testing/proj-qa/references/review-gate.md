# 人工审核点契约（proj-qa）

三种语义、落地命令、本站审核点与收尾顺序。停住等人，不自行放行。

## 人工审核点（awaiting_input / pending_review）契约（硬）

本站所有需要人才能继续的地方，一律**停住等人**，不猜、不自行放行。三种语义不同，别混用：

| 用途 | 命令 | 载什么 |
|---|---|---|
| 要人给信息/授权才能继续（缺变量、要变更、要删/覆盖） | `awaiting_input` | `questions`（要问的原文）+ `reason` |
| 要人拍板方案（拆分/站数/成本/二选一） | `pending_review` | `references`（依据）+ `review_points`（要拍的点） |
| 人已放行，继续往下跑 | `review-pass` | `evidence`（人确认的原话/评论 id） |

落地：`python scripts/park_for_review.py --issue-id {issue_id} --repo "$REPO_FULL_NAME" --number "$ISSUE_NUMBER" --kind awaiting|pending --reason "…" --questions "…" --json-out`（或 `--review-points "…" --json-out`）。脚本行为：站内有 `tk_` 走语义接口 `issues awaiting-input|pending-review`（会写澄清正文+发飞书卡）；只有 `grape_` API Key 时回落 `issues status {"status":"awaiting_input|pending_review"}`；写完用 `issues detail` 回读状态。

**顺序是硬性的**：① 先发请求评论（`check_comment.py` findings=0）→ ② 再置状态 → ③ 回读 `status`。评论事件会把 `pending_review` 打回 `active`，脚本已带一次自动重置；再被打回就 fail 并在评论里说明，不许假称已停住。

本站的人工审核点：

| 审核点 | 用哪个 | 载什么 |
|---|---|---|
| REJECT 已达 2 轮（`check_rounds.py` 退出 3） | `pending` | `--references` = 两轮 blocker 清单；`--review-points` = 继续/换方案/叫停三选一 |
| 关键 deferd 项（发布后才能验）需人确认接受 | `awaiting` | `--questions` = 哪几项 deferred、为什么、风险 |
| 人放行继续修 | `review-pass` | `evidence` = 人确认评论 → 再交办 coding |
| 判定 PASS | 不调 | 交办 sre |

收尾：置完状态 → `grape tasks complete --json '{"result_text":"已停在人工审核点：{一句话}","next_step":"reply_comment","verdict":"pass",…}'`（人工待决不占 A2A 信号）。人回复后由普通事件重新触发本站，先读上一条结论再继续；`review-pass` 只在确认"人已放行"时调。
