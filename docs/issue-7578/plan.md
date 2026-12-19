# Plan: Issue #7578

> This doc contains no real IP, domain, password, account or token.

## 改动

1. `scripts/check_declared_deps.py`（新）
   - 期望模块集派生：`pyproject.toml` 的 `[project].dependencies`（core 组）与
     `[project.optional-dependencies].worker` ∪ `requirements-worker.txt`（worker 组）。
   - `DIST_IMPORT_NAMES`：只登记分发名与模块名不一致的包（`python-jose→jose`、`pyyaml→yaml`、
     `python-multipart→multipart`、`SQLAlchemy` 类默认归一、`devbox-sdk→devbox_sdk`、
     `opentelemetry-*→点号模块` 等）；未登记的按 PEP 503 归一后直接探测。
   - 探测用 `importlib.util.find_spec`（只问「装没装」，不执行模块、不触发注册副作用）。
   - `ruff` 不计入运行期模块集：它是 F811 门禁的 CLI 工具，缺席由 check-all 的 SKIP 语义承接。
   - 缺失 → 打印分组缺失清单 + `pip install` 建议，rc=1；清单读不出 rc=2。
   - `--check-install-scripts`：`install-worker.sh` 的 `WORKER_DEPS` 必须覆盖 pyproject `[worker]`
     extra（回归守卫；`requirements-worker.txt` 不参与——它是 pip 直装通道，合法携带离线 wheel 集
     不覆盖的 otel/openpyxl/SQLAlchemy）。
2. `scripts/doctor.py::check_core_deps`：用同一派生取 core 组判定；预检脚本/清单不可读时退回原硬列表。
3. `scripts/check-all.sh`：PY 选定后立刻跑预检（含安装脚本断言），缺失即 `exit 1`。
4. `tests/runtime/test_issue_5009_health_check_reason.py`：模块级 `from cubesandbox import ApiError`
   前加 `pytest.importorskip`，SDK 缺席只 skip 本模块。
5. `tests/scripts/test_check_declared_deps.py`：清单解析（分发名→import 名）、缺失判定 + pip 建议、
   CLI 退出码、安装脚本一致性守卫。

## 为什么不是「装齐再跑」

把装包写进门禁等于让门禁自己改环境，root/网络/镜像都会失败在半路且没有回执。预检只做「声明 vs 现状」
的对账：缺失立刻可读地指出包名与安装命令，环境安装仍归运维，入口与本仓解耦。

## 验证

- `python3 scripts/check_declared_deps.py` 在本机 → 列出缺失（本机缺 `croniter`）并 rc=1；
  屏蔽 `cubesandbox` 后复跑 → 缺失清单首条为 `cubesandbox`，建议含 `pip install cubesandbox>=0.7`。
- `python3 -m pytest tests/scripts/test_check_declared_deps.py` → 全绿（改造前红）。
- 屏蔽 `cubesandbox` 后 `python3 -m pytest tests/runtime/test_issue_5009_health_check_reason.py` →
  skipped 而非 collection error。
- `python3 -m pytest tests/kernel tests/scripts tests/runtime/test_issue_5009_health_check_reason.py -q` → 回归。