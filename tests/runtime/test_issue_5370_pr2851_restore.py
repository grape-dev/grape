"""Issue #5370：PR #2851 换基恢复项的守卫（CS4-09 / F1②）。

dev 侧 #2879 落地 #5370 时未携带 PR #2851 QA 裁决过的两项整改，本 PR 换基后补回：

- **CS4-09（双轨第 4 轮 Required）**：收尾路径的 ``detect_codearts_write_denied``
  内部最多 4 次同步 ``subprocess.run``（单次超时 10s），直接在事件循环里跑最坏
  阻塞 ~40s——并发 20/心跳 15s 同循环全被拖住。必须 ``await asyncio.to_thread``
  卸载，fail-closed 语义不变（异常仍回落 False）。
- **F1②（架构第 4 轮）**：worker 上报 ``write_denied`` 的主要路径
  （``complete_task`` 经 ``codearts_write_denied_result`` 改判）此前不产生计数——
  master 侧按判定单点自增 ``grape_codearts_write_denied_total``，灰度期才能量化
  止损效果（detect 工作区探测路径另有埋点，两条路径不等价、不可互替）。
"""
import inspect


def test_agent_offloads_write_denied_detection_to_thread():
    """CS4-09 源级守卫：detect_codearts_write_denied 必须经 asyncio.to_thread 卸载。"""
    from src.domains.runtime.engine import agent
    src = inspect.getsource(agent)
    # dev 版（#2879）在 coding 门内先做 PR 订阅豁免——以判定函数的收尾调用点为锚
    i = src.find("detect_codearts_write_denied")
    assert i > 0
    block = src[i:i + 700]
    assert "asyncio.to_thread" in block, \
        "写拒绝判定含同步 subprocess，必须卸载到线程池（最坏 ~40s 不得阻塞事件循环）"
    assert "await asyncio.to_thread(" in src, "to_thread 卸载必须真实生效"


def test_master_write_denied_result_bumps_counter(monkeypatch):
    """F1②：服务端改判（complete_task 的 _wd_failed 分支唯一入口）必须自增计数。"""
    import types

    from src.domains.runtime.engine import delivery_verify as dv
    calls = []
    monkeypatch.setattr(dv, "_codearts_write_denied_total",
                        types.SimpleNamespace(inc=lambda: calls.append(1)))
    dv.codearts_write_denied_result()
    assert calls, "worker 上报 write_denied 的改判路径必须产生计数"


def test_detect_path_keeps_its_own_counter_call():
    """detect 工作区探测路径的既有埋点不因 F1② 单点补自增而双计（两处口径分离）。"""
    from src.domains.runtime.engine import delivery_verify as dv
    src = inspect.getsource(dv.detect_codearts_write_denied)
    assert "_bump_codearts_write_denied_metric()" in src
    src2 = inspect.getsource(dv.codearts_write_denied_result)
    assert "_bump_codearts_write_denied_metric()" in src2
