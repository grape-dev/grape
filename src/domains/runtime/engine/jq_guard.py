"""运行时 jq 可用性探针（Issue #6422）。

背景：技能链路（coding-runbook Step 0/7、grape-test-coding 的 CASES 判定）普遍以
``| jq -r ...`` 提取字段。运行时镜像的 ``/usr/bin/jq`` 可能是仅 ``exit 3`` 的占位桩，
非零退出未被上报，链路静默取空并引发下游失败（PR_HEAD 为空 → fetch invalid refspec）。
本模块在 worker 启动期实测 ``jq --version`` 与一次最小取值，把「jq 不可用」变成
可见告警。

判据是**实跑**而非 ``which``：exit-3 桩在 ``which`` 下同样命中，只查存在性测不出桩。
探针 warn-only，不阻断 worker 启动；结果进进程内 TTL 缓存，避免每次取值重复起子进程。

本模块是「jq 可用」判据的唯一实现：构建期（``deploy/Dockerfile``）与安装期
（``scripts/install-worker.sh``）都复用本模块，而不是各写一份 ``--version`` 加最小取值
的断言。两处各写一份时，探针输入或期望值一改就只剩一处生效，判据静默分叉
（PR #3427 复审 F2 / REQ-D14）。``python3 -m src.domains.runtime.engine.jq_guard``
即同一判据的命令行入口，退出码 0 可用、1 不可用。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

__all__ = ["CONTRACT_ARGJSON_EXPR", "CONTRACT_ARGJSON_VALUE", "CONTRACT_SLURPFILE_EXPR",
           "CONTRACT_SLURPFILE_NEGATIVE", "CONTRACT_SLURPFILE_TARGET", "CONTRACT_SLURPFILE_WANT",
           "CONTRACT_UNKNOWN_OPTION", "PROBE_EXPECTED", "PROBE_INPUT", "STATUS_OK",
           "STATUS_UNAVAILABLE", "check", "contract_probe", "main", "probe", "warning_text"]

STATUS_OK = "ok"
STATUS_UNAVAILABLE = "unavailable"

#: 最小取值探测：jq 必须把这行 JSON 的字段还原成 1。
PROBE_INPUT = '{"a":1}'
PROBE_EXPECTED = "1"

CONTRACT_SLURPFILE_WANT = '{"number": 1, "title": "demo", "labels": ["auto-pr"]}'
CONTRACT_SLURPFILE_TARGET = '{"number": 1, "title": "demo", "labels": ["auto-pr"]}'
CONTRACT_SLURPFILE_NEGATIVE = '{"number": 1, "title": "other", "labels": ["auto-pr"]}'
CONTRACT_SLURPFILE_EXPR = (
    'has("number") and .title == $want[0].title and .number == $want[0].number'
    ' and .labels == $want[0].labels'
)
CONTRACT_ARGJSON_VALUE = '{"a": 1}'
CONTRACT_ARGJSON_EXPR = "$want.a == 1"
CONTRACT_UNKNOWN_OPTION = "--grape-unsupported-jq-option"

# 来源=五源登记：<undecided: 需要 jq --version 与 jq -r .a 在目标 worker 镜像上的 P99 耗时测量>。
# INSUFFICIENT DATA TO VERIFY。当前值仅作安全兼容默认（防探针挂住启动），可被
# GRAPE_JQ_PROBE_TIMEOUT_S 覆盖；登记见 docs/issue-6422/pending-values.md。
DEFAULT_PROBE_TIMEOUT = 5.0
# 来源=五源登记：<undecided: 需要 worker 运行期 jq 可用性变化/探测频率的测量>。
# INSUFFICIENT DATA TO VERIFY。当前值仅作安全兼容默认（避免每次取值重复起子进程），可被
# GRAPE_JQ_PROBE_TTL 覆盖；登记见 docs/issue-6422/pending-values.md。
DEFAULT_PROBE_TTL = 300.0

_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()


def _probe_timeout() -> float:
    raw = (os.environ.get("GRAPE_JQ_PROBE_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_PROBE_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_PROBE_TIMEOUT
    return value if value > 0 else DEFAULT_PROBE_TIMEOUT


def _probe_ttl() -> float:
    raw = (os.environ.get("GRAPE_JQ_PROBE_TTL") or "").strip()
    if not raw:
        return DEFAULT_PROBE_TTL
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_PROBE_TTL
    return value if value >= 0 else DEFAULT_PROBE_TTL


def _result(status: str, *, executable: str = "", version: str = "",
            reason: str = "", exit_code: int | None = None,
            stderr: str = "") -> dict:
    return {"status": status, "executable": executable, "version": version,
            "reason": reason, "exit_code": exit_code, "stderr": stderr}


def probe(which=None, run=None, timeout: float | None = None) -> dict:
    """实测 jq 可用性，返回结构化结果（不抛异常）。

    - ``which``/``run`` 可注入（测试替身），默认 ``shutil.which``/``subprocess.run``；
    - 三段判据依次为：命令能解析、``--version`` 退出码 0 且输出非空、
      ``-r .a`` 对 ``{"a":1}`` 输出 ``1``。任一不满足即 ``unavailable``。
    """
    timeout = _probe_timeout() if timeout is None else timeout
    resolver = which or shutil.which
    runner = run or subprocess.run
    try:
        executable = str(resolver("jq") or "")
    except Exception as exc:  # noqa: BLE001 - 探针自身故障：判不可用但保留原因
        return _result(STATUS_UNAVAILABLE,
                       reason=f"jq probe error: {type(exc).__name__}: {exc}"[:240])
    if not executable:
        return _result(STATUS_UNAVAILABLE, reason="jq not found in PATH")

    try:
        ver = runner([executable, "--version"], capture_output=True, text=True,
                     timeout=timeout)
    except subprocess.TimeoutExpired:
        return _result(STATUS_UNAVAILABLE, executable=executable,
                       reason=f"jq --version timed out after {timeout:g}s")
    except Exception as exc:  # noqa: BLE001 - 无执行权限/二进制损坏等
        return _result(STATUS_UNAVAILABLE, executable=executable,
                       reason=f"jq --version failed: {type(exc).__name__}: {exc}"[:240])

    returncode = int(getattr(ver, "returncode", -1))
    version = ((getattr(ver, "stdout", "") or "").strip()
               or (getattr(ver, "stderr", "") or "").strip())
    if returncode != 0:
        return _result(STATUS_UNAVAILABLE, executable=executable, version=version,
                       reason=f"jq --version exited {returncode}",
                       exit_code=returncode,
                       stderr=(getattr(ver, "stderr", "") or "").strip()[:240])
    if not version:
        return _result(STATUS_UNAVAILABLE, executable=executable, exit_code=0,
                       reason="jq --version produced empty output")

    try:
        out = runner([executable, "-r", ".a"], input=PROBE_INPUT,
                     capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return _result(STATUS_UNAVAILABLE, executable=executable, version=version,
                       reason=f"jq -r .a timed out after {timeout:g}s")
    except Exception as exc:  # noqa: BLE001
        return _result(STATUS_UNAVAILABLE, executable=executable, version=version,
                       reason=f"jq -r .a failed: {type(exc).__name__}: {exc}"[:240])

    returncode = int(getattr(out, "returncode", -1))
    got = (getattr(out, "stdout", "") or "").strip()
    if returncode != 0:
        return _result(STATUS_UNAVAILABLE, executable=executable, version=version,
                       reason=f"jq -r .a exited {returncode}", exit_code=returncode,
                       stderr=(getattr(out, "stderr", "") or "").strip()[:240])
    if got != PROBE_EXPECTED:
        return _result(STATUS_UNAVAILABLE, executable=executable, version=version,
                       exit_code=0,
                       reason=f"jq -r .a returned {got!r} (expected {PROBE_EXPECTED!r})")
    return _result(STATUS_OK, executable=executable, version=version, exit_code=0)


def _contract_invoke(runner, args, timeout):
    try:
        out = runner(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout:g}s"
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"[:240]
    return out, None


def _python_slurp_match(want, target):
    return bool(
        isinstance(target, dict)
        and "number" in target
        and target.get("title") == want.get("title")
        and target.get("number") == want.get("number")
        and target.get("labels") == want.get("labels")
    )


def contract_probe(which=None, run=None, timeout=None) -> dict:
    """完整 jq 能力契约探针：基础可用 + --slurpfile / --argjson / 未知选项语义。"""
    base = probe(which=which, run=run, timeout=timeout)
    if base.get("status") != STATUS_OK:
        return base
    timeout = _probe_timeout() if timeout is None else timeout
    runner = run or subprocess.run
    exe = base.get("executable", "")
    version = base.get("version", "")

    def _fail(reason, exit_code=None, stderr=""):
        return _result(STATUS_UNAVAILABLE, executable=exe, version=version,
                       reason=reason, exit_code=exit_code, stderr=stderr)

    with tempfile.TemporaryDirectory(prefix="grape-jq-contract-") as tmp:
        want_path = os.path.join(tmp, "want.json")
        target_path = os.path.join(tmp, "target.json")
        negative_path = os.path.join(tmp, "negative.json")
        payloads = (
            (want_path, CONTRACT_SLURPFILE_WANT),
            (target_path, CONTRACT_SLURPFILE_TARGET),
            (negative_path, CONTRACT_SLURPFILE_NEGATIVE),
        )
        for path, payload in payloads:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(payload)
        want = json.loads(CONTRACT_SLURPFILE_WANT)
        cases = (
            (target_path, CONTRACT_SLURPFILE_TARGET),
            (negative_path, CONTRACT_SLURPFILE_NEGATIVE),
        )
        for target_file, target_payload in cases:
            expected_rc = 0 if _python_slurp_match(want, json.loads(target_payload)) else 1
            out, err = _contract_invoke(
                runner,
                [exe, "-e", "--slurpfile", "want", want_path, CONTRACT_SLURPFILE_EXPR, target_file],
                timeout,
            )
            if err:
                return _fail(f"jq --slurpfile {err}")
            rc = int(getattr(out, "returncode", -1))
            if rc != expected_rc:
                return _fail(
                    f"jq --slurpfile exited {rc} (python json.load expected {expected_rc})",
                    exit_code=rc,
                    stderr=(getattr(out, "stderr", "") or "").strip()[:240],
                )

        out, err = _contract_invoke(
            runner,
            [exe, "-n", "-e", "--argjson", "want", CONTRACT_ARGJSON_VALUE, CONTRACT_ARGJSON_EXPR],
            timeout,
        )
        if err:
            return _fail(f"jq --argjson {err}")
        rc = int(getattr(out, "returncode", -1))
        if rc != 0:
            return _fail(f"jq --argjson exited {rc}", exit_code=rc,
                         stderr=(getattr(out, "stderr", "") or "").strip()[:240])

        out, err = _contract_invoke(
            runner, [exe, CONTRACT_UNKNOWN_OPTION, "-n", "."], timeout)
        if err:
            return _fail(f"jq unknown option probe {err}")
        rc = int(getattr(out, "returncode", -1))
        text = ((getattr(out, "stdout", "") or "") + "\n"
                + (getattr(out, "stderr", "") or ""))
        stderr_text = (getattr(out, "stderr", "") or "").strip()[:240]
        if rc == 0:
            return _fail("jq accepted unsupported option (expected non-zero exit)",
                         exit_code=0, stderr=stderr_text)
        if "Traceback" in text:
            return _fail("jq unsupported option produced Traceback",
                         exit_code=rc, stderr=stderr_text)
    return _result(STATUS_OK, executable=exe, version=version, exit_code=0)


def warning_text(result: dict) -> str:
    """jq 不可用的显式告警（含探测到的退出码与可执行修复建议）。"""
    reason = result.get("reason") or "jq unavailable"
    exit_code = result.get("exit_code")
    code_part = f"（exit={exit_code}）" if exit_code is not None else ""
    return (
        f"jq unavailable: {reason}{code_part}。"
        f"技能链路中以 `jq -r` 取字段会静默返回空值（如 PR_HEAD 为空 → fetch invalid refspec），"
        f"请安装真实 jq 后复验 `jq --version` 与 `echo '{PROBE_INPUT}' | jq -r .a`；"
        f"修复命令：`sudo apt-get install -y jq` / `sudo yum install -y jq` / `sudo apk add jq`。"
        f"临时替代：CLI 用 `--json-out` 直出字段，或改用 python3 等价解析。"
    )


def _cached_probe(force: bool = False, probe_fn=None) -> dict:
    """进程级全局缓存（key 固定为 jq，TTL 内复用）。"""
    now = time.monotonic()
    ttl = _probe_ttl()
    if not force:
        with _CACHE_LOCK:
            cached = _CACHE.get("jq")
            if cached and now - cached[0] < ttl:
                return dict(cached[1])
    result = (probe_fn or probe)()
    with _CACHE_LOCK:
        _CACHE["jq"] = (now, dict(result))
    return result


def check(log=None, probe_fn=None, force: bool = False) -> dict:
    """启动钩子：探测 jq，不可用时通过 ``log`` 输出显式告警（不抛异常、不阻断启动）。

    返回 ``{"status": "ok"|"unavailable", ...}``；不可用结果额外带 ``detail`` = 告警文案。
    """
    say = log or (lambda msg: None)
    try:
        result = _cached_probe(force=force, probe_fn=probe_fn)
    except Exception as exc:  # noqa: BLE001 - 自检自身失败不得影响 worker 启动
        detail = f"jq 自检跳过（探针异常：{type(exc).__name__}: {exc}）"
        say(detail)
        return _result(STATUS_UNAVAILABLE, reason=detail[:240])
    if result.get("status") == STATUS_OK:
        return result
    detail = warning_text(result)
    say(detail)
    return {**result, "detail": detail}


def main(argv=None) -> int:
    """命令行入口：默认基础可用性，`--contract` 跑完整能力契约（构建期/发布门禁）。"""
    args = list(sys.argv[1:] if argv is None else argv)
    result = contract_probe() if "--contract" in args else probe()
    if result.get("status") == STATUS_OK:
        print(f"jq usable: {result.get('version')} ({result.get('executable')})")
        return 0
    print(warning_text(result), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
