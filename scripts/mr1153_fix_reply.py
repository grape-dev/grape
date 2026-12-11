"""复核 MR 1153 刷新状态，并回帖整改说明。"""
import json
import os
import urllib.request

TOK = os.environ["TOK"]
BASE = "https://api.gitcode.com/api/v5/repos/grape-dev/grape"
N = os.environ.get("MR", "1153")
POST = os.environ.get("POST", "0") == "1"

BODY = """## 架构守护整改回复（F1 BLOCKED / F2-F4 Informational）

### F1（BLOCKED）worker MANIFEST 漏列 `src/service_diagnostics.py` —— 已修
- 复现：按 head 重建包并解压后，干净子进程 `import src.prompt_builder` → `ModuleNotFoundError: No module named 'src.service_diagnostics'`（与本报告一致）。
- 修法（commit `05307144d`）：
  1. `src/worker_package.py` MANIFEST 增列 `src/service_diagnostics.py`（纯 stdlib 单文件，随包下发无副作用）；
  2. `tests/test_worker_package.py::test_worker_package_import_closure` 的子进程导入清单增加 `import src.prompt_builder`，堵住原守卫只导 config/agent/otel 的盲区。
- 验证：本 head 重建包 → 解压 → 子进程 `import src.config` + `import src.runtime.agent` + `import src.observability.otel` + `import src.prompt_builder` 全部通过（输出 `PROMPT_OK`）；包内存在 `src/service_diagnostics.py`。
- 回归：`pytest tests/test_worker_package.py tests/test_issue_1858_service_base_url.py tests/test_issue_1731_business_api_probe.py tests/test_issue_1577_server_url_split.py` → 106 passed（含打包闭包守卫实际重建包）。
- 残余风险披露：worker 侧 `VCS_API_BASE` / `vcs_name` 注入此前为静默降级，修复后恢复；若后续再给包内模块加顶层 import，需同步 MANIFEST（本次已把该闭包纳入 CI 守卫）。

### F2（Informational）qa_gate 关联 PR 链接对 gitlab 仓库指向错误域名 —— 未在本 PR 修
- 目前平台托管主路径是 gitcode/github；修 gitlab 需要拿到 provider instance URL（`VcsApiClient` 侧配置），属独立改动面，另开单处理。
- 影响面确认：仅标注评论里的链接可点性，不影响门禁判定与合入。

### F3（Informational）A2A 下游判定对历史空 scene_id 行按通配匹配 —— 保留（有意为之）
- 存量空 scene_id 事件行是 #1770 之前的历史形态；本次已为新增事件持久化 scene_id。对历史行保持通配匹配是兼容性妥协，`force=true` 可越过，且只在活跃期内生效。
- 若改为严格匹配，历史行会直接失去拦截能力（等于静默放开），故不改。

### F4（Informational）QA 结论门禁在无结构化产出时依赖文本启发式 —— 备查
- 已优先消费 `structured_output.conclusion`，文本解析为兜底且 fail-open（不可判定不拦）；本轮已按真实结论文本补测（否定语境、部分通过、英文助动词）。
- 后续建议推 qa 侧强制产出结构化 conclusion，平台侧不再需要文本词表。

### 修订后的门禁预期
F1 已消除，本次 head 变更仅 2 个文件（MANIFEST + 守卫测试），无新增特性面改动。请复审后重新判定。"""


def call(url, payload=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "PRIVATE-TOKEN": TOK, "Content-Type": "application/json"},
        method=method or ("POST" if data else "GET"))
    return json.load(urllib.request.urlopen(req, timeout=120))


d = call(f"{BASE}/pulls/{N}")
head = d.get("head")
sha = head.get("sha") if isinstance(head, dict) else head
print("head sha:", sha)
ms = d.get("mergeable_state") or {}
print("conflict/non_ff/ci/mr_state:",
      ms.get("conflict_passed"), ms.get("non_ff_passed"),
      ms.get("ci_state_passed"), ms.get("mr_state_passed"),
      "| approval:", ms.get("approval_reviewers_required_passed"),
      "| state:", ms.get("state"))
files = call(f"{BASE}/pulls/{N}/files?per_page=100")
names = sorted(f.get("filename") for f in files)
print("files:", len(names))
print("  worker_package.py:", "src/worker_package.py" in names,
      "| test_worker_package.py:", "tests/test_worker_package.py" in names)

if POST:
    before = len(call(f"{BASE}/pulls/{N}/comments?per_page=100"))
    r = call(f"{BASE}/pulls/{N}/comments", {"body": BODY})
    after = call(f"{BASE}/pulls/{N}/comments?per_page=100")
    print("comment posted:", bool(r), "| comments before/after:", before, len(after))
    print("new comment id:", (r or {}).get("id"))