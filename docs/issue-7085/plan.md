# Plan: Issue #7085

## 关键设计
- 声明来源：场景配置，而非派发期按 agent_type 猜业务语义。
  - 高级选项 `a2a_tail_template`（default / case_eval）优先；
  - 高级选项 `evaluation_type` 作为同义声明；
  - 场景未声明评价类型时读取 issue 节点的 `evaluation_type`。
- 配置读写：
  - advanced-options PUT 接受新字段；`None` 表示保留既有声明（旧客户端全量保存不抹除），
    `""` 表示清除并回退默认；
  - advanced-options GET、scenes detail 回读声明；detail 只投影非密钥配置项。
- 尾句解析单点：`resolve_issue_handoff_instruction` 先判场景声明，再走既有技能分类。
- 幂等键剥离：模板尾句集中在模块内常量，计算 `ctx:` 摘要前移除；`idem:` 键路径不受影响。
- 缓存：advanced-options 写入成功后调用 `invalidate_scene_cache`。

## 回退路径
- 无 advanced_options / 未命中模板 → 既有 dev/review/fallback 分类结果。
- 配置非 dict / 非法取值按未声明处理（写入侧对非法取值 400），不阻断派发。

## 测试
- 产品路径：PUT/GET advanced-options 声明、旧客户端保留、空串清除、非法值 400。
- 缓存：写入后 `get_pipeline_config` 立即反映。
- scenes detail 回读声明且不泄露 custom_fields。
- 节点 `evaluation_type` 经 update 落库。
- 尾句选择：场景声明、issue 节点声明、其它节点忽略、显式 default 覆盖。
- 模板差异不改变 `a2a_context_key`；业务正文不同仍区分。