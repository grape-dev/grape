# Task: Issue #5440 — SHA-256 对象格式适配

| # | 任务 | 状态 | 涉及文件 |
|---|------|------|---------|
| 1 | 新增 object format 检出/能力判定/oid 长度判定 helper | done | `src/domains/runtime/engine/repogit.py` |
| 2 | `ensure_repo_base` 按远端格式建裸库，格式不匹配清理重建，fetch 报错兜底 | done | `src/domains/runtime/engine/repogit.py` |
| 3 | 纳管入口前置校验 + 迁移指引，拦截时跳过 onboarding 任务 | done | `src/domains/runtime/onboarding.py` |
| 4 | `_SHA_RE` 上限 40→64，保留 a-f/边界 | done | `src/domains/runtime/engine/a2a_sha_authority.py` |
| 5 | 核验 builder 无 40 位硬编码 | done | `src/domains/runtime/project_info/builder.py`（无改动） |
| 6 | 新增测试：格式检出/建仓/重建/SHA-1 回归/正则/前置拦截 | done | `tests/runtime/test_issue_5440_sha256_object_format.py` |
| 7 | 回归测试 + `make lint` + `check-arch.py` | done | - |