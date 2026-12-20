# Issue #6862 方案设计 — skill_mismatch 守卫先于绑定技能物化

需求与验收标准以上游 Spec 为准（Issue #6862 评论 210279994），本文只记实现落点与
取舍理由。

## 落点

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/skill_materialize.py` | 判定前有界等待；判定结果携带诊断字段；`skill_mismatch_error` 输出这些字段 |
| `src/domains/runtime/engine/agent.py` | worker 门禁自愈重物化成功后重新判定，来源标 `rematerialized` |
| `src/domains/runtime/pipeline/event_pipeline.py` | direct 物化入口按同一日志行留痕判定结论 |
| `src/domains/runtime/engine/scheduler.py` | 重派预检改为消费物化入口写回的结论，不再另起一次判定 |

## 为什么把等待放进 verify 而不是调用点

三处调用点（worker 门禁、direct 物化入口、重派预检）都要挡住同一个时序窗口，各自加
等待会得到三份退避策略与三份口径。判定入口只有一个，窗口只在这里收，调用点拿到的结论
天然同口径。

等待只发生在「绑定技能未落盘且无明示回退」的分支：明示回退成立时绑定技能本就不该出现，
等待只会白拖；正常路径（绑定已落盘）不进入等待。

## 为什么等待要用目录指纹

预算内等不到时，拒跑文案要能区分「物化在推进但没落完」与「工位里是另一份技能」。两者
在判定时刻的目录内容可能完全一致，区别只在等待期间目录有没有变化，因此每轮重探记录
目录指纹是否变化，作为 `category` 的唯一依据。它只陈述观测事实，不推断原因。

## 双路径口径

- 判定入口唯一：worker / direct / 重派预检都得到同一形状的结论（`ok`/`bound`/`actual`/
  `source`/`reason`/`retries`/诊断字段）；
- 拒跑文案唯一：`skill_mismatch_error` 是唯一格式化实现，三条路径的拒跑文本同构；
- 留痕同一条日志行：`build_skill_source_message` 生成的技能来源行，direct 侧此前只写
  `evt` 不外露，现与 worker 侧一致落日志（含等待重试次数与最终来源）；
- 重派预检此前另起一次 `verify` 且未传引擎原生缓存目录——绑定技能只落在引擎缓存时会被
  判 `not_ready`，每次重派复现同一假失败。改为消费物化入口的结论后该分叉消失。

## 与相邻单的边界

- 技能包取不到时的重新拉取 → #6695；
- 受控重物化 + 清旧缓存 → #3636；
- 本单只管判定时机与拒跑现场可诊断（处置口径见
  `runbook-skill-materialize-timing.md`）。