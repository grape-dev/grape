# Issue #4430 任务拆解

- [x] T1 `git_credential_grant` 签发/校验/仓库绑定（DB 跨进程、独立 kind 与命名空间）
- [x] T2 端点默认模式契约如实化（summary/description + `one_shot/ttl_enforced/auth_mode`）
- [x] T3 端点 `one_shot=true` 代理券签发（503/400 fail-closed，不退回长期 PAT）
- [x] T4 Git 代理 `gcred_` 鉴权：过期/跨仓在到达上游前拒绝
- [x] T5 代理以 grant 身份现解析上游 token（平台 token 不出客户端、不落第二份明文）
- [x] T6 tko_ 分支字段如实（`ttl_enforced=true`）
- [x] T7 重新生成 OpenAPI 契约副本
- [x] T8 新增用例覆盖签发/过期/仓库绑定/代理转发/两种契约
- [x] T9 回归：`test_repogit` / `#3482` / `#2245`、git-proxy、凭据授权面、clone_endpoint、openapi
- [x] T10 `make lint` + `scripts/check-arch.py` + `check-openapi-endpoints.py`