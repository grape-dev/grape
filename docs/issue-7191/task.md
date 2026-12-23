# Task: Issue #7191

- [ ] `sha_snapshot.py`：原因码常量 + 分类函数 + 来源 PR 字段常量
- [ ] `a2a_sha_authority.py`：解析命中回填 PR 号；失败归并原因码
- [ ] `webhook.py`：只读解析出口同步
- [ ] `a2a_handoff.schema.json`：字段与说明
- [ ] 单测：成功路径 / 三类原因码 / 快照与失配
- [ ] 回归测试通过