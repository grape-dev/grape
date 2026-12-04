"""Issue #2545：worker 安装脚本模型配置门（install-worker.sh / install-worker.ps1，Seam C）。

内容契约测试（沿用 #1934 CLI 版本门测试惯例）：安装/启动 hermes 前，安装脚本必须
调用统一校验入口 `python -m src.domains.runtime.engine.engine_model --check`（与探针/文档同一实现，
Linux/Windows 行为一致），模型名不在网关 /v1/models 可用列表 → 安装失败；
无 config.yaml → 跳过；网关不可达由模块自身降级（exit 0），脚本不得因此失败。

硬性时序约束：校验必须在「杀旧 worker / 停旧 daemon」之前执行——
校验失败时不能把正在运行的旧 worker 杀掉（保留可用现场，修复配置后再重装）。
"""
import pathlib
import subprocess

REPO = pathlib.Path(__file__).parent.parent
SH = REPO / "scripts" / "install-worker.sh"
PS1 = REPO / "scripts" / "install-worker.ps1"
CHECK_CMD = "src.domains.runtime.engine.engine_model"
CHECK_FLAG = "--check"
ENV_FLAG_KEY = "GRAPE_MODEL_CHECK_DISABLED"
#: runtime.env 模板追加行（与 install-worker.sh 里的 printf 逐字一致）
ENV_TEMPLATE_LINE = (
    "# GRAPE_MODEL_CHECK_DISABLED=1  # emergency: skip install-time model check "
    "(hermes engine only; skip is always logged explicitly)")


def _extract_sh_function(path: pathlib.Path, name: str) -> str:
    """抽出安装脚本里的 shell 函数源码（供行为级验证，不重写实现）。"""
    text = path.read_text(encoding="utf-8")
    start = text.index(f"\n{name}() {{\n") + 1
    end = text.index("\n}\n", start) + 3
    return text[start:end]


def _run_flag_reader(fn_src: str, env_file: pathlib.Path) -> str:
    """在真实 bash 里执行抽出的 read_env_flag，返回取值（安装期同口径）。"""
    script = f"{fn_src}\nread_env_flag {ENV_FLAG_KEY} '{env_file}'\n"
    out = subprocess.run(["bash", "-c", script], capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


class TestInstallWorkerShModelGate:
    def _text(self):
        return SH.read_text(encoding="utf-8")

    def test_invokes_unified_engine_model_check(self):
        """sh：安装期调用统一校验入口 `python -m src.domains.runtime.engine.engine_model --check`。"""
        text = self._text()
        assert f"-m {CHECK_CMD}" in text and CHECK_FLAG in text

    def test_gate_runs_before_killing_old_worker(self):
        """sh：校验在停旧 worker（pkill 段）之前——失败不杀正在运行的旧实例。"""
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        # arch11 适配：跳过函数定义区的 pkill（回滚守卫等），取 ENV_FILE 写入后的
        # 第一次运行时进程清理（第 6 步「杀旧起新」）
        first_kill = text.index("pkill", text.index('cat > "$ENV_FILE"'))
        assert gate < first_kill, "模型配置门必须在停旧 worker 之前执行"

    def test_gate_runs_after_venv_ready(self):
        """sh：校验在 venv 建好之后（依赖 $VENV/bin/python 解包内 src/）。"""
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        # arch11 适配：ENV_FILE 写入块即 venv 就绪标记（源线为 Config written 日志行）
        venv_ready = text.index('cat > "$ENV_FILE"')
        assert venv_ready < gate, "模型配置门必须在 venv/src 就绪后执行"

    def test_misaligned_warns_and_continues(self):
        """sh：模块退出码非 0（不对齐）→ WARN 且继续安装（Issue #4526 软门语义）。

        配置漂移不得否决整机代码升级（实测一台 worker 因一个过期的
        `custom_providers[*].model` 停版 3 天、69 次重试）；结论改由注册上报
        `agent_runtimes.model_alignment`。硬中止还会留下「新代码 + 旧进程」混合态
        （fail() 不回滚备份），故本分支绝不允许出现 fail 调用。
        """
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
        """sh：runtime.env 里的逃生门必须抬进安装环境（否则安装期实际无效）。

        模块 `main()` 也已读取该变量并显式打印「模型检查已跳过（人工指定）」
        （tests/runtime/test_issue_4526_* 覆盖），安装脚本负责把 runtime.env 的
        值 export 出来——安装期 shell 不 source 该文件。
        """
        text = self._text()
        assert f'read_env_flag {ENV_FLAG_KEY} "$ENV_FILE"' in text, \
            "runtime.env 逃生门取值必须走 read_env_flag（剥行内注释）"
        assert "export GRAPE_MODEL_CHECK_DISABLED=" in text
        assert "# GRAPE_MODEL_CHECK_DISABLED=1" in text, "runtime.env 模板必须带逃生门注释示例"

    def test_escape_hatch_value_strips_inline_comment(self, tmp_path):
        """复审 Required：模板行只去掉行首 `#` 后，取值必须是 `1`。

        回归现场：模板行 `# GRAPE_MODEL_CHECK_DISABLED=1  # emergency: ...` 启用后
        原实现得到 `1#emergency:skipinstall-time...`，`engine_model._is_truthy` 不认
        （只认 1/true/yes/on）→ 安装期逃生门静默失效，与 worker `source runtime.env`
        侧口径分裂。本用例把脚本里的实现抽出来在真实 bash 里跑。
        """
        fn_src = _extract_sh_function(SH, "read_env_flag")
        env_file = tmp_path / "runtime.env"
        # 人工启用 = 只去掉行首 "# "，行内注释原样留着（现场操作形态）
        env_file.write_text(ENV_TEMPLATE_LINE[len("# "):] + "\n", encoding="utf-8")
        assert _run_flag_reader(fn_src, env_file) == "1", \
            "行内注释必须被剥离（否则 `_is_truthy` 判假、逃生门失效）"

    def test_escape_hatch_value_not_read_from_commented_template(self, tmp_path):
        """模板默认（整行注释）→ 取值必须为空，逃生门保持关闭。"""
        env_file = tmp_path / "runtime.env"
        env_file.write_text(f"GRAPE_HEARTBEAT_INTERVAL=15\n{ENV_TEMPLATE_LINE}\n",
                            encoding="utf-8")
        assert _run_flag_reader(_extract_sh_function(SH, "read_env_flag"), env_file) == ""

    def test_escape_hatch_value_handles_export_quotes_and_crlf(self, tmp_path):
        """`export KEY=...`、引号、CRLF、多次赋值取最后一次——取值都得是干净的真值。"""
        fn_src = _extract_sh_function(SH, "read_env_flag")
        env_file = tmp_path / "runtime.env"
        env_file.write_bytes(
            b'GRAPE_MODEL_CHECK_DISABLED=0\r\n'
            b'export GRAPE_MODEL_CHECK_DISABLED="true"\t# enabled by ops\r\n')
        assert _run_flag_reader(fn_src, env_file) == "true"

    def test_escape_hatch_marker_printed_by_module(self):
        """启用后必须显式打印「已跳过」，不得静默通过（Spec 验收第 3 条）。"""
        src = (REPO / "src" / "domains" / "runtime" / "engine" / "engine_model.py").read_text(
            encoding="utf-8")
        assert "模型检查已跳过（人工指定）" in src
        assert 'grep -qF "模型检查已跳过（人工指定）"' in self._text(), \
            "安装脚本须按模块固定打印行判定「已跳过」"

    def test_consecutive_same_cause_alert(self):
        """C 档兜底：同因连续 N=3 次不对齐 → 显式告警（安装仍放行）。"""
        text = self._text()
        assert "MODEL_GATE_ALERT_THRESHOLD=3" in text
        assert "[model-gate] ALERT:" in text
        assert "consecutive installs" in text

    def test_skips_when_no_hermes_config(self):
        """sh：无 config.yaml → 跳过（降级，不阻断无 hermes 机器安装）。"""
        assert "skipping model validation" in self._text()


class TestInstallWorkerPs1ModelGate:
    def _text(self):
        return PS1.read_text(encoding="utf-8")

    def test_escape_hatch_picked_up_from_runtime_env(self):
        """复审 Minor：ps1 安装期也要读 runtime.env 的逃生门（与 sh 同口径）。

        模板里带 `# GRAPE_MODEL_CHECK_DISABLED=1  # emergency: ...` 示例；ps1 此前只认
        进程环境 / -SkipEngineCheck，用户启用模板行后安装期不生效（只有会 source
        runtime.env 的 worker 进程生效）→ 两端口径分裂。
        """
        text = self._text()
        assert "-not $env:GRAPE_MODEL_CHECK_DISABLED" in text, \
            "ps1 安装期须在进程未设置时回落到 runtime.env"
        assert "GRAPE_MODEL_CHECK_DISABLED\\s*=" in text, "须按 KEY= 形态解析 runtime.env"
        assert "Select-Object -Last 1" in text, "多次赋值取最后一次（与 sh read_env_flag 一致）"
        assert "-replace '#.*$', ''" in text, "须剥 `#` 起的行内注释"
        assert "$env:GRAPE_MODEL_CHECK_DISABLED = $_flagVal" in text

    def test_invokes_unified_engine_model_check(self):
        """ps1：与 sh 调同一统一入口（Linux/Windows 行为一致）。"""
        text = self._text()
        assert f"-m {CHECK_CMD}" in text and CHECK_FLAG in text

    def test_gate_runs_before_killing_old_worker(self):
        """ps1：校验在停旧 daemon/worker（Stop-Process 段）之前。"""
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        first_kill = text.index("Stop-Process")
        assert gate < first_kill, "模型配置门必须在停旧 daemon/worker 之前执行"

    def test_misaligned_warns_and_continues(self):
        """ps1：退出码非 0 → 输出 Warning 并继续安装（Issue #3874 软门语义）。

        无法校验（缺 pyyaml / 不支持 sequences / 网关不可达）不等于配置错误，
        不应阻断 worker onboard；显式逃生口是 -SkipEngineCheck。
        """
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        seg = text[gate:gate + 1400]
        assert "Warning: hermes model config validation FAILED" in seg, "校验失败必须输出 warning"
        assert 'Fail "hermes model config validation' not in seg, "校验失败不得再硬 Fail 中止安装"

    def test_skip_engine_check_switch_supported(self):
        """ps1：支持 -SkipEngineCheck，跳过 hermes 校验仅注册 opencode（Issue #3874）。"""
        text = self._text()
        assert "$SkipEngineCheck" in text, "缺少 -SkipEngineCheck 参数声明"
        assert "Skipping hermes model config validation" in text

    def test_skip_log_uses_powershell_switch_syntax(self):
        """ps1：跳过日志必须写 -SkipEngineCheck（bash 式 --skip-engine-check 照抄会失败）。"""
        text = self._text()
        skip_line = next(ln for ln in text.splitlines()
                         if "Skipping hermes model config validation" in ln)
        assert "-SkipEngineCheck" in skip_line, skip_line
        assert "--skip-engine-check" not in text, "日志文案不得使用 bash 式参数名"

    def test_skip_engine_check_guards_validation_block(self):
        """ps1：SkipEngineCheck 分支必须先于 config.yaml 校验块，跳过校验。"""
        text = self._text()
        skip = text.index("if ($SkipEngineCheck)")
        gate = text.index(f"-m {CHECK_CMD}")
        assert skip < gate, "SkipEngineCheck 分支必须位于校验调用之前"

    def test_skips_when_no_hermes_config(self):
        """ps1：无 config.yaml → 跳过（降级）。"""
        assert "skipping model validation" in self._text()

    def test_stderr_redirect_guarded_under_eap_stop(self):
        """ps1：校验调用必须有 EAP 防御（Issue #429：Stop 模式下原生命令 stderr 会终止脚本）。"""
        text = self._text()
        gate = text.index(f"-m {CHECK_CMD}")
        seg_before = text[max(0, gate - 1500):gate]
        assert "ErrorActionPreference" in seg_before, "校验调用前必须临时切换 EAP 防御 stderr"


class TestModelGatewayAlignmentDoc:
    """部署规范文档落库（Spec 验收：对齐要求 + 换 key/换网关同步动作 + 自检命令）。"""

    DOC = REPO / "docs" / "deployment" / "model-gateway-alignment.md"
    RUNTIMES_DOC = REPO / "help" / "usage" / "runtimes.md"

    def _text(self):
        assert self.DOC.is_file(), f"missing deployment spec doc: {self.DOC}"
        return self.DOC.read_text(encoding="utf-8")

    def test_doc_states_alignment_requirement(self):
        """/v1/models 对齐硬性约定：模型名必须在 key 所属网关可用列表。"""
        text = self._text()
        assert "/v1/models" in text
        assert "config.yaml" in text

    def test_doc_states_key_change_sync_actions(self):
        """换 key / 换网关的同步动作（必须同步换模型名并自检）。"""
        text = self._text()
        assert "换 key" in text or "更换 key" in text
        assert "自检" in text

    def test_doc_documents_windows_soft_gate_and_skip_switch(self):
        """Issue #3874 审查 Required：文档须记录 ps1 软门（不中止）与 -SkipEngineCheck。"""
        text = self._text()
        assert "-SkipEngineCheck" in text, "文档缺少 -SkipEngineCheck 说明"
        assert "non-blocking" in text, "文档缺少 ps1 校验失败不中止安装（non-blocking）语义"
        assert "失败即中止安装" not in text, "文档不得统一描述为失败即中止（与 ps1 软门冲突）"

    def test_doc_contains_selfcheck_commands(self):
        """自检命令：engine_model --check 与 curl /v1/models 两种方式。"""
        text = self._text()
        assert f"src.domains.runtime.engine.engine_model {CHECK_FLAG}" in text
        assert "curl" in text

    def test_runtimes_doc_cross_references(self):
        """部署文档在引擎使用文档交叉引用（help/usage/runtimes.md）。"""
        text = self.RUNTIMES_DOC.read_text(encoding="utf-8")
        assert "model-gateway-alignment" in text

    def test_readme_cross_references(self):
        """部署文档在 README 双语版交叉引用（QA Spec2：部署相关 README 交叉引用）。"""
        for readme in (REPO / "README.md", REPO / "README.zh.md"):
            assert readme.is_file(), f"missing {readme}"
            assert "model-gateway-alignment" in readme.read_text(encoding="utf-8"), \
                f"{readme.name} must cross-reference docs/deployment/model-gateway-alignment.md"
