# Issue #6923 任务拆解

- [ ] T1 红：tests/kernel 单飞/在途合并 + 失败状态 + 窄口径戳回归用例（先失败）
- [ ] T2 绿：worker_package.py 窄口径戳 marker + build_package 判定改造 + 单飞在途合并 + 耗时日志
- [ ] T3 红：tests/runtime 下载端点行为用例（命中/冷启动/失配上一版/失败错误体）
- [ ] T4 绿：runtime.py 两端点只读化（_serve_cached_worker_package）
- [ ] T5 回归：现有测试全绿（unittest discover）；提交拆 test/feat 两段
