import pathlib
import subprocess

REPO = pathlib.Path(__file__).parent.parent
SH = REPO / "scripts" / "install-worker.sh"
PS1 = REPO / "scripts" / "install-worker.ps1"
CHECK_CMD = "src.domains.runtime.engine.engine_model"
CHECK_FLAG = "--check"
ENV_FLAG_KEY = "GRAPE_MODEL_CHECK_DISABLED"
ENV_TEMPLATE_LINE = (
    "# GRAPE_MODEL_CHECK_DISABLED=1  # emergency: skip install-time model check "
    "(hermes engine only; skip is always logged explicitly)")


def _extract_sh_function(path: pathlib.Path, name: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(f"\n{name}() {{\n") + 1
    end = text.index("\n}\n", start) + 3
    return text[start:end]


def _run_flag_reader(fn_src: str, env_file: pathlib.Path) -> str:
    script = f"{fn_src}\nread_env_flag {ENV_FLAG_KEY} '{env_file}'\n"
    out = subprocess.run(["bash", "-c", script], capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


class TestInstallWorkerShModelGate:
    def _text(self):
        return SH.read_text(encoding="utf-8")

    def test_invokes_unified_engine_model_check(self):
        text = self._text()
        assert f"-m {CHECK_CMD}" in text and CHECK_FLAG in text

    def test_gate_runs_before_killing_old_worker(self):
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        first_kill = text.index("pkill", text.index('cat > "$ENV_FILE"'))
        assert gate < first_kill, "模型配置门必须在停旧 worker 之前执行"

    def test_gate_runs_after_venv_ready(self):
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        venv_ready = text.index('cat > "$ENV_FILE"')
        assert venv_ready < gate, "模型配置门必须在 venv/src 就绪后执行"

    def test_misaligned_warns_and_continues(self):
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        seg = text[gate:gate + 2200]
        assert "Warning: hermes model config validation FAILED" in seg, "校验失败必须输出 warning"
        assert "non-blocking, install continues" in seg, "sh 失败分支必须声明非阻断继续安装"
        assert "hermes engine only" in seg, "失败文案必须声明只影响 hermes 引擎（输出全英文守卫）"
        assert "GRAPE_MODEL_CHECK_DISABLED=1" in seg, "失败文案必须给出逃生门"
        assert 'fail "hermes model config validation' not in seg, \
            "模型门不得再 fail 中止安装（会留下新代码+旧进程混合态）"

    def test_escape_hatch_reaches_cli_entry(self):
        text = self._text()
        assert f'read_env_flag {ENV_FLAG_KEY} "$ENV_FILE"' in text, \
            "runtime.env 逃生门取值必须走 read_env_flag（剥行内注释）"
        assert "export GRAPE_MODEL_CHECK_DISABLED=" in text
        assert "# GRAPE_MODEL_CHECK_DISABLED=1" in text, "runtime.env 模板必须带逃生门注释示例"

    def test_escape_hatch_value_strips_inline_comment(self, tmp_path):
        fn_src = _extract_sh_function(SH, "read_env_flag")
        env_file = tmp_path / "runtime.env"
        env_file.write_text(ENV_TEMPLATE_LINE[len("# "):] + "\n", encoding="utf-8")
        assert _run_flag_reader(fn_src, env_file) == "1", \
            "行内注释必须被剥离（否则 `_is_truthy` 判假、逃生门失效）"

    def test_escape_hatch_value_not_read_from_commented_template(self, tmp_path):
        env_file = tmp_path / "runtime.env"
        env_file.write_text(f"GRAPE_HEARTBEAT_INTERVAL=15\n{ENV_TEMPLATE_LINE}\n",
                            encoding="utf-8")
        assert _run_flag_reader(_extract_sh_function(SH, "read_env_flag"), env_file) == ""

    def test_escape_hatch_value_handles_export_quotes_and_crlf(self, tmp_path):
        fn_src = _extract_sh_function(SH, "read_env_flag")
        env_file = tmp_path / "runtime.env"
        env_file.write_bytes(
            b'GRAPE_MODEL_CHECK_DISABLED=0\r\n'
            b'export GRAPE_MODEL_CHECK_DISABLED="true"\t# enabled by ops\r\n')
        assert _run_flag_reader(fn_src, env_file) == "true"

    def test_escape_hatch_marker_printed_by_module(self):
        src = (REPO / "src" / "domains" / "runtime" / "engine" / "engine_model.py").read_text(
            encoding="utf-8")
        assert "模型检查已跳过（人工指定）" in src
        assert 'grep -qF "模型检查已跳过（人工指定）"' in self._text(), \
            "安装脚本须按模块固定打印行判定「已跳过」"

    def test_consecutive_same_cause_alert(self):
        text = self._text()
        assert "MODEL_GATE_ALERT_THRESHOLD=3" in text
        assert "[model-gate] ALERT:" in text
        assert "consecutive installs" in text

    def test_skips_when_no_hermes_config(self):
        assert "skipping model validation" in self._text()


class TestInstallWorkerPs1ModelGate:
    def _text(self):
        return PS1.read_text(encoding="utf-8")

    def test_escape_hatch_picked_up_from_runtime_env(self):
        text = self._text()
        assert "-not $env:GRAPE_MODEL_CHECK_DISABLED" in text, \
            "ps1 安装期须在进程未设置时回落到 runtime.env"
        assert "GRAPE_MODEL_CHECK_DISABLED\\s*=" in text, "须按 KEY= 形态解析 runtime.env"
        assert "Select-Object -Last 1" in text, "多次赋值取最后一次（与 sh read_env_flag 一致）"
        assert "-replace '#.*$', ''" in text, "须剥 `#` 起的行内注释"
        assert "$env:GRAPE_MODEL_CHECK_DISABLED = $_flagVal" in text

    def test_invokes_unified_engine_model_check(self):
        text = self._text()
        assert f"-m {CHECK_CMD}" in text and CHECK_FLAG in text

    def test_gate_runs_before_killing_old_worker(self):
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        first_kill = text.index("Stop-Process")
        assert gate < first_kill, "模型配置门必须在停旧 daemon/worker 之前执行"

    def test_misaligned_warns_and_continues(self):
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        seg = text[gate:gate + 1400]
        assert "Warning: hermes model config validation FAILED" in seg, "校验失败必须输出 warning"
        assert 'Fail "hermes model config validation' not in seg, "校验失败不得再硬 Fail 中止安装"

    def test_skip_engine_check_switch_supported(self):
        text = self._text()
        assert "$SkipEngineCheck" in text, "缺少 -SkipEngineCheck 参数声明"
        assert "Skipping hermes model config validation" in text

    def test_skip_log_uses_powershell_switch_syntax(self):
        text = self._text()
        skip_line = next(ln for ln in text.splitlines()
                         if "Skipping hermes model config validation" in ln)
        assert "-SkipEngineCheck" in skip_line, skip_line
        assert "--skip-engine-check" not in text, "日志文案不得使用 bash 式参数名"

    def test_skip_engine_check_guards_validation_block(self):
        text = self._text()
        skip = text.index("if ($SkipEngineCheck)")
        gate = text.index(f"-m {CHECK_CMD}")
        assert skip < gate, "SkipEngineCheck 分支必须位于校验调用之前"

    def test_skips_when_no_hermes_config(self):
        assert "skipping model validation" in self._text()

    def test_stderr_redirect_guarded_under_eap_stop(self):
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        seg_before = text[max(0, gate - 1500):gate]
        assert "ErrorActionPreference" in seg_before, "校验调用前必须临时切换 EAP 防御 stderr"


class TestModelGatewayAlignmentDoc:

    DOC = REPO / "docs" / "deployment" / "model-gateway-alignment.md"
    RUNTIMES_DOC = REPO / "help" / "usage" / "runtimes.md"

    def _text(self):
        assert self.DOC.is_file(), f"missing deployment spec doc: {self.DOC}"
        return self.DOC.read_text(encoding="utf-8")

    def test_doc_states_alignment_requirement(self):
        text = self._text()
        assert "/v1/models" in text
        assert "config.yaml" in text

    def test_doc_states_key_change_sync_actions(self):
        text = self._text()
        assert "换 key" in text or "更换 key" in text
        assert "自检" in text

    def test_doc_documents_windows_soft_gate_and_skip_switch(self):
        text = self._text()
        assert "-SkipEngineCheck" in text, "文档缺少 -SkipEngineCheck 说明"
        assert "non-blocking" in text, "文档缺少 ps1 校验失败不中止安装（non-blocking）语义"
        assert "失败即中止安装" not in text, "文档不得统一描述为失败即中止（与 ps1 软门冲突）"

    def test_doc_contains_selfcheck_commands(self):
        text = self._text()
        assert f"src.domains.runtime.engine.engine_model {CHECK_FLAG}" in text
        assert "curl" in text

    def test_runtimes_doc_cross_references(self):
        text = self.RUNTIMES_DOC.read_text(encoding="utf-8")
        assert "model-gateway-alignment" in text

    def test_readme_cross_references(self):
        for readme in (REPO / "README.md", REPO / "README.zh.md"):
            assert readme.is_file(), f"missing {readme}"
            assert "model-gateway-alignment" in readme.read_text(encoding="utf-8"), \
                f"{readme.name} must cross-reference docs/deployment/model-gateway-alignment.md"
