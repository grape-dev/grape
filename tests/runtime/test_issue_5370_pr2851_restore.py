import inspect


def test_agent_offloads_write_denied_detection_to_thread():
    from src.domains.runtime.engine import agent
    src = inspect.getsource(agent)
    i = src.find("detect_codearts_write_denied")
    assert i > 0
    block = src[i:i + 700]
    assert "asyncio.to_thread" in block, \
        "写拒绝判定含同步 subprocess，必须卸载到线程池（最坏 ~40s 不得阻塞事件循环）"
    assert "await asyncio.to_thread(" in src, "to_thread 卸载必须真实生效"


def test_master_write_denied_result_bumps_counter(monkeypatch):
    import types

    from src.domains.runtime.engine import delivery_verify as dv
    calls = []
    monkeypatch.setattr(dv, "_codearts_write_denied_total",
                        types.SimpleNamespace(inc=lambda: calls.append(1)))
    dv.codearts_write_denied_result()
    assert calls, "worker 上报 write_denied 的改判路径必须产生计数"


def test_detect_path_keeps_its_own_counter_call():
    from src.domains.runtime.engine import delivery_verify as dv
    src = inspect.getsource(dv.detect_codearts_write_denied)
    assert "_bump_codearts_write_denied_metric()" in src
    src2 = inspect.getsource(dv.codearts_write_denied_result)
    assert "_bump_codearts_write_denied_metric()" in src2
