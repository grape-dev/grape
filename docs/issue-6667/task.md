# Task: Issue #6667

- [x] 失败测试：meta 回落（allowlist/default 非空）、回环回落为空、显式优先、自报接受、无基址 create 400
- [x] 实现：`_fallback_base()` + 决策回落 + 空基址 400 + 告警去噪
- [x] 回归：install 域用例与全量 `python3 -m unittest discover` 通过
- [x] PR 说明生产侧是否需补 `install_host_base_urls`：不需要（meta.server_base_url 已配置即生效；如需白名单多入口再补）
