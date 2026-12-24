"""Issue #7158：`-` 开头 prompt 的 argv 归一与失败取证的 argv。

复现：88-sandbox 上 `opencode run` 的 message 为空时只打印 usage 并 exit=1
（seq=265421）。三条入参路径要分开验证：hermes 的选项值、codearts 的位置参数、
opencode 的 stdin——前两条经 `prompt_argv` 归一，第三条根本不进 argv。

本套件用一个按同一解析规则拒绝 `-` 开头 token 的假 CLI，证明「归一的 argv 被
接受、直传的 argv 被拒」，而不是只比对拼装结果。
"""
import json
import os
import stat
import sys
from pathlib import Path
from unittest.mock import patch

from src.domains.runtime.engine.codearts import CodeArtsRuntime
from src.domains.runtime.engine.hermes import HermesRuntime
from src.domains.runtime.engine.opencode import OpencodeRuntime
from src.domains.runtime.engine.prompt_argv import option_value_args, positional_prompt_args

DASH_PROMPT = "- 若 env GRAPE_DELIVERY_HEAD_CHECK=degraded\n- 则记录降级原因"
# 取证只保留 prompt 首段：用长 prompt + 末尾哨兵验证正文没有整段落进错误记录。
LONG_DASH_PROMPT = "- " + "降级说明" * 40 + "\n- SENTINEL_TAIL_MARKER"
PLAIN_PROMPT = "## 结论\n正常提示词"

ROOT = Path(__file__).resolve().parents[2]
CODEARTS_WRAPPER = ROOT / "src/domains/runtime/agents/sandbox/wrappers/codearts_wrapper.py"

# 假 codearts：yargs 语义——`--` 之前的 `-` 开头 token 是选项，位置参数在 `--` 之后。
FAKE_CODEARTS = r'''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
if not args or args[0] != "run":
    sys.stderr.write("codearts run [message..]\n")
    sys.exit(1)
args = args[1:]
rest = []
after_dd = False
i = 0
while i < len(args):
    a = args[i]
    if a == "--":
        after_dd = True
        i += 1
        continue
    if not after_dd and a.startswith("-"):
        if a in ("--format", "--model"):
            i += 2
            continue
        if a == "--auto":
            i += 1
            continue
        sys.stderr.write("codearts run [message..]\nPositionals: message  message to send\n")
        sys.exit(1)
    rest.append(a)
    i += 1
if os.environ.get("FAKE_FAIL") == "1" or not rest:
    sys.stderr.write("codearts run [message..]\nPositionals: message  message to send\n")
    sys.exit(1)
sys.stdout.write(json.dumps(
    {"type": "text", "part": {"type": "text", "text": rest[0]}}) + "\n")
sys.stdout.flush()
'''

# 假 hermes：argparse 语义——`-q` 的值以 `-` 开头时报 expected one argument，
# `-q=VALUE` 的显式赋值形式才被接受。
FAKE_HERMES = r'''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
if not args or args[0] != "chat":
    sys.stderr.write("usage: hermes chat -q QUERY\n")
    sys.exit(2)
value = None
i = 1
while i < len(args):
    a = args[i]
    if a.startswith("-q="):
        value = a[3:]
        i += 1
        continue
    if a == "-q":
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if not nxt or nxt.startswith("-"):
            sys.stderr.write("hermes chat: error: argument -q/--query: expected one argument\n")
            sys.exit(2)
        value = nxt
        i += 2
        continue
    if a.startswith("-"):
        i += 1
        continue
    sys.stderr.write("unrecognized arguments: %s\n" % a)
    sys.exit(2)
if value is None:
    sys.stderr.write("hermes chat: error: argument -q/--query: expected one argument\n")
    sys.exit(2)
if os.environ.get("FAKE_FAIL") == "1":
    sys.stderr.write("hermes chat: engine failed after argv parse\n")
    sys.exit(1)
sys.stdout.write(value + "\n")
sys.stdout.flush()
'''


class _HermesLike(HermesRuntime):
    """真实解析规则 + 固定探测结果（不依赖本机 hermes 的版本形态）。

    `acp_backend = None` 关掉 ACP 分派：本套件验证的是 CLI argv 形态。
    """

    name = "hermeslike"
    binary = "hermes"
    acp_backend = None

    def _probe_verbose_mode(self):
        return True

    def _probe_cli_flag(self):
        return False


class _RawArgvHermes(_HermesLike):
    """修复前的 argv 形态：prompt 作为 `-q` 的分离值直传。"""

    name = "rawargvhermes"

    def build_args(self, prompt, session_id=""):
        return ["chat", "-q", prompt, "--yolo", "-v"]


def _write_exe(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _register(backend):
    from src.domains.runtime.agents.executor import _BACKENDS
    _BACKENDS[backend.name] = backend
    return backend.name


def _run_local(backend, prompt, tmp_path):
    from src.domains.runtime.agents.executor import stream_agent
    fake = _write_exe(tmp_path / backend.binary, FAKE_HERMES if "hermes" in backend.name else FAKE_CODEARTS)
    name = _register(backend)
    with patch("src.domains.runtime.engine.os_adapter.which", return_value=str(fake)):
        events = list(stream_agent(prompt, str(tmp_path), "", backend_name=name,
                                   max_exec_seconds=60))
    done = [d for et, d in events if et == "done"]
    assert done, f"no done event: {events!r}"
    return done[-1]


class TestEngineArgvNormalization:
    def test_hermes_option_value_uses_attached_form_for_dash_prompt(self):
        args = _HermesLike().build_args(DASH_PROMPT)
        assert args[0] == "chat"
        assert f"-q={DASH_PROMPT}" in args
        assert DASH_PROMPT not in args

    def test_hermes_keeps_separate_form_for_plain_prompt(self):
        args = _HermesLike().build_args(PLAIN_PROMPT)
        assert args[:3] == ["chat", "-q", PLAIN_PROMPT]

    def test_codearts_positional_prompt_after_separator(self):
        args = _CodeartsNoProbe().build_args(DASH_PROMPT)
        assert args[-2:] == ["--", DASH_PROMPT]

    def test_codearts_keeps_plain_positional(self):
        args = _CodeartsNoProbe().build_args(PLAIN_PROMPT)
        assert args[-1] == PLAIN_PROMPT
        assert "--" not in args

    def test_opencode_never_puts_prompt_in_argv(self):
        args = OpencodeRuntime().build_args(DASH_PROMPT)
        assert DASH_PROMPT not in args
        assert OpencodeRuntime.prompt_via_stdin is True

    def test_helpers_are_the_single_rule(self):
        assert positional_prompt_args(DASH_PROMPT) == ["--", DASH_PROMPT]
        assert option_value_args("-z", DASH_PROMPT) == [f"-z={DASH_PROMPT}"]


class _CodeartsNoProbe(CodeArtsRuntime):
    """跳过 `codearts run --help` 探测，固定为支持 --auto。"""

    def _probe_auto_flag(self):
        return True


class TestLocalChainDashPrompt:
    def test_normalized_argv_runs_dash_prompt(self, tmp_path):
        done = _run_local(_HermesLike(), DASH_PROMPT, tmp_path)
        assert done["exit_code"] == 0, done
        assert DASH_PROMPT in done["text"]

    def test_direct_argv_is_rejected_and_carries_argv_evidence(self, tmp_path):
        """直传 argv 必须失败，且失败记录里有脱敏后的 argv——两条路径可区分。"""
        done = _run_local(_RawArgvHermes(), LONG_DASH_PROMPT, tmp_path)
        assert done["exit_code"] == 2, done
        evidence = [e for e in done["errors"] if "argv:" in e]
        assert evidence, done["errors"]
        assert "rawargvhermes" in evidence[0]
        # prompt 只留首段，正文不进取证
        assert "<prompt " in evidence[0]
        assert "SENTINEL_TAIL_MARKER" not in evidence[0]
        # 引擎只留 usage，argv 取证才是能定位「prompt 被当成了选项」的那一半
        assert "expected one argument" in done["stderr"]


def _run_codearts_wrapper(tmp_path, prompt, fail=False):
    home = tmp_path / "home"
    installer = home / ".codeartsdoer" / "installers"
    installer.mkdir(parents=True)
    _write_exe(installer / "codearts", FAKE_CODEARTS)

    bindir = tmp_path / "bin"
    bindir.mkdir()
    py = bindir / "python3"
    py.symlink_to(sys.executable)

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    env["GRAPE_TASK_PROMPT"] = prompt
    env["GRAPE_TASK_CWD"] = str(tmp_path)
    env["GRAPE_TASK_TIMEOUT"] = "20"
    env.pop("GRAPE_TASK_SESSION", None)
    if fail:
        env["FAKE_FAIL"] = "1"
    else:
        env.pop("FAKE_FAIL", None)

    import subprocess
    proc = subprocess.run([sys.executable, str(CODEARTS_WRAPPER)],
                          capture_output=True, text=True, env=env, timeout=60)
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    return proc, events


class TestCloudCodeartsWrapper:
    def test_dash_prompt_accepted_after_separator(self, tmp_path):
        proc, events = _run_codearts_wrapper(tmp_path, DASH_PROMPT)
        done = [e for e in events if e.get("type") == "done"][-1]
        assert done["exit_code"] == 0, (proc.stderr, events)
        assert DASH_PROMPT in "".join(e.get("content", "") for e in events
                                      if e.get("type") == "text")

    def test_identity_event_is_first(self, tmp_path):
        _proc, events = _run_codearts_wrapper(tmp_path, DASH_PROMPT)
        assert events[0]["type"] == "wrapper_start"
        assert events[0]["wrapper"] == "codearts"
        assert events[0]["wrapper_digest"] and events[0]["common_digest"]

    def test_failure_carries_masked_argv(self, tmp_path):
        _proc, events = _run_codearts_wrapper(tmp_path, LONG_DASH_PROMPT, fail=True)
        done = [e for e in events if e.get("type") == "done"][-1]
        assert done["exit_code"] == 1
        argv_errors = [e for e in done["errors"] if "codearts argv:" in e]
        assert argv_errors, done["errors"]
        assert "<prompt " in argv_errors[0]
        assert "SENTINEL_TAIL_MARKER" not in argv_errors[0]
        assert "--format" in argv_errors[0]

    def test_direct_argv_is_rejected_by_same_parser(self, tmp_path):
        """未归一的 argv（prompt 直接跟在选项后）必须被同一解析规则拒掉。"""
        import subprocess
        installer = tmp_path / "home" / ".codeartsdoer" / "installers"
        installer.mkdir(parents=True)
        fake = _write_exe(installer / "codearts", FAKE_CODEARTS)
        proc = subprocess.run([str(fake), "run", "--format", "json", "--auto", DASH_PROMPT],
                              capture_output=True, text=True, timeout=30)
        assert proc.returncode == 1
        assert "Positionals" in proc.stderr


class TestArgvEvidenceMasking:
    """归一把 prompt 合成进单 token（`-q=PROMPT`），遮罩必须按包含判定。"""

    def test_local_chain_merged_form_does_not_leak_prompt(self, tmp_path):
        with patch.dict(os.environ, {"FAKE_FAIL": "1"}):
            done = _run_local(_HermesLike(), LONG_DASH_PROMPT, tmp_path)
        assert done["exit_code"] == 1, done
        evidence = [e for e in done["errors"] if "argv:" in e]
        assert evidence, done["errors"]
        assert "-q=<prompt " in evidence[0]
        assert "SENTINEL_TAIL_MARKER" not in evidence[0]

    def test_wrapper_evidence_masks_prompt_inside_option_value(self):
        import importlib
        sys.path.insert(0, str(ROOT / "src/domains/runtime/agents/sandbox/wrappers"))
        try:
            common = importlib.import_module("_ndjson_common")
        finally:
            sys.path.pop(0)
        evidence = common.argv_evidence(["-q=" + LONG_DASH_PROMPT, "--yolo"],
                                        LONG_DASH_PROMPT)
        assert evidence.startswith("-q=<prompt ")
        assert "SENTINEL_TAIL_MARKER" not in evidence

def test_prompt_evidence_width_stays_consistent_across_chains():
    """本机链(executor)与沙箱链(_ndjson_common)对同一 argv 必须产出等长取证。

    两链是各自自包含的模块（沙箱侧不能 import executor），宽度常量无法 import 同源；
    这里以行为断言锁住「同一输入同宽」，而不是把 prompt 首段宽度绑到 stderr 常量
    （该宽度是独立语义，绑上去后调 stderr 截断会静默改变脱敏宽度）。取证整体体积上限
    则与 executor 的 stderr TAIL 同值，直接比对对端常量。"""
    from src.domains.runtime.agents.executor import (
        _argv_evidence, STDERR_LOG_TAIL_CHARS)
    import importlib
    _w = str(Path(__file__).resolve().parents[2] / "src" / "domains" /
              "runtime" / "agents" / "sandbox" / "wrappers")
    sys.path.insert(0, _w)
    try:
        common = importlib.import_module("_ndjson_common")
    finally:
        sys.path.pop(0)
    argv = ["--q=" + LONG_DASH_PROMPT, "--yolo"]
    assert len(common.argv_evidence(argv, LONG_DASH_PROMPT)) == \
        len(_argv_evidence(argv, LONG_DASH_PROMPT, []))
    assert common.NDJSON_EVIDENCE_MAX_CHARS == STDERR_LOG_TAIL_CHARS


def test_identity_digest_width_stays_consistent_across_chains():
    """沙箱链(_ndjson_common)与平台链(wrapper_identity)的身份指纹必须同宽——
    任一侧宽度改动即所有引擎身份比对立失败, 任务误报「wrapper 未上报执行身份」
    (与真实发布未覆盖同形, 排障被引向错误方向)。行为断言: 同一正文经两侧摘要,
    输出逐字相等且长度等于两侧常量。"""
    import importlib, hashlib
    from src.domains.runtime.agents.sandbox.wrapper_identity import (
        DIGEST_WIDTH, _digest as _wi_digest)
    _w = str(Path(__file__).resolve().parents[2] / "src" / "domains" /
              "runtime" / "agents" / "sandbox" / "wrappers")
    sys.path.insert(0, _w)
    try:
        common = importlib.import_module("_ndjson_common")
    finally:
        sys.path.pop(0)
    body = "same\nbody\nline\n"
    a = _wi_digest(body)
    b = hashlib.sha256(body.encode().replace(b"\r\n", b"\n")).hexdigest()[
        :common.DIGEST_WIDTH]
    assert a == b, f"cross-chain identity digest diverged: {a} vs {b}"
    assert len(a) == DIGEST_WIDTH == common.DIGEST_WIDTH
    # 换行归一: CRLF 落盘形态不得改变指纹（LF 与 CRLF 版同指纹）
    assert _wi_digest("line1\nline2\n") == _wi_digest("line1\r\nline2\r\n")


def test_selector_scope_empty_set_excludes_consistently():
    """repo 档归属集合空(凭据/主仓库身份都解析不出)时, 候选侧按 #7246 归一口径
    排除该引擎——与认领侧同义(空候选收敛 IN (NULL) 不命中任何任务行): 预检/
    候选/认领三面任一放行而其他面排除, 即「预览命中、认领不到」的老病形态。
    判据收口在 runtime.public.repo_set_excludes(唯一判据), 本用例钉住空集极性。"""
    from src.domains.runtime.public import repo_set_excludes
    # 空集合 + 有效仓库上下文 → 排除
    assert repo_set_excludes(set(), "owner2/repo-x") is True
    # 归属集合含该仓 → 不排除
    assert repo_set_excludes({"owner2/repo-x"}, "owner2/repo-x") is False
    # 无仓库上下文 → 该维度不判定
    assert repo_set_excludes({"owner2/repo-x"}, "") is False
    # 候选侧消费: repo 档 + 空归属集合 → 拦截(与 repo_set_excludes 同极性)
    from src.domains.runtime.engine import engine_select as es
    m = {"scope": "repo", "credential_id": 7, "owner_id": ""}
    assert es._selector_scope_blocks(m, repo_key="owner2/repo-x",
                                     user_id=1, repo_sets={}) is True
