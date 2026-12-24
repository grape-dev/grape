"""静态闸：唯一执行面 = Worker pull（文档 §10.22 / §10.23）。

守住三件事：
1. mgmt 侧不得有任何沙箱执行直连（get_adapter / create_sandbox / kill_sandbox /
   adapter.list_templates / DevBoxAdapter 探活）——白名单为 0 处。
   DevBox 凭据签发改为延迟校验：Provider pending + validate_credential Worker job
   （文档 §10.22.0 / §10.23.5），控制面不再调平台 API。
2. 执行面开关 PROBE_EXECUTOR / WORKER_ONLY_MANAGEMENT 已删除（固定 worker-only）。
3. scan/check/kill 的入口都走 job + 无执行器 409，不回落。
"""
from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 白名单已清空（2026-12-22）：DevBox 凭据签发不再直连平台；校验由 Worker 的
# validate_credential job 执行（§10.22.0）。任何新增直连都必须先改本用例。
_DEVBOX_ISSUE_ALLOWLIST: tuple = ()


def _py_files(rel_dir: str):
    base = os.path.join(ROOT, rel_dir)
    for dirpath, _dirs, files in os.walk(base):
        if "__pycache__" in dirpath:
            continue
        for name in sorted(files):
            if name.endswith(".py"):
                yield os.path.join(dirpath, name)


def _calls(patterns, allow_text=None):
    """在 mgmt 源码里找执行直连调用；返回 [(rel, lineno, line)]。"""
    hits = []
    for path in _py_files("src/domains/mgmt"):
        rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
        for lineno, line in enumerate(open(path, encoding="utf-8"), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            for pat in patterns:
                if re.search(pat, line):
                    if allow_text and allow_text in line:
                        continue
                    hits.append((rel, lineno, stripped[:160]))
    return hits


def test_no_control_plane_sandbox_execution_calls():
    hits = _calls([
        r"\.create_sandbox\(",
        r"\.kill_sandbox\(",
        r"\bget_adapter\(",
        r"adapter\.list_templates\(",
        r"DevBoxAdapter",
    ])
    assert hits == [], "mgmt 侧仍有沙箱执行直连:\n" + "\n".join(
        f"{r}:{n}: {t}" for r, n, t in hits)


def test_devbox_issuance_has_no_direct_platform_call():
    """DevBox 签发不再探活：全 mgmt 直连 0 处，白名单为空（只允许 0 处）。

    校验走 validate_credential Worker job（延迟校验）：Provider pending 落库后
    入队；无 Worker 时 job 保持 queued，不直连、不伪造成功。
    """
    assert _DEVBOX_ISSUE_ALLOWLIST == ()
    hits = _calls([
        r"\.list_templates\(",
        r"DevBoxAdapter",
        r"probe_cfg",
    ])
    assert hits == [], "DevBox 签发仍存在执行面直连:\n" + "\n".join(
        f"{r}:{n}: {t}" for r, n, t in hits)
    src = open(os.path.join(ROOT, "src/domains/mgmt/routes/devbox.py"),
               encoding="utf-8").read()
    assert "validate_cred" in src, "签发必须入队 validate_cred job"
    assert "无法 job 化" not in src, "旧的「无法 job 化」白名单理由必须删除"


def test_execution_switches_removed_from_src():
    bad = []
    for rel_dir in ("src/domains/mgmt", "src/api", "src/domains/runtime"):
        for path in _py_files(rel_dir):
            text = open(path, encoding="utf-8").read()
            if 'environ.get("PROBE_EXECUTOR"' in text or 'environ.get("WORKER_ONLY_MANAGEMENT"' in text:
                bad.append(os.path.relpath(path, ROOT).replace(os.sep, "/"))
    assert bad == [], f"执行面开关未删除（固定 worker-only）: {bad}"


def test_probe_executor_has_no_mgmt_path():
    import inspect

    import src.domains.mgmt.admin.global_workers_probe as probe
    src = inspect.getsource(probe)
    assert "create_sandbox(" not in src
    assert "build_provider(" not in src
    assert not hasattr(probe, "admin_probe_template")
    assert not hasattr(probe, "_run_probe_job")
    assert not hasattr(probe, "_start_next_probe_job")


def test_scan_and_check_are_jobized_with_409_gate():
    import inspect

    from src.domains.mgmt import job_submission
    from src.domains.mgmt.routes import settings

    for fn in (settings.scan_sandbox_templates, settings.check_sandbox_template):
        src = inspect.getsource(fn)
        assert "submit_worker_job" in src, f"{fn.__name__} 未走统一 Worker job 提交流程"
        assert "create_sandbox(" not in src
        assert "list_templates(" not in src
    submit_src = inspect.getsource(job_submission.JobSubmissionService.submit)
    assert submit_src.index("self._guard(") < submit_src.index("self._enqueue("), \
        "统一提交流程的执行器闸晚于作业入队"
    service_src = inspect.getsource(job_submission)
    assert "_require_worker_executor" in service_src, "统一提交流程缺无执行器 409 闸"
    assert "run_sandbox_worker_job" in service_src, "统一提交流程未下发 Worker job"
    assert job_submission.job_policy("scan").guard_error_code == "NO_SCAN_EXECUTOR"
    assert (job_submission.job_policy("check_template").guard_error_code
            == "NO_TEMPLATE_CHECK_EXECUTOR")
    assert not hasattr(settings, "_do_check_template")


def test_runtime_kill_has_no_provider_direct_call():
    import inspect

    import src.domains.runtime.routes.runtime as rr
    src = inspect.getsource(rr)
    assert "run_sandbox_worker_job" in src
    assert "provider.kill_sandbox(" not in src
    assert 'WORKER_ONLY_MANAGEMENT' not in src


def test_worker_pull_routes_are_registered():
    """路由装饰器守卫：重构/替换函数体不得把 @router.post 丢掉（静态测试会漏）。"""
    import ast
    import os

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    def _decorators(rel_path, fn_name):
        tree = ast.parse(open(os.path.join(root, rel_path), encoding="utf-8").read())
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn_name:
                return [ast.unparse(d) for d in node.decorator_list]
        raise AssertionError(f"{rel_path}: 缺少函数 {fn_name}")

    def _expect(rel_path, fn_name, needle):
        decos = _decorators(rel_path, fn_name)
        assert any(needle in d for d in decos), \
            f"{rel_path}:{fn_name} 路由装饰器缺失（期望含 {needle}，实际 {decos}）"

    tmpl = "src/domains/mgmt/admin/global_workers_templates.py"
    _expect(tmpl, "admin_publish_template", 'admin_global_template_publish')
    _expect(tmpl, "admin_create_scan_job", 'admin_global_scan_job_create')
    _expect(tmpl, "admin_scan_templates", 'admin_global_templates_scan')
    _expect(tmpl, "admin_get_scan_job", 'admin_global_scan_job_get')

    probe = "src/domains/mgmt/admin/global_workers_probe.py"
    _expect(probe, "admin_create_probe_job", 'admin_global_template_probe_job')

    jobs = "src/domains/mgmt/admin/global_workers_jobs.py"
    _expect(jobs, "admin_list_dead_letter_jobs", 'admin_global_worker_dead_letter_list')
    _expect(jobs, "admin_redrive_job", 'admin_global_worker_job_redrive')
    _expect(jobs, "admin_get_worker_job", 'admin_global_worker_job_get')

    runtime = "src/domains/runtime/routes/runtime.py"
    for fn in ("runtime_claim_probe_job", "runtime_heartbeat_probe_job",
               "runtime_report_probe_job"):
        _expect(runtime, fn, "router.post(")

    # mgmt 代执行 Probe 的路由必须不存在
    tree = ast.parse(open(os.path.join(root, probe), encoding="utf-8").read())
    probe_ops = [ast.unparse(d) for n in tree.body
                 if isinstance(n, ast.FunctionDef) for d in n.decorator_list]
    assert not any("admin_global_template_probe\"" in d for d in probe_ops), \
        "mgmt probe 执行路由必须已删除"
