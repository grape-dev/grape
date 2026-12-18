# Issue #7041 任务拆解

- [x] descriptor registry 增加精确 canonical/alias 归一 `resolve`（alias 小写加载）。
- [x] `engine/instances.py` 增加 `canonical_engine_exact` / `normalize_engine_name` /
      `canonical_engine_of_runtime`。
- [x] 注册写入 `runtime/routes/runtime.py`：`name` 引擎段归一；upsert 兼容存量别名行；
      `engine_uid` 种子取归一的 `name`（与 646/1011 重派生按库中 `name` 同源），
      命中行存量 uid 不同按映射 rebase 引用轨道。
- [x] runtimes 出口 `mgmt/routes/settings.py`：补 canonical `engine`；`name` 收敛为
      canonical，展示名保留 `display_name`；未命中 fail-closed；沙箱平台判定先归一
      首段再比对白名单（canonical ∪ 箱内 CLI 名）。
- [x] 新增测试 `tests/runtime/test_issue_7041_runtime_name_canonical.py`：别名展开、
      无前缀推断、复合尾段、runtime_info 锚校验、出口 name/engine/fail-closed、
      `hwcloud:{tpl}:{plat}:{prov}` 沙箱三字段、engine_uid 种子同源稳定性。
- [x] 回归：canonical_engine / b3_settings_display / issue-473 / issue-4349 /
      engine_uid / descriptor L0 / engines meta 通过。
