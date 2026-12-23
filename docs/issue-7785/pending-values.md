# Issue #7785 Pending Values

- `src/domains/runtime/engine/repogit.py` 中 `_GIT_CONFIG_TIMEOUT`（15s）、`_REV_PARSE_TIMEOUT`（15s）、`_LS_REMOTE_TIMEOUT`（30s）的实测延迟分布仍为 `<undecided>`：5 源测量待执行；当前值沿用本地 warm cache 与跨洲网络经验值。
