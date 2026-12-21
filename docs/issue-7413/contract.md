# Issue #7413 QA 结论显式通过标记契约

合入前的 QA 门禁（`src/api/git_repo_api.py::_pre_merge_qa_gate`）以该 Issue 在同一流水线最新
qa 事件的结论判定是否放行。结论优先取显式标记，文本解析仅作兜底；qa 应优先使用显式标记，
避免判定取决于措辞。

## 文本标记

在结论正文任意位置写 `verdict=<值>`，取第一处命中，大小写不敏感，前边界不允许是字母/数字/下划线：

| 值 | 判定 |
|----|------|
| `verdict=PASS` / `verdict=PASSED` | pass |
| `verdict=FAIL` / `verdict=FAILED` | fail |
| `verdict=SKIPPED` / `verdict=CLEARED` / `verdict=CLEAR` | skipped_degraded |

示例：`审查完成，verdict=PASS`。文本标记优先于同一事件里的全文失败词扫描；正文同时出现
`不兼容/失败` 等业务描述也不会推翻显式 `verdict=PASS`。

## 结构化标记

事件的 `structured_output`（archive.output）携带以下任一键即可，取值同时接受
`pass/passed/ok/approve/approved/success/succeeded/通过/已通过` 判 pass，
`fail/failed/failure/reject/rejected/block/blocked/不通过/未通过/失败/驳回` 判 fail，
`skipped/skip/cleared/clear` 判 skipped_degraded：

- `verdict`
- `qa_verdict`
- `result_verdict`

按上述顺序取第一个可识别的值。结构化 `conclusion` 文本缺省时才回退事件 `result` 文本。

## 判定优先级

1. 事件终态 `status`：`failed/failure/error/cancelled` → fail；`skipped` 系 → skipped_degraded；
   `running/dispatched/pending/queued` → unknown。
2. 结论正文显式 `verdict=<值>`。
3. 结构化 `verdict` / `qa_verdict` / `result_verdict`。
4. 结论文本分类（`src/api/qa_gate.py::_classify_qa_text_detail`）。
5. 仍不可判定时看 `next_step`（`a2a_coding` → fail）。

显式标记冲突时以文本标记为准并记录告警；结构化标记与文本分类冲突时以结构化标记为准。

## 409 回执字段

`merge` 被 QA 门禁拦截时返回 HTTP 409，`detail` 含：

- `message`：拦截原因，回显 `seq`、`source`（`status/explicit/structured/text/skipped/next_step/unknown`）
  与 `hit`（命中的失败词）；并在结尾给出显式标记写法的指引；
- `verdict_source`：判定来源；
- `hit_terms`：文本分类实际命中的失败片段；
- `reviewed_head` / `current_head`：被审 head 与 PR 当前 head，二者不一致时门禁按 stale 放行；
- `stale`：本次是否因 head 不一致而放行。

## 文本兜底口径（Issue #7413 补齐）

- 通过语义：`通过`、`✅`、`放行`、`准予合入`、`可合入`、`其余正常`，以及由条件对象与
  满足/符合谓语派生的满足条件短语（`满足验收要求`、`满足放行条件`、`符合关闭标准`）；
  带「结论：」前缀时同样识别。未全部满足（`未全部满足验收要求`）、非全量满足
  （`并非全部满足放行条件`、`不是所有验收要求都满足`、`验收要求并非全部满足`、
  `未满足全部验收要求`）与部分满足（`部分/大部分/基本满足放行条件`）按未通过拦截。
- 失败词的零值/否定/历史闭环豁免已与 `打回`、`驳回`、`整改` 对齐：
  `无打回`、`打回 0 条`、`驳回数为 0`、`上轮打回 2 条已闭环` 不判 fail；
  `结论：打回`、`仍需整改 N 项`、`N 项未闭环` 仍判 fail。
- `不予放行`、`暂缓放行`、`不适合放行`、`不适宜合入`、`未获批准即放行`、`没有批准就放行`、
  `未获正式批准后放行` 等否定式放行按未通过拦截。
- 事件缺陷（`crash` / `exception` / `timeout` / `regression` / `missing`）的闭环计数与
  `bug` 同口径按项数对账：`已修复 2 个 crash`、`2 exceptions have been fixed` 判 pass；
  `2 exceptions haven't been fixed`、`2 crashes were not fixed` 等缩写/完整否定仍判 fail。
- 待修/未完成情态不视为已闭环：`2 bugs will get fixed`、`2 failures need getting fixed`、
  `2 个问题预计修复`、`2 个问题要修复` 仍判 fail。
- 闭环计数按项数对账，显式残余项（`1 remains` / `1 unresolved`）与部分闭环
  （`2 failures fixed, 1 remains`）差额仍判 fail；`none remain` 等否定式零残留不拦。
  中文闭环可带引出连词/时点副词（`发现 2 个问题，并已全部修复` / `现已全部修复` /
  `且已全部修复` / `随后已全部修复`），英文分号/句号后的
  闭环动词可接指代/总括宾语（`2 bugs found; fixed them all` / `fixed all of them` /
  `fixed both` / `fixed every one`）。句号引出的中文闭环须带总括量词（`发现 2 个问题。均已修复` /
  `。全部修复` / `。都已修复` / `。皆已修复`）或指代/同批宾语；句号后裸「修复了 X」的
  主体已换到另一事物（`发现 2 个问题。修复了构建` / `2 bugs found. fixed tests`）不抵扣
  本句缺陷计数，仍判 fail。
- 残余项名词可带缺陷形容词（`1 open issue remains` / `1 known issue remains` /
  `1 outstanding issue is unresolved`），与缺陷计数路径同口径判 fail。
- 英文残余谓语（`introduced new bugs` / `has regression` / `has an open issue`）
  以缺陷名词为短语中心词时成立；后接副词（`introduced new bugs yesterday` /
  `caused crashes overnight`）、量词短语（`introduced new bugs countless times` /
  `introduced new bugs dozens of times`）、方向粒子短语（`introduced new bugs right away`）
  或带宾语的分词后置修饰（`introduced new bugs affecting production`）时仍以缺陷名词为中心词。
  后续子句给出整笔闭环或零残留（`introduced new bugs; all have been fixed` /
  `introduced new bugs; all of which have been fixed` /
  `introduced new bugs; they have all been fixed` /
  `introduced new bugs; all of them are fixed` /
  `introduced new bugs; which is now fixed` / `introduced new bugs; none remain` /
  `has an open issue, now fixed`）时抵扣为放行，后续子句同样可经逗号、句号或连词
  引出（`2 open issues were found, both were fixed` /
  `2 open issues were found. Both have been fixed.` /
  `2 open issues were found and both have been fixed` /
  `2 open issues were found; neither remains`），
  否定与将来情态（`all have not been fixed` / `all will be fixed`）仍判 fail。
  缺陷名词作产物/功能名词的修饰语（`adds crash reporting` / `adds regression anomaly detection` /
  `adds crash family handling` / `contains regression guards` / `produces crash dumps` /
  `adds crash and exception handling`）时谓语指向产物，不判 fail。
- `放行条件未满足` / `尚不符合放行条件` / `可合入条件未满足` / `放行条件待确认` /
  `放行条件尚未评估` / `放行条件离成熟还差得远` / `放行条件目前尚不成熟` /
  `放行条件当前尚不成熟` / `放行条件现在还不成熟` / `放行条件目前仍不满足` /
  `可合入条件目前不具备` 等未达成放行条件的表述按未通过拦截；
  条件闭环但随后仍待验证/未确认（`未满足的放行条件已闭环但尚未验证`、
  `未满足的放行条件已闭环，待验证`）不因闭环动作豁免，仍判 fail；
  条件词作已移除/修复/删除/下线/清理等已闭环项的定语（`不符合要求的功能已移除` /
  `未达到标准的用例已删除` / `不满足要求的接口已下线` / `不符合要求的配置已清理`）
  或否定发现（`未发现不符合要求的项`）不判 fail；`未发现缺陷且满足放行条件` /
  `未发现问题并满足验收要求` 按放行处理。
- 否定式缺席豁免负向放行：`未发现拒绝放行的情形`、`没有发现拒绝放行`、`无拒绝放行` 不判 fail；
  `拒绝放行`、`不予放行` 等实际负向放行仍判 fail。