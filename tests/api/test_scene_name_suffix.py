"""前端纯函数 nextSceneName 的行为用例（Node 执行，不引入 JS 测试框架）。"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MODULE = REPO / "src" / "api" / "frontend" / "app" / "src" / "lib" / "scene-name.js"


def _run(cases):
    script = (
        "import(%s).then(function(m){"
        "var cases=%s;"
        "console.log(JSON.stringify(cases.map(function(c){"
        "return m.nextSceneName(c[0],c[1],{suffix:'（副本）',suffixN:'（副本 {n}）',limit:c[2]||20});"
        "})));"
        "});"
    ) % (json.dumps(MODULE.as_uri()), json.dumps(cases, ensure_ascii=False))
    out = subprocess.run(["node", "--input-type=module", "-e", script],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip())


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_next_scene_name_behavior():
    got = _run([
        ["通用开发", [], 20],
        ["通用开发", ["通用开发"], 20],
        ["通用开发", ["通用开发", "通用开发（副本）"], 20],
        ["通用开发", ["通用开发", "通用开发（副本）"], 1],   # 阶梯用尽 → 空串
        ["", [], 20],
    ])
    assert got == ["通用开发", "通用开发（副本）", "通用开发（副本 2）", "", ""]