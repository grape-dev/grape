from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "src" / "domains" / "runtime" / "engine" / "cloud_worker.py"
ROUTES = ROOT / "src" / "domains" / "runtime" / "routes" / "runtime.py"


def _worker_src() -> str:
    return WORKER.read_text(encoding="utf-8")


def _routes_src() -> str:
    return ROUTES.read_text(encoding="utf-8")


def _report_branch(src: str) -> str:
    start = src.find("_rep = await client.sandbox_provider_report(")
    assert start != -1, "cloud_worker 不再调用 sandbox_provider_report"
    end = src.find("return _failed", start)
    assert end != -1, "report 分支缺少 return _failed"
    return src[start:end]


def test_empty_report_response_is_counted_as_pending():
    seg = _report_branch(_worker_src())
    assert 'if _rep and _rep.get("status", "ok") == "ok":' in seg, \
        "成功判据须看 status（仅判非空会把降级 200 体当成功）"
    assert "did not succeed" in seg, "失败响应缺少显式 WARNING"
    else_start = seg.find("else:")
    except_start = seg.find("except Exception as _re:")
    assert else_start != -1 and except_start > else_start, "空响应分支或其后 except 分支缺失"
    empty_branch = seg[else_start:except_start]
    assert "did not succeed" in empty_branch, "WARNING 不在失败分支内"
    assert "_failed += 1" in empty_branch, "空响应必须计入 pending（否则重试循环首轮即退出）"


def test_report_exception_is_counted_as_pending():
    seg = _report_branch(_worker_src())
    except_side = seg[seg.find("except Exception as _re:"):]
    assert "_failed += 1" in except_side, "上报异常必须计入 pending，不能只打日志"


def test_task_env_failure_returns_explicit_missing_marker():
    src = _routes_src()
    idx = src.find("task_env: env assembly failed")
    assert idx != -1, "task_env 的 LLM 凭据异常分支缺失"
    tail = src[idx:]
    branch = tail[: tail.find("return {\"env\": env}")]
    assert '"llm_cred_missing": True' in branch, \
        "凭据读取失败必须返回显式 llm_cred_missing（不能再回空 env）"
    assert '"llm_cred_source": "env_error"' in branch, \
        "失败来源需与「用户确实没配凭据」区分（env_error，而非 user/repo/error）"
    assert "任务环境准备失败" in branch, "提示需中性描述（本块涵盖取任务/场景/凭据多步）"
    hint_lines = [ln for ln in branch.splitlines() if "llm_cred_hint" in ln]
    assert hint_lines, "异常分支缺少 llm_cred_hint"
    for ln in hint_lines:
        assert "_e" not in ln, f"用户可见提示回显了原始异常：{ln.strip()}"
