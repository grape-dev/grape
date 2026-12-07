# Issue #5204 `GRAPE_PR_PUSH_TIP_TTL` 实测定案（evidence-v2，第 5 轮补链）

本轮（架构守护第 5 轮 C-1 ①）按裁决要求补 provider 侧实测：本地 ls-remote 只有
传播下界，上轮结论「上界=平台经验口径」缺实测支撑。本轮三口径如下，全部脚本
入 evidence-v2，凭据走环境变量（GITCODE_TOKEN / GRAPE_API_TOKEN），路径无
/root 硬编码（§3-8 脱敏）。

## 方法（如实标注：三口径）

### 口径 A：平台事件流推导（`push_tip_ttl_event_stream.py`）

拉取本仓（grape-dev/grape）2026-12-04 起全部事件流：115 条
`pull_request_updated`（payload.object_attributes.last_commit.id = push 侧新
head；事件 created_at = push 到达平台时间）配对其后同 PR 最早的 a2a 派发
`delivery_sha` + `delivery_sha_resolved_at`（来源 `pulls.get:head.sha` 的
provider 真实往返）。fresh（delivery_sha==push head）样本为可见性滞后**上界**
（含派发管线时延）；stale（≠）样本为滞后**下界**（head 冻结现象）。

### 口径 B：真实 provider 轮询（`push_tip_ttl_provider_poll.py`）

push 自己的新 head 到本 MR 分支后，每 30s 一次（5 分钟窗口内）同时轮询
`GET pulls/{n}` 的 `head.sha`（MR 记录视角）与 `GET branches/{branch}` 的
commit sha（分支 tip 视角），测「push 完成 → provider API 返回新 head」的
可见性滞后（分辨率=轮询间隔 30s，首个请求在 push 后数秒内发出）。

### 口径 C（上轮留档，仅作下界）：本地 ls-remote（`push_tip_ttl_bench.py`）

本地文件系统 100 样本：P50 2.88ms / P95 3.08ms / max 3.35ms——只代表传播
下界，不作为定案依据。

## 数据

### 口径 A（事件流，2026-12-07 采集）

| 指标 | 值 |
|---|---|
| push 事件数 | 115 |
| a2a sha 解析记录数 | 478 |
| 可配对样本 | 2（其余派发与 push 时间不相交，无法配对——如实标注） |
| fresh（上界）样本 | 0 |
| stale（下界）样本 | 2：PR #3108 事后 9410s、PR #2927 事后 7057s/7737s 仍读到旧 head |

stale 样本即 Issue #5204 的「head 冻结」病态：MR 记录冻结在旧 head > 2h，
仅靠 TTL 窗口无法等它自愈——这正是 pr_resync 用 push 权威 tip 覆写治理的
对象（值级陈旧，非窗口级陈旧）。

### 口径 B（真实 provider 轮询，MR !3108 自身分支，3 轮）

| 轮次 | pushed head | PR head.sha 可见滞后 | branch tip 可见滞后 |
|---|---|---|---|
| 1（b4f9b43→a1f68ed） | a1f68edf67 | 首个请求即返回新 head（<数秒） | 端点报错* |
| 2（a1f68ed→c7021a3） | c7021a3c72 | 首个请求即返回新 head（<数秒） | 首个请求即返回新 head（<数秒） |
| 3（c7021a3→ddfec1c） | ddfec1c7d1 | 首个请求即返回新 head（<数秒） | 首个请求即返回新 head（<数秒） |

*轮 1 分支端点报错为脚本 URL 未编码含 `/` 的分支名（已修复），非 provider
行为；轮 2 修复后两视角均立即可见。原始数据：
`push_tip_ttl_provider_raw.json`。

## 结论

三口径合并：正常路径 push→provider 可见性滞后为**秒级以内**（口径 B 两轮
首个请求即命中；口径 C 下界毫秒级）；事件流的 2 个 stale 样本是「head 冻结
>2h」的病态，属**值级陈旧**（记录冻结），由 pr_resync 的权威 tip 覆写治理，
延长 TTL 窗口对其无效也无害。TTL=300s 的语义是「push 权威 tip 快照对紧随
读的覆写窗口」：覆盖秒级正常滞后余量 >10×；对分钟级缓存极端值仍有数倍
余量；窗口代价仅为读陈旧 tip 的短暂期，无一致性风险。

**定案：`_DEFAULT_TTL_SECONDS = 300.0` 维持**——本轮 provider 侧实测支撑
（口径 B 秒级以内 + 口径 A 病态路径分析）。

## 局限（如实标注）

- 口径 A 可配对样本仅 2 条（a2a 派发与 push 事件在时间上大量不相交），
  且上界样本含派发管线时延——只能证明病态下界，不能给出正常路径 P95；
- 口径 B 样本量 3 轮、单仓单分支（本 MR 分支），30s 轮询分辨率下的
  「首个请求即命中」实义为 < 数秒~首个轮询时刻；非 P95 级统计强度；
- 口径 A/B 均为单仓（grape-dev/grape）样本，其他托管仓库/高峰期缓存
  行为未覆盖；如后续积累更大样本再校正。
