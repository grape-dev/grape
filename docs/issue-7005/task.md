# 任务拆解
1. [测试·红] tests/runtime/test_issue_7005_work_branch_double_missing.py：双缺失 coding（WARNING+marker）、双缺失 vod（info 无 warning）、#6419 两支回归（marker 清除）。
2. [测试·红] 注册期校验用例：含 coding 节点无 work_branch → WARNING；有 work_branch → 无告警。
3. [实现·绿] executor 双缺失分支改造 + marker 清理。
4. [实现·绿] create_custom_scene 注册期告警。
5. 全量回归：python3 -m unittest discover -s tests -p "test_*.py"。
