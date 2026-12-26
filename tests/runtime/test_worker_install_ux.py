import os
import re
import subprocess

SH = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.sh")
PS1 = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.ps1")

_CJK = re.compile(r"[\u4e00-\u9fff]")
_SH_OUT = re.compile(r'\b(?:log|fail|echo|printf)\s+"([^"]*)"|\b(?:log|fail|echo|printf)\s+\'([^\']*)\'')
_PS1_OUT = re.compile(r'\b(?:Log|Fail|Write-Host|Write-Output|Write-Error|throw)\s+"([^"]*)"')


def _sh():
    assert os.path.isfile(SH), "scripts/install-worker.sh should exist"
    with open(SH, encoding="utf-8") as f:
        return f.read()


def _ps1():
    assert os.path.isfile(PS1), "scripts/install-worker.ps1 should exist"
    with open(PS1, encoding="utf-8-sig") as f:
        return f.read()


def _output_strings(content, pattern):
    out = []
    for line in content.splitlines():
        if line.lstrip().startswith("#"):
            continue
        for m in pattern.finditer(line):
            out.append(m.group(1) or m.group(2) or "")
    return out


class TestNoEngineInstallHints:

    def test_sh_engine_hint_section_removed(self):
        content = _sh()
        assert "_engine_hint" not in content, "sh 引擎提示段（第 7 节）应整段删除"

    def test_sh_no_engine_guidance_output(self):
        content = _sh()
        assert "当前未检测到执行引擎" not in content
        assert "装好引擎后自动注册" not in content

    def test_ps1_engine_hints_removed(self):
        content = _ps1()
        assert "engineHints" not in content, "ps1 engineHints 引导段应整段删除"
        assert "Some execution engines not detected" not in content

    def test_engine_autodiscover_unaffected(self):
        from src.domains.runtime.agents.executor import discover_backends
        names = {r.get("name") for r in discover_backends()}
        for engine in ("opencode", "hermes", "codearts", "codex"):
            assert engine in names, f"{engine} missing from discover_backends"


class TestEnglishOnlyOutput:

    def test_sh_outputs_english(self):
        offending = [s for s in _output_strings(_sh(), _SH_OUT) if _CJK.search(s)]
        assert not offending, f"install-worker.sh 输出仍含中文: {offending}"

    def test_ps1_outputs_english(self):
        offending = [s for s in _output_strings(_ps1(), _PS1_OUT) if _CJK.search(s)]
        assert not offending, f"install-worker.ps1 输出仍含中文: {offending}"

    def test_ps1_no_cjk_string_literals(self):
        content = _ps1()
        assert "未知版本" not in content
        code = "\n".join(re.sub(r"#.*$", "", ln) for ln in content.split("\n"))
        for m in re.finditer(r'"([^"\n]*)"', code):
            assert not _CJK.search(m.group(1)), f"ps1 字符串字面量含中文: {m.group(1)}"


class TestNoEngineInstallInScript:

    def test_sh_no_engine_install_traces(self):
        content = _sh()
        offending = [pat for pat in (
            "install_engine", "--engine", "_want_hermes",
            "hermes[acp]", "npm install -g opencode-ai",
        ) if pat in content]
        assert not offending, (
            "install-worker.sh 仍含引擎安装痕迹（Issue #1884 B 档应整体删除）: " + ", ".join(offending)
        )

    def test_sh_engine_env_default_removed(self):
        content = _sh()
        assert 'ENGINE="${ENGINE' not in content, "不应再读取 ENGINE 变量"
        assert 'case "$ENGINE"' not in content, "不应再有 --engine 取值校验"

    def test_faq_no_engine_arg_or_hermes_pip(self):
        faq = os.path.join(os.path.dirname(__file__), "..", "..", "help", "usage", "faq.md")
        assert os.path.isfile(faq), "help/usage/faq.md should exist"
        with open(faq, encoding="utf-8") as f:
            content = f.read()
        assert "--engine" not in content, "faq.md 仍出现 --engine 说明"
        assert "hermes[acp]" not in content, "faq.md 仍出现 pip install 'hermes[acp]' 建议"


class TestEngineArgRejected:

    def _run_script(self, *args):
        return subprocess.run(
            ["bash", SH, *args],
            capture_output=True, text=True, timeout=30,
        )

    def test_engine_arg_exits_1_with_unknown_argument(self):
        r = self._run_script("--engine", "hermes")
        assert r.returncode == 1, f"--engine 应以退出码 1 拒绝（验收 2），实为 {r.returncode}"
        assert "Unknown argument" in (r.stdout + r.stderr), (
            "--engine 应落入 Unknown argument 分支"
        )

    def test_engine_arg_without_value_exits_1(self):
        r = self._run_script("--engine")
        assert r.returncode == 1, f"--engine（无值）应以退出码 1 拒绝，实为 {r.returncode}"
        assert "Unknown argument" in (r.stdout + r.stderr), (
            "--engine（无值）应落入 Unknown argument 分支（不得静默通过）"
        )


class TestOfflineWheelsFirst:

    def test_ps1_arm64_only_gate_removed(self):
        content = _ps1()
        assert "PROCESSOR_ARCHITECTURE" not in content, (
            "ps1 不应再有 ARM64-only 门槛（多平台 wheels 后 Windows 也应先离线）"
        )
        assert "Installing deps from bundled wheels (offline)" in content

    def test_ps1_online_fallback_kept(self):
        content = _ps1()
        assert "falling back to online" in content
        assert "Installing deps online (mirror" in content

    def test_sh_offline_first_and_fallback_kept(self):
        content = _sh()
        assert "--no-index" in content and "--find-links" in content
        assert "Installing deps online (mirror" in content
