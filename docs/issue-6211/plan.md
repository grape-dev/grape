# Issue #6211 方案设计

## 改动点
`src/domains/runtime/engine/repogit.py`：

1. 新增 `_delivery_branch_matches(ref, issue_num)`：只比较 `feat/issue-<n>`
   前缀，边界为完全相等或紧跟 `-`，阻止相邻编号误配。
2. 新增 `_probe_remote_delivery_pr_head(repo_key, issue_num, token)`：复用
   `delivery_verify.find_delivery_prs`（PR↔Issue 关联单一真源）列出关联 PR，
   再用 `issue_closed_autoclose._pr_source_branch` 取 head 分支并套用同一约定。
   查询失败/无 token 返回 `None`（不可核实），不据此判未交付。
3. 扩展 `_probe_remote_branch(repo_key, branch, token, issue_num="")`：
   - 精确分支命中 → `True`（原行为不变）；
   - 分支列表不可核实 → `None`（原行为不变）；
   - 精确未命中且带 `issue_num` → 口径 1 前缀匹配 → 口径 2 PR head；
   - 双口径均不命中 → `False`；PR 口径不可核实 → 回退口径 1 结果。
4. `_inspector_delivery_probe` 调用探测时下传 `issue_num`，使双口径生效。

## 兼容性
- `issue_num` 缺省时保持 #5139 原精确语义，既有调用/测试零回归；
- 新增依赖均函数内惰性 import，不引入模块级循环；`check-arch.py` PASS。

## 测试
`tests/runtime/test_issue_6211_delivery_branch_slug.py`：
- 匹配边界（exact / slug / 相邻编号 / 其它前缀 / 非法输入）；
- 双口径探测（exact、slug、PR head、均不命中、PR 不可核实回退、分支不可核实）；
- 工作区标记：slug 分支存在时 `branch_delivered=true` 且无 hint。