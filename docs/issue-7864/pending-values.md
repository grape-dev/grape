# Pending Values: Issue #7864

`_BRANCHES_FETCH_WORKERS = 5`（`src/domains/mgmt/routes/scenes.py`）命中经验值 + 复核条件：

- 五源：厂商/标准/业务要求均未指定分支拉取并发；经验值为 5，与分支分页上限 20 及上游单次 300~800ms 实测同量级。
- 复核条件：上线后观察 GitCode 分支接口限流/错误率；若 5xx/429 升高则降至 3，若高分支仓仍为长尾则可上调到 8 并复测 p95。
