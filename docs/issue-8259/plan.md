# Implementation Plan: Issue #8259

## Overview

修复 `/api/auth/transfer-bind` 业务数据转移触发唯一约束冲突或跨库半转移导致的 500。

## Architecture Decisions

- 唯一约束冲突按表声明冲突键，目标账号行优先，删除原账号重复行后迁移其余行。
- `transfer_bind` 先完成身份转移与占位账号合并，最后执行业务数据转移，保证后续失败可回滚已完成的 mgmt 变更。
- 运行时转移通过 `db_registry.transaction_for("runtime")` 保证四张表原子提交/回滚，并在唯一冲突时按冲突键去重后重试。
- 逐表失败日志记录表名、异常码与 SQL 模板。

## Task List

- [x] Task 1: mgmt 业务表唯一约束冲突处理与失败日志
- [x] Task 2: `/api/auth/transfer-bind` 事务顺序与回滚
- [x] Task 3: runtime 业务数据转移事务原子性与冲突处理
- [x] Task 4: 补充冲突合并、幂等重试、运行时失败回滚测试

## Risks and Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| 去重误删目标账号数据 | High | 目标账号行优先保留，仅删除原账号冲突重复行 |
| 跨库事务无法回滚 runtime | High | runtime 使用独立事务并放在 mgmt 提交前执行 |
| 遗留唯一索引形态不同 | Med | 冲突时按规则逐条去重后重试 UPDATE |