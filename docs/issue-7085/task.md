# Task: Issue #7085

- [x] `handoff_instruction` 增加案例测评模板与显式声明解析、尾段剥离。
- [x] `a2a_context_key` 计算前剥离已知模板尾段。
- [x] `get_pipeline_config` 透出 `advanced_options`。
- [x] 两条跨流水线移交路径传入 `advanced_options`。
- [x] advanced-options PUT/GET 读写 `a2a_tail_template` / `evaluation_type`（保留既有声明）。
- [x] `SceneNodeInput` 落库 `evaluation_type`；scenes detail 回读声明（不泄露 custom_fields）。
- [x] advanced-options 保存后失效 `get_pipeline_config` 缓存。
- [x] 补测试：模板选择、默认回退、幂等键稳定、产品配置路径、缓存失效。