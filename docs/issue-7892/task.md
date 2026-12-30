# Issue #7892 任务拆解

- [x] 写入端剥离 BOM：`skill_materialize.py` 三条物化落盘链路
- [x] 沙箱 sink 写入前剥离 BOM：`materializer/skill.py`
- [x] 读取端 BOM 归一化：`agents/file_bytes.py` 的 `decode_content`
- [x] 回归用例：`tests/runtime/test_issue_7892_skill_bom.py`
- [x] 运行相关既有测试与新增测试
- [x] 自审查、提交、推送并创建 PR
