import os
import re

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.ps1")


def _content():
    assert os.path.isfile(SCRIPT), "scripts/install-worker.ps1 应存在"
    with open(SCRIPT, encoding="utf-8-sig") as f:
        return f.read()


class TestPipStderrNotFatal:

    def test_no_bare_pip_stderr_redirection(self):
        content = _content()
        offending = []
        for i, line in enumerate(content.splitlines(), 1):
            if "2>$null" not in line:
                continue
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "-c \"import sys" in line:
                continue
            if "$TmpPkg $Dir 2>$null" in line:
                continue
            offending.append(f"line {i}: {stripped}")
        assert not offending, (
            "install-worker.ps1 仍有裸 2>$null 调用点（Issue #429 修复遗漏）: " + "; ".join(offending)
        )

    def test_pip_version_check_disabled_at_top(self):
        content = _content()
        assert 'PIP_DISABLE_PIP_VERSION_CHECK' in content, "脚本应设置 PIP_DISABLE_PIP_VERSION_CHECK"
        eap_pos = content.find('$ErrorActionPreference = "Stop"')
        env_pos = content.find("$env:PIP_DISABLE_PIP_VERSION_CHECK")
        assert eap_pos != -1, "脚本应设置 $ErrorActionPreference = 'Stop'"
        assert env_pos != -1, "脚本应设置 $env:PIP_DISABLE_PIP_VERSION_CHECK"
        assert env_pos > eap_pos, "PIP_DISABLE_PIP_VERSION_CHECK 应在 EAP=Stop 之后设置"
        first_pip = min(
            (p for p in (
                content.find("-m pip"),
                content.find("-m ensurepip"),
                content.find("pip install"),
            ) if p != -1),
            default=len(content),
        )
        assert env_pos < first_pip, "PIP_DISABLE_PIP_VERSION_CHECK 应在首个 pip 调用之前设置"

    def test_invoke_pip_quiet_eap_pattern(self):
        content = _content()
        m = re.search(
            r"function\s+Invoke-PipQuiet\s*\{.*?\n\}", content, re.DOTALL
        )
        assert m, "脚本应定义 Invoke-PipQuiet 函数"
        body = m.group(0)
        assert '$ErrorActionPreference = "Continue"' in body, "Invoke-PipQuiet 应临时切 Continue"
        assert "$ErrorActionPreference = $prevEAP" in body, "Invoke-PipQuiet 应恢复原 EAP"
        assert "$exitCode = $LASTEXITCODE" in body, "Invoke-PipQuiet 应捕获原生命令退出码"
        assert "return $exitCode" in body, "Invoke-PipQuiet 应返回退出码（函数作用域内 $LASTEXITCODE 不向调用者传播）"
        assert "2>&1 | Out-Null" in body.replace("2>&1|Out-Null", "2>&1 | Out-Null"), (
            "Invoke-PipQuiet 应合并 stderr 丢弃输出（2>&1 | Out-Null）"
        )
        try_pos = body.find("try {")
        catch_pos = body.find("} catch")
        restore_pos = body.find("$ErrorActionPreference = $prevEAP")
        assert -1 < try_pos < catch_pos < restore_pos, "EAP 恢复应在 try/catch 之后执行"
        assert "$exitCode = 1" in body, "Invoke-PipQuiet 异常/默认路径应视为失败（exitCode=1）"

    def test_pip_calls_use_safe_wrapper(self):
        content = _content()
        for pat, what in [
            (r"&\s*\$VenvPy\s+-m\s+ensurepip", "ensurepip 应走 Invoke-PipQuiet"),
            (r"&\s*\$VenvPy\s+\$getPkg", "get-pip.py 应走 Invoke-PipQuiet"),
            (r"&\s*\$VenvPip\s+install", "pip install 应走 Invoke-PipQuiet"),
        ]:
            hits = re.findall(pat, content)
            assert not hits, f"{what}（仍发现 {len(hits)} 处裸调用）"
        calls = re.findall(r"Invoke-PipQuiet\s+\$V(?:envPy|envPip)\b", content)
        assert len(calls) >= 8, f"Invoke-PipQuiet 调用应 >= 8 处（实际 {len(calls)}）"

    def test_grape_cli_still_checks_exitcode(self):
        content = _content()
        assert "falling back to online" in content, "离线失败回退在线的文案应保留"
        assert "grape CLI installed (online)" in content, "在线安装成功文案应保留"
        assert "grape-cli install failed" in content, "grape-cli 失败 warning 文案应保留（不升级为 Fail）"
        m = re.search(r"安装 grape CLI.*?(?=# ===== 5\.)", content, re.DOTALL)
        assert m, "应存在 grape CLI 安装段"
        seg = m.group(0)
        assert seg.count("$rc = Invoke-PipQuiet") >= 3, (
            f"grape-cli 段应保留 >= 3 处退出码判断（实际 {seg.count('$rc = Invoke-PipQuiet')}）"
        )
        assert seg.count("if ($rc -eq 0)") >= 3, "grape-cli 段应保留 >= 3 处 if ($rc -eq 0) 判断"
        assert "$LASTEXITCODE -eq 0" not in seg, (
            "grape-cli 段不得用 $LASTEXITCODE 判断（函数作用域内不传播，恒读到 stale 值）"
        )

    def test_idempotent_relevant_assertions_unchanged(self):
        content = _content()
        assert "Test-Path $VenvPy" in content, "venv 复用判断（Test-Path $VenvPy）应保留"
        assert "Test-Path $EnvFile" in content, "凭据保留判断（Test-Path $EnvFile）应保留"
        assert ".upgrade-backup" in content, "升级备份目录逻辑应保留"
