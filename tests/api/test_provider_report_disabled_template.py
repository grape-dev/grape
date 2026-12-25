import inspect


def _report_src() -> str:
    from src.domains.runtime.routes import runtime as rt
    return inspect.getsource(rt.sandbox_provider_report)


def test_report_reads_template_enabled():
    src = _report_src()
    assert "SELECT id, enabled FROM grape_t_sandbox_templates" in src, \
        "provider-report 必须读取 grape_t_sandbox_templates.enabled（F14：禁用传导）"


def test_report_offlines_disabled_template_engines():
    src = _report_src()
    assert "UPDATE agent_runtimes SET status='offline'" in src and \
           "runtime_type='cloud' AND provider_id=? AND template_id=?" in src, \
        "禁用模板必须下线绑定云引擎行（凭据卡/引擎卡同步的数据源根因）"
    assert "UPDATE grape_t_engine_template_binding SET status='disabled'" in src, \
        "禁用模板 binding 应降级 disabled（manual 语义不受影响——只降 detected/空状态）"


def test_disabled_branch_skips_engine_upsert():
    src = _report_src()
    disabled_idx = src.find("UPDATE agent_runtimes SET status='offline'")
    continue_idx = src.find("continue", disabled_idx)
    registry_idx = src.find("ENGINE_REGISTRY", disabled_idx)
    assert disabled_idx != -1 and continue_idx != -1 and registry_idx != -1
    assert continue_idx < registry_idx, "禁用分支须在引擎白名单循环前 continue"
