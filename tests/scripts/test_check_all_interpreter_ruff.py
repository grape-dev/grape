"""Issue #6518：`scripts/check-all.sh` 解释器探测叠加 ruff + F811 退出码分类。

check-all.sh 主体不可整跑（F811 之前有大量其他守卫），可执行行为封装在
`>>> …:begin / <<< …:end` 标记段内的两个函数中，本套用例按标记提取后在
受控 bash 环境里执行：

1. 解释器选择偏好 fastapi+ruff 齐备者；无齐备者退回 fastapi-only（与旧口径等价）；
   全缺时输出为空（上游 fail-loud 兜底不变）。
2. F811 退出码分类：0=PASS、2=醒目 SKIP 并继续（rc=0）、1=失败（rc=1）。
"""
from __future__ import annotations

import os
import stat
import subprocess
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent
_SCRIPT = _REPO / "scripts" / "check-all.sh"


def _extract_segment(begin: str, end: str) -> str:
    """从 check-all.sh 提取标记段（含标记行），交 bash eval 执行。"""
    text = _SCRIPT.read_text(encoding="utf-8")
    i = text.index(begin)
    j = text.index(end) + len(end)
    return text[i:j]


def _make_fake_python(directory: Path, name: str, *, fastapi: bool, ruff: bool) -> str:
    """假解释器：按参数回放 `-c "import fastapi"` 与 `-m ruff --version` 的探测结果。"""
    path = directory / name
    body = f"""#!/bin/sh
if [ "$1" = "-c" ]; then exit {0 if fastapi else 1}; fi
if [ "$1" = "-m" ] && [ "$2" = "ruff" ]; then exit {0 if ruff else 1}; fi
exit 1
"""
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _run_bash(snippet: str, script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                         env={**os.environ, "SEG": snippet}, timeout=60)


class TestInterpreterPicksRuffCapableCandidate:
    SNIPPET = _extract_segment("# >>> pick-python:begin", "# <<< pick-python:end")

    def test_prefers_candidate_with_fastapi_and_ruff(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            deploy = _make_fake_python(d, "deploy", fastapi=True, ruff=False)
            full = _make_fake_python(d, "full", fastapi=True, ruff=True)
            proc = _run_bash(self.SNIPPET, 'eval "$SEG"; _gr_pick "%s" "%s"' % (deploy, full))
        assert proc.stdout.strip() == full

    def test_falls_back_to_fastapi_only_when_no_ruff_anywhere(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            deploy = _make_fake_python(d, "deploy", fastapi=True, ruff=False)
            proc = _run_bash(self.SNIPPET, 'eval "$SEG"; _gr_pick "%s"' % deploy)
        assert proc.stdout.strip() == deploy

    def test_skips_candidate_without_fastapi_even_if_ruff(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            broken = _make_fake_python(d, "broken", fastapi=False, ruff=True)
            usable = _make_fake_python(d, "usable", fastapi=True, ruff=False)
            proc = _run_bash(self.SNIPPET, 'eval "$SEG"; _gr_pick "%s" "%s"' % (broken, usable))
        assert proc.stdout.strip() == usable

    def test_no_usable_candidate_yields_empty(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            bare = _make_fake_python(d, "bare", fastapi=False, ruff=False)
            proc = _run_bash(self.SNIPPET, 'eval "$SEG"; _gr_pick "%s"' % bare)
        assert proc.stdout.strip() == ""


class TestF811ExitCodeClassification:
    SNIPPET = _extract_segment("# >>> f811-classify:begin", "# <<< f811-classify:end")

    def test_zero_passes_silently(self):
        proc = _run_bash(self.SNIPPET, 'eval "$SEG"; _gr_f811_classify 0')
        assert proc.returncode == 0
        assert proc.stdout.strip() == ""

    def test_exit_two_records_skip_and_continues(self):
        proc = _run_bash(self.SNIPPET, 'eval "$SEG"; _gr_f811_classify 2')
        assert proc.returncode == 0
        assert "[SKIP]" in proc.stdout
        assert "环境缺失" in proc.stdout

    def test_exit_one_fails_closed(self):
        proc = _run_bash(self.SNIPPET, 'eval "$SEG"; _gr_f811_classify 1 || exit 9')
        assert proc.returncode == 9

    def test_other_codes_fail_too(self):
        proc = _run_bash(self.SNIPPET, 'eval "$SEG"; _gr_f811_classify 3 || exit 9')
        assert proc.returncode == 9


class TestCheckAllWiresFunctions:
    def test_selection_loop_uses_pick_and_f811_step_classifies(self):
        """主体装配：解释器选择走 _gr_pick（fastapi+ruff 双探测），F811 步骤按退出码分类。"""
        text = _SCRIPT.read_text(encoding="utf-8")
        assert "_gr_pick" in text
        assert '"${GRAPE_PYTHON:-}"' in text
        assert "scripts/check_f811.py" in text
        assert "_gr_f811_classify" in text
        # 旧的单探测口径（只看 fastapi 即选中）不应再作为唯一判据
        assert 'if "$_cand" -c "import fastapi" >/dev/null 2>&1; then PY="$_cand"; break; fi' not in text
