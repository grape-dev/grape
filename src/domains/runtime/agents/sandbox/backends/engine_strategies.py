from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Protocol

log = logging.getLogger(__name__)



@dataclass
class SandboxContext:

    name: str
    supports_long_cmd: bool
    needs_entry_point_wrapper: bool
    run_cmd: Callable[..., tuple[int, str]]
    run_long_cmd: Callable[..., tuple[int, str]]
    write_file: Callable[[str, "str | bytes"], None]
    get_home: Callable[[], str]
    check_environment: Callable[[], None]

    llm_cred: dict | None = None
    repo_url: str = ""
    bot_token: str = ""
    work_branch: str = ""
    platform: str = ""

    _env_vars: dict = field(default_factory=dict)

    def inject_env_var(self, name: str, value: str) -> None:
        self._env_vars[name] = value

    @property
    def env_vars(self) -> dict:
        return dict(self._env_vars)



class PlatformAdapter(Protocol):

    name: str
    supports_long_cmd: bool
    needs_entry_point_wrapper: bool

    def run_cmd(self, cmd: str) -> tuple[int, str]: ...
    def run_long_cmd(self, cmd: str, timeout: int) -> tuple[int, str]: ...
    def write_file(self, path: str, content: "str | bytes") -> None: ...
    def get_home(self) -> str: ...
    def check_environment(self) -> None: ...



class DefaultInstaller:

    binary: str = ""
    install_cmd: str = ""
    supported_agents: set[str] = {"*"}
    supported_platforms: set[str] = {"*"}

    def install(self, ctx: SandboxContext) -> None:
        if self._verify_preinstalled(ctx):
            log.info(f"{self.binary} pre-installed")
        else:
            # 2. fallback 安装——仅本地沙箱（bwrap）允许。
            # 云沙箱（cubesandbox/devbox 等模板固化镜像）不支持现场安装：
            # 慢网沙箱内下载引擎会卡死建箱链（event29 同款教训：lazy pip 挂起 100s 超时）；
            # 引擎缺失=模板问题，应明确报错让用户换模板/修模板，而非现场下载掩盖。
            if (ctx.platform or "").lower() not in ("", "bwrap", "local"):
                raise RuntimeError(
                    f"{self.binary} 未在模板中预装（platform={ctx.platform} 云沙箱不支持自动安装引擎）——"
                    f"请使用预装该引擎的模板，或在平台侧为模板补充引擎后重新扫描")
            self._do_install(ctx)
        self._post_install(ctx)
        self._ensure_runtime_deps(ctx)
        self._ensure_entry_points(ctx)
        self._assert_version(ctx)

    def _post_install(self, ctx: SandboxContext) -> None:
        pass

    def _verify_preinstalled(self, ctx: SandboxContext) -> bool:
        ec, _ = ctx.run_cmd(f"{self.binary} --version 2>&1")
        return ec == 0

    def _do_install(self, ctx: SandboxContext) -> None:
        ec, tail = ctx.run_long_cmd(self.install_cmd, 1200)
        if ec != 0:
            raise RuntimeError(f"{self.binary} install failed (exit={ec}): {tail}")

    def _ensure_runtime_deps(self, ctx: SandboxContext) -> None:
        pass

    def _ensure_entry_points(self, ctx: SandboxContext) -> None:
        pass

    def _assert_version(self, ctx: SandboxContext) -> None:
        ec, ver = ctx.run_cmd(f"{self.binary} --version 2>&1 | head -1")
        if ec != 0:
            raise RuntimeError(f"{self.binary} version check failed: {ver}")

    def _has_python_pkg(self, ctx: SandboxContext, name: str) -> bool:
        ec, _ = ctx.run_cmd(f"python3 -c 'import {name}' 2>&1")
        return ec == 0


class HermesInstaller(DefaultInstaller):

    binary = "hermes"
    # hermes-agent 核心依赖要求 Python >=3.14（pyproject.toml 中 ; python_version >= '3.14'）
    # 一键脚本默认装 Python 3.11（过渡版本），PYTHON_VERSION=3.14 让脚本装 3.14 + 全部依赖
    # HERMES_INSTALL_DIR=/tmp/hermes：DevBox 根分区太小，装到 /tmp（tmpfs）
    install_cmd = (
        "export HERMES_INSTALL_DIR=/tmp/hermes PYTHON_VERSION=3.14 && "
        "curl -fsSL https://res1.hermesagent.org.cn/install.sh | bash"
    )
    acp_version = "0.9.0"
    supported_agents = {"hermes"}

    def _post_install(self, ctx: SandboxContext) -> None:
        ec, hermes_path = ctx.run_cmd("readlink -f $(which hermes 2>/dev/null) 2>/dev/null || which hermes 2>/dev/null || echo ''")
        hermes_path = hermes_path.strip()
        if not hermes_path:
            log.warning("hermes binary not found after install")
            return

        # 方案 A：写 ~/.bashrc + ~/.bash_profile + ~/.profile（幂等追加）
        # ~/.bashrc 的 interactivity guard 阻止 export 执行。
        # bash -l 优先读 ~/.bash_profile（存在则不读 ~/.profile），所以两个都写。
        bin_dir = hermes_path.rsplit('/', 1)[0]

        _path_export = f"export PATH=$PATH:{bin_dir}"
        for _rc_file in ("~/.bashrc", "~/.bash_profile", "~/.profile"):
            ctx.run_cmd(
                f"grep -q '{bin_dir}' {_rc_file} 2>/dev/null || echo '{_path_export}' >> {_rc_file}"
            )
        log.info(f"hermes PATH written to ~/.bashrc + ~/.bash_profile + ~/.profile: {bin_dir}")

        # 探测 Python 解释器——优先 venv，fallback 系统 python3
        venv_python = f"{bin_dir}/../venv/bin/python3"
        ec, py_check = ctx.run_cmd(f"test -f {venv_python} && echo ok || echo missing")
        if "ok" not in py_check:
            # fallback 0: bin_dir 本身就是 venv 的 bin/（预装模板场景——hermes 装在
            # /opt/hermes-venv/bin/hermes，同目录的 python3 就是它的解释器。
            # 之前漏了这级：直接落到系统 python3 → ACP 依赖装错环境 →
            # hermes acp 启动报 "ACP dependencies not installed" 立即退出 →
            # initialize 100s 超时）
            _venv_self = f"{bin_dir}/python3"
            ec, _py_check0 = ctx.run_cmd(f"test -f {_venv_self} && echo ok || echo missing")
            if "ok" in _py_check0:
                venv_python = _venv_self
            else:
                ec, ver_out = ctx.run_cmd("hermes --version 2>&1")
                for line in (ver_out or '').split('\n'):
                    if 'Install directory:' in line:
                        install_dir = line.split('Install directory:')[1].strip()
                        venv_python = f"{install_dir}/venv/bin/python3"
                        break
                ec, py_check2 = ctx.run_cmd(f"test -f {venv_python} && echo ok || echo missing")
                if "ok" not in py_check2:
                    venv_python = "python3"
                    log.info("hermes has no venv, using system python3 for deps")

        # 缓存 Python 解释器路径 + hermes 绝对路径（[沙箱迁移] PTY 启动脚本非 login
        # shell 不读 ~/.bashrc 的 PATH export——_find_hermes_bin 需要绝对路径，
        # 否则 hermes_bin 退化为裸命令名 → PTY 里 'hermes acp' not found →
        # initialize 100s 超时）
        ctx.inject_env_var("_HERMES_VENV_PYTHON", venv_python)
        ctx.inject_env_var("_HERMES_BIN", hermes_path)

    _core_deps = (
        "ruamel.yaml==0.18.16 python-dotenv==1.2.2 fire==0.7.1 "
        "httpx[socks]==0.28.1 rich==14.3.3 tenacity==9.1.4 jinja2==3.1.6 "
        "pydantic==2.13.4 prompt_toolkit==3.0.52 openai==2.24.0 "
        "certifi==2026.5.20 requests==2.33.0 packaging==26.0 "
        "Markdown==3.10.2 tzdata==2025.3 pathspec==1.1.1 websockets==15.0.1 "
        "psutil==6.1.0"
    )

    # ACP 协议依赖：agent-client-protocol==0.9.0（pyproject.toml [acp] extra）
    # 不用 hermes pm install——该子命令在 hermes v0.20.0 不存在。
    # 直接 pip install，和核心依赖同一策略。
    _acp_dep = "agent-client-protocol==0.9.0"

    def _ensure_runtime_deps(self, ctx: SandboxContext) -> None:
        venv_py = ctx._env_vars.get("_HERMES_VENV_PYTHON", "")
        if not venv_py:
            venv_py = "python3"
        log.info(f"hermes _ensure_runtime_deps: venv_py={venv_py}")

        # 0. 幂等探测——全部依赖已就位则直接返回（hwtunnel 断流重连后避免重跑）
        ec, _ = ctx.run_cmd(
            f"{venv_py} -c 'import ruamel.yaml, acp; from acp.schema import ModelInfo' 2>&1"
        )
        log.info(f"hermes deps idempotent check: ec={ec}")
        # [沙箱迁移] boto3 预装（event#29 根因）：hermes ACP initialize →
        # resolve_runtime_provider → resolve_provider 顺序 import provider 适配器
        # （含 bedrock_adapter）→ lazy_deps 触发 uv pip install boto3——在沙箱内
        # 国际网慢（resolve 43s + botocore 15MB 下载），initialize 100s 超时。
        # 放在幂等 return 之前：模板 venv 已含 acp/ruamel 但不含 boto3，
        # 幂等跳过后 lazy install 仍会在运行时卡住 initialize。
        ec_boto, _ = ctx.run_cmd(f"{venv_py} -c 'import boto3' 2>&1")
        if ec_boto != 0:
            # 版本钉 lazy_deps 的 provider.bedrock spec（boto3==1.42.89）——装最新版
            # _is_satisfied 版本不匹配仍会触发运行时重装卡 initialize
            ec_uv, tail_uv = ctx.run_long_cmd(
                "uv pip install --python " + venv_py + " 'boto3==1.42.89'"
                " --index-url https://pypi.tuna.tsinghua.edu.cn/simple 2>&1 | tail -3",
                180,
            )
            log.info(f"hermes boto3 preinstall: ec={ec_uv} tail={tail_uv[:200]}")
        if ec == 0:
            log.info("hermes venv deps already satisfied, skipping install")
            return

        ec, _ = ctx.run_cmd(f"{venv_py} -c 'import pip' 2>&1")
        if ec != 0:
            ctx.run_long_cmd(f"{venv_py} -m ensurepip --upgrade 2>&1 | tail -3", 60)

        # 2. 核心依赖——检测 ruamel 哨兵，缺失则装全部核心依赖
        ec, _ = ctx.run_cmd(f"{venv_py} -c 'import ruamel' 2>&1")
        log.info(f"hermes ruamel check: ec={ec}")
        if ec != 0:
            ec_pip, tail = ctx.run_long_cmd(
                f"{venv_py} -m pip install {self._core_deps}"
                " -i https://pypi.tuna.tsinghua.edu.cn/simple 2>&1 | tail -5",
                600,
            )
            log.info(f"hermes core deps pip install: ec={ec_pip} tail={tail[:200]}")

        ec, _ = ctx.run_cmd(f"{venv_py} -c 'import acp' 2>&1")
        log.info(f"hermes acp check: ec={ec}")
        if ec != 0:
            _ec_ep, _ = ctx.run_cmd(f"{venv_py} -m ensurepip 2>&1")
            if _ec_ep != 0:
                log.warning(f"hermes venv ensurepip failed: ec={_ec_ep}")
            ec_pip, tail = ctx.run_long_cmd(
                f"{venv_py} -m pip install {self._acp_dep}"
                " -i https://pypi.tuna.tsinghua.edu.cn/simple 2>&1 | tail -5",
                120,
            )
            log.info(f"hermes acp dep pip install: ec={ec_pip} tail={tail[:200]}")
            ec, _ = ctx.run_cmd(f"{venv_py} -c 'from acp.schema import ModelInfo' 2>&1")
            if ec != 0:
                log.error("acp installed but ModelInfo import failed — version mismatch?")
    def _ensure_entry_points(self, ctx: SandboxContext) -> None:
        ec, _ = ctx.run_cmd(f"{self.binary} --version 2>&1 | head -1")
        if ec == 0:
            log.info("hermes entry point OK (script-installed)")
        else:
            log.warning("hermes entry point not found after install")


class OpenCodeInstaller(DefaultInstaller):

    binary = "opencode"
    install_cmd = (
        "npm config set registry https://registry.npmmirror.com --global 2>/dev/null; "
        "npm install -g opencode-ai 2>&1 | tail -5"
    )
    supported_agents = {"opencode"}



class DefaultConfigurator:

    def configure(self, ctx: SandboxContext) -> None:
        cred = ctx.llm_cred
        if not cred or not cred.get("api_key"):
            log.warning(f"no LLM credentials, config skipped for {ctx.name}")
            return
        content, env_var = self._build_config(cred)
        home = ctx.get_home()
        path = self._config_path(home)
        import shlex
        dir_path = '/'.join(path.rsplit('/', 1)[:-1])
        ctx.run_cmd(f"mkdir -p {shlex.quote(dir_path)}")
        ctx.write_file(path, content)
        ctx.inject_env_var(env_var, cred.get("api_key", ""))
        self._inject_extra_env(ctx)
        log.info(f"engine config written to {path}")

    def _inject_extra_env(self, ctx: SandboxContext) -> None:
        pass

    def _build_config(self, cred: dict) -> tuple[str, str]:
        raise NotImplementedError

    def _config_path(self, home: str) -> str:
        raise NotImplementedError


class HermesConfigurator(DefaultConfigurator):

    def _build_config(self, cred: dict) -> tuple[str, str]:
        api_key = cred.get("api_key", "")
        base_url = cred.get("base_url", "")
        model = cred.get("model", "gpt-4o")
        provider = cred.get("provider", "openai")

        env_var = "HERMES_API_KEY"

        hermes_provider = "custom" if base_url else "openai"

        hermes_yaml = (
            f"model:\n"
            f"  default: {model}\n"
            f"  provider: {hermes_provider}\n"
            f"  base_url: {base_url or 'https://api.openai.com/v1'}\n"
            f"  api_key: ${{{env_var}}}\n"
            f"  # llm_provider: {provider}  # 描述性，便于排查\n"
            f"database:\n"
            f"  journal_mode: wal\n"
            f"agent:\n"
            f"  max_turns: 500\n"
            f"security:\n"
            f"  allow_lazy_installs: false\n"
            f"  tirith_enabled: false\n"
        )
        return (hermes_yaml, env_var)

    def _config_path(self, home: str) -> str:
        return f"{home}/.hermes/config.yaml"


class OpenCodeConfigurator(DefaultConfigurator):

    def _build_config(self, cred: dict) -> tuple[str, str]:
        import json
        api_key = cred.get("api_key", "")
        base_url = cred.get("base_url", "")
        model = cred.get("model", "gpt-4o")
        provider = cred.get("provider", "openai")

        env_var = "OPENCODE_API_KEY"

        provider_name = "custom-llm" if base_url else "openai"
        opencode_json = {
            "$schema": "https://opencode.ai/config.json",
            "provider": {
                provider_name: {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": provider,
                    "options": {
                        "baseURL": base_url or "https://api.openai.com/v1",
                        "apiKey": f"{{env:{env_var}}}",
                    },
                    "models": {model: {"name": model}},
                }
            },
        }
        return (json.dumps(opencode_json, indent=2), env_var)

    def _config_path(self, home: str) -> str:
        return f"{home}/.config/opencode/opencode.json"


class CodeartsInstaller(DefaultInstaller):

    binary = "codearts"
    install_cmd = ""
    supported_agents = {"codearts"}

    def _verify_preinstalled(self, ctx: SandboxContext) -> bool:
        ec, _ = ctx.run_cmd("codearts --version 2>&1 || ~/.codeartsdoer/installers/codearts --version 2>&1")
        if ec != 0:
            return False
        ec2, _ = ctx.run_cmd("test -f ~/.cache/codeartsdoer/models-cache.json && echo ok")
        if ec2 != 0:
            log.warning("codearts models-cache.json not found—xcenter 503 will be fatal")
        return True

    def _do_install(self, ctx: SandboxContext) -> None:
        raise RuntimeError(
            "codearts is not pre-installed in sandbox template. "
            "Please use a CubeSandbox template with codearts pre-installed "
            "(~/.codeartsdoer/installers/)."
        )

    def _post_install(self, ctx: SandboxContext) -> None:
        _path_export = 'export PATH=$PATH:~/.codeartsdoer/installers'
        for _rc_file in ("~/.bashrc", "~/.bash_profile", "~/.profile"):
            ctx.run_cmd(
                f"grep -q '.codeartsdoer/installers' {_rc_file} 2>/dev/null "
                f"|| echo '{_path_export}' >> {_rc_file}"
            )
        log.info("codearts PATH written to ~/.bashrc + ~/.bash_profile + ~/.profile")



class CodeartsConfigurator(DefaultConfigurator):

    env_var = "CODEARTS_API_KEY"

    def configure(self, ctx: SandboxContext) -> None:
        cred = ctx.llm_cred
        if not cred or not cred.get("api_key"):
            log.warning(f"no LLM credentials, config skipped for {ctx.name}")
            return

        home = ctx.get_home()
        path = self._config_path(home)
        import json, shlex

        ec, existing = ctx.run_cmd(f"cat {shlex.quote(path)} 2>/dev/null")
        if ec == 0 and existing.strip():
            try:
                cfg = json.loads(existing)
                # 读改写：删 apiKey + 加 env 字段 + 改 baseURL（cred 有就改）
                # 保留镜像的 provider/models/api/lsp/$schema 等配置
                #
                # codearts DB migration 会把 config 中的 apiKey 加密成 enc:v3（绑定
                # hostname:username）。CubeSandbox 每次创建 hostname 不同 → enc:v3 解密
                # 失败 → apiKey 丢失 → 401。
                #
                # 方案：用 codearts 官方 env 字段（provider.<id>.env）绕过 config 文件
                # 的 apiKey 字段。codearts 在读取 API key 时直接从环境变量取值，不经过
                # 加密/解密流程，migration 不会干扰。
                # 参考：华为云帮助中心 — provider.<提供商ID>.env 环境变量回退机制
                for provider in cfg.get("provider", {}).values():
                    if isinstance(provider, dict):
                        provider.setdefault("options", {}).pop("apiKey", None)
                        provider["env"] = [self.env_var]
                        if cred.get("base_url"):
                            provider["options"]["baseURL"] = cred["base_url"]
                ctx.write_file(path, json.dumps(cfg, indent=2, ensure_ascii=False))
                log.info(f"codearts config patched (apiKey + baseURL): {path}")
            except json.JSONDecodeError:
                log.warning(f"codearts_cli.json parse failed, falling back to full write")
                content, env_var = self._build_config(cred)
                ctx.write_file(path, content)
        else:
            content, env_var = self._build_config(cred)
            ctx.write_file(path, content)
            log.info(f"codearts config written (full, from cred): {path}")

        ctx.inject_env_var(self.env_var, cred.get("api_key", ""))
        self._inject_extra_env(ctx)

    def _build_config(self, cred: dict) -> tuple[str, str]:
        import json
        api_key = cred.get("api_key", "")
        base_url = cred.get("base_url", "")
        model = cred.get("model", "")
        provider = cred.get("provider", "")

        # cred 必须有 model 和 base_url——不猜测默认值
        if not model:
            raise ValueError(
                "codearts fallback config: cred has no model. "
                "User must configure model in LLM credentials."
            )
        if not base_url:
            raise ValueError(
                "codearts fallback config: cred has no base_url. "
                "User must configure base_url in LLM credentials."
            )

        if provider:
            provider_name = provider
        else:
            from urllib.parse import urlparse
            provider_name = urlparse(base_url).hostname or "custom-llm"

        codearts_json = {
            "$schema": "https://opencode.ai/config.json",
            "provider": {
                provider_name: {
                    "name": provider or provider_name,
                    "api": "openai",
                    "env": [self.env_var],
                    "options": {
                        "baseURL": base_url,
                    },
                    "models": {
                        model: {"id": model, "name": model},
                    },
                }
            },
            "model": f"{provider_name}/{model}",
            "lsp": False,
        }
        return (json.dumps(codearts_json, indent=2, ensure_ascii=False), self.env_var)

    def _config_path(self, home: str) -> str:
        return f"{home}/.codeartsdoer/codearts_cli.json"

    def _inject_extra_env(self, ctx: SandboxContext) -> None:
        ctx.inject_env_var("BUN_STDOUT_BUFFERING", "none")
        ctx.inject_env_var("BUN_STDERR_BUFFERING", "none")
        ctx.inject_env_var("CODEARTS_CLI_AK", "dummy")
        ctx.inject_env_var("CODEARTS_CLI_SK", "dummy")


class CodexInstaller(DefaultInstaller):

    binary = "codex"
    install_cmd = (
        "npm install -g @openai/codex 2>&1 | tail -3"
    )
    supported_agents = {"codex"}

    def _post_install(self, ctx: SandboxContext) -> None:
        ec, codex_path = ctx.run_cmd("readlink -f $(which codex 2>/dev/null) 2>/dev/null || which codex 2>/dev/null || echo ''")
        codex_path = (codex_path or '').strip()
        if not codex_path:
            log.warning("codex binary not found after install")
            return
        bin_dir = codex_path.rsplit('/', 1)[0]
        if bin_dir and bin_dir not in ('/usr/local/bin', '/usr/bin', '/bin'):
            _path_export = f"export PATH=$PATH:{bin_dir}"
            for _rc_file in ("~/.bashrc", "~/.bash_profile", "~/.profile"):
                ctx.run_cmd(
                    f"grep -q '{bin_dir}' {_rc_file} 2>/dev/null || echo '{_path_export}' >> {_rc_file}"
                )
            log.info(f"codex PATH written: {bin_dir}")


class CodexConfigurator(DefaultConfigurator):

    env_var = "OPENAI_API_KEY"

    def _build_config(self, cred: dict) -> tuple[str, str]:
        model = cred.get("model") or "gpt-4o"
        base_url = cred.get("base_url") or ""
        # OpenAI 官方端点不需要 base_url 覆盖；自定义兼容端点（opengw 等）写 base_url
        provider_block = f"""
[model_providers.grape]
name = "grape"
api_key_env_var = "OPENAI_API_KEY"
"""
        if base_url:
            provider_block += f'base_url = "{base_url}"\n'
        content = (
            f'model = "{model}"\n'
            f'model_provider = "grape"\n'
            f'{provider_block}'
        )
        return (content, self.env_var)


class HwcloudInstaller(DefaultInstaller):

    binary = "hwcloud"
    install_cmd = ""
    supported_agents = {"hwcloud"}

    def _do_install(self, ctx: SandboxContext) -> None:
        raise RuntimeError(
            "hwcloud(aishell) is not pre-installed in sandbox template. "
            "Please use a template with hwcloud CLI pre-installed."
        )


class HwcloudConfigurator(DefaultConfigurator):

    env_var = "HUAWEICLOUD_SDK_AK"

    def _build_config(self, cred: dict) -> tuple[str, str]:
        # aishell 不需要 LLM 模型配置——返回占位（configure 在无 api_key 时整体跳过）
        return ("", self.env_var)

    def _inject_extra_env(self, ctx: SandboxContext) -> None:
        cred = ctx.llm_cred or {}
        if cred.get("ak"):
            ctx.inject_env_var("HUAWEICLOUD_SDK_AK", str(cred.get("ak", "")))
        if cred.get("sk"):
            ctx.inject_env_var("HUAWEICLOUD_SDK_SK", str(cred.get("sk", "")))



@dataclass(frozen=True)
class EnginePlugin:
    installer: DefaultInstaller
    configurator: DefaultConfigurator


ENGINE_REGISTRY: dict[str, EnginePlugin] = {
    "hermes":   EnginePlugin(HermesInstaller(),   HermesConfigurator()),
    "opencode": EnginePlugin(OpenCodeInstaller(), OpenCodeConfigurator()),
    "codearts": EnginePlugin(CodeartsInstaller(), CodeartsConfigurator()),
    "codex":    EnginePlugin(CodexInstaller(),    CodexConfigurator()),
    "hwcloud":  EnginePlugin(HwcloudInstaller(),  HwcloudConfigurator()),
}


def get_engine_plugin(engine_type: str) -> EnginePlugin | None:
    return ENGINE_REGISTRY.get(engine_type.lower().strip())
