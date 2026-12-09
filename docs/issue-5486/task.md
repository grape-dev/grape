# Tasks: Issue #5486

- [x] T1 `release_pack` 将 `.grape/skills/org` 三包纳入 skills 子包（grape-skills 缺失时仍下发）
- [x] T2 `deploy_preflight` 新增 org 三包结构校验
- [x] T3 `deploy_preflight` 新增 pipelines.json 全技能物化门禁（默认阻断 + `--warn-only`）
- [x] T4 `scene_precheck` skill_unresolvable 平台/用户分层与普通流水线替代路径
- [x] T5 `scene_skill_readiness` 同源判据 + scenes list ready/缺失清单
- [x] T6 前端场景下拉置灰未就绪组织场景并标注替代路径
- [x] T7 新增 Python/JS 测试覆盖验收 1-4
- [x] T8 `make lint` + `scripts/check-arch.py` + 相关 pytest 回归通过