"""引擎 descriptor 注册表：canonical/别名、发现命令、探活、用量模式、能力声明。

模型配置的**位置**不在 descriptor 里声明：各引擎配置格式与定位方式不同
（yaml/json/toml、单文件/多 profile glob、`*_HOME` 环境变量覆盖），解析与
文件指纹都由 `engine_model` 的解析器与 `_config_signature` 承担。descriptor
再写一份路径只会与实现分叉——改声明不改代码时探测静默返回空串。
"""
from __future__ import annotations

import json
import math
import os
import threading

from src.kernel.config import log

_DESCRIPTOR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "descriptors")

_PROTOCOLS = ("acp", "ndjson", "uhp", "ghost")
_PROBE_MODES = ("cli_run", "acp_handshake", "none")
_USAGE_MODES = ("none", "event_stream", "hermes_cumulative",
                "hwcloud_offset", "opencode_watermark",
                "aishell_dsh_watermark",   # arch 基线二期解析轨（M1 记录水位），融合保留
                "atomcode_session",        # Issue #6456：会话 .events 账本（账本优先、直报兜底）
                "dsh_session")             # Issue #6456：dsh 会话账本（~/.dsh/sessions，账本优先）

_singleton: "EngineDescriptorRegistry | None" = None


def _acp_impl_tokens() -> dict:
    from src.domains.runtime.engine.probe_dispatch import _ACP_IMPLS
    return _ACP_IMPLS


class DescriptorValidationError(ValueError):
    pass
_singleton_lock = threading.Lock()


class EngineDescriptorRegistry:

    def __init__(self, directory: str = _DESCRIPTOR_DIR):
        self._dir = directory
        self._by_canonical: dict[str, dict] = {}
        self._by_alias: dict[str, str] = {}
        # 逐文件校验失败的记录（canonical/文件名 → 错误消息），供运维侧
        # 可见性消费；加载不再因单份坏 descriptor 整体中断。
        self.invalid: dict[str, str] = {}
        self._load()


    def _load(self) -> None:
        if not os.path.isdir(self._dir):
            return
        for fname in sorted(os.listdir(self._dir)):
            if not fname.endswith(".json"):
                continue
            path = os.path.join(self._dir, fname)
            # Issue #5126 复审 Required：单份 descriptor 校验失败只隔离该
            # 引擎（log.error + invalid 记录 + 跳过），不得中断整个
            # _load()——get_registry() 单例构造失败会让 discover_backends/
            # 探活/mgmt engines meta 全灭，把「单引擎探活失败」放大成
            # 「全机引擎不可用」，比修复前的症状更糟（现场形态恰好是
            # 部署树里有坏 descriptor）。
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
                if not isinstance(d, dict):
                    raise DescriptorValidationError(
                        f"{path}: descriptor 顶层必须是 JSON 对象（got {type(d).__name__}）")
                canonical = d.get("canonical") or fname[:-5]
                if canonical != fname[:-5]:
                    raise DescriptorValidationError(
                        f"{path}: descriptor 文件名须等于 canonical（got {canonical!r}）")
                self._validate(d, path, canonical)
            except (DescriptorValidationError, json.JSONDecodeError,
                    OSError, KeyError, TypeError, AttributeError, ValueError) as e:
                log.error(f"descriptor invalid, engine skipped: {path}: {e}")
                self.invalid[fname[:-5]] = f"{path}: {e}"
                continue
            self._by_canonical[canonical] = d
            for alias in d.get("aliases", []):
                self._by_alias[self._alias_key(alias)] = canonical
        if self.invalid:
            # 启动汇总告警（#5126 QA Required）：坏 descriptor 只有一行
            # error 易被淹没，汇总成一条 WARN 让「哪些引擎因配置坏被隔离」
            # 在日志里一次可读。worker 侧上报不在本 PR（避免一次性改动面
            # 过大），见 docs/issue-5126/plan.md 缺口记录。
            log.warning("descriptor registry: %d engine(s) skipped as invalid: %s"
                        % (len(self.invalid), self.invalid))

    @staticmethod
    def _alias_key(name) -> str:
        return str(name or "").strip().lower()

    @staticmethod
    def _validate(d: dict, path: str, canonical: str = "") -> None:
        def _err(msg: str) -> None:
            raise DescriptorValidationError(f"{path}: {msg}")

        if d.get("protocol") not in _PROTOCOLS:
            _err(f"protocol 值域: {d.get('protocol')}")
        if "cli" not in d.get("discover", {}):
            _err("discover.cli 必备")
        if "name" not in d.get("display", {}):
            _err("display.name 必备")
        probe = d.get("probe", {})
        if probe.get("mode") not in _PROBE_MODES:
            _err(f"probe.mode 值域: {probe.get('mode')}")
        if "command" not in probe:
            _err("probe.command 必备")
        if probe.get("mode") == "acp_handshake":
            impl = probe.get("impl")
            if not impl:
                _err("probe.mode=acp_handshake 须有 probe.impl（分派器实现 token）")
            _registered = _acp_impl_tokens()
            if impl not in _registered:
                _err(f"probe.impl={impl!r} 未在 probe_dispatch._ACP_IMPLS 注册"
                     f"（canonical={canonical or '<unknown>'}；已注册: "
                     f"{sorted(_registered)}）")
        if probe.get("light_args") is not None:
            if not (isinstance(probe["light_args"], list) and probe["light_args"]):
                _err("probe.light_args 须为非空列表")
        if probe.get("expect_stdout_contains") is not None:
            expect = probe["expect_stdout_contains"]
            if not isinstance(expect, str) or not expect.strip():
                _err("probe.expect_stdout_contains 须为非空字符串")
        # probe.timeout 只被 cli_run 分支消费（probe_dispatch.probe_timeout_budget）；
        # acp_handshake 引擎的超时由 ACP deadline 链路承担，在此声明不生效。
        if probe.get("timeout") is not None:
            _t = probe["timeout"]
            # JSON 的 1e999 解析为 inf，只查 int/float 与 >0 会让它过校验、再被
            # 消费侧 isfinite 静默回退缺省——声明值被忽略而无人得知。
            if (isinstance(_t, bool) or not isinstance(_t, (int, float))
                    or not math.isfinite(_t) or _t <= 0):
                _err("probe.timeout 须为正的有限数（秒）")
        if not isinstance(d.get("capabilities", {}).get("sandbox_installable"), bool):
            _err("capabilities.sandbox_installable 必备布尔")
        if "session_resume" in d.get("capabilities", {}) \
                and not isinstance(d.get("capabilities", {}).get("session_resume"), bool):
            _err("capabilities.session_resume 须为布尔")
        if d.get("usage", {}).get("mode") not in _USAGE_MODES:
            _err(f"usage.mode 值域: {d.get('usage', {}).get('mode')}")


    def __contains__(self, name: str) -> bool:
        return self.get(name) is not None

    def get(self, name: str | None) -> dict | None:
        n = self._alias_key(name)
        if not n:
            return None
        if n in self._by_canonical:
            return self._by_canonical[n]
        canonical = self._by_alias.get(n)
        return self._by_canonical.get(canonical) if canonical else None

    def resolve(self, name: str | None) -> str:
        """Exact canonical/alias resolution (case-insensitive).

        Returns the canonical engine only when ``name`` equals a canonical id or a
        declared alias. Unlike ``prefix_map``/``canonical_engine`` there is no
        prefix inference: any other string (instance names, uid strings, probe
        names) resolves to ``""`` so callers can fail closed instead of guessing.
        """
        n = self._alias_key(name)
        if not n:
            return ""
        if n in self._by_canonical:
            return n
        return self._by_alias.get(n, "")

    def all(self) -> dict[str, dict]:
        return dict(self._by_canonical)

    def count(self) -> int:
        return len(self._by_canonical)

    def prefix_map(self) -> dict[str, str]:
        m = {}
        for canonical, d in self._by_canonical.items():
            if d.get("is_default") or d.get("protocol") == "ghost":
                continue
            m[canonical] = canonical
            for alias in d.get("aliases", []):
                m[self._alias_key(alias)] = canonical
        return m

    def discover_map(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for c, d in self._by_canonical.items():
            m = {"cli": d["discover"]["cli"], "pip": d["discover"].get("pip", "")}
            if d["discover"].get("capability"):
                m["capability"] = d["discover"]["capability"]
            if d["discover"].get("reject_capability"):
                m["reject_capability"] = d["discover"]["reject_capability"]
            out[c] = m
        return out

    def probe_commands(self) -> dict[str, list[str]]:
        return {c: list(d["probe"]["command"])
                for c, d in self._by_canonical.items() if d["probe"]["mode"] == "cli_run"}

    def light_probe_args(self, name: str | None) -> list[str]:
        d = self.get(name)
        if d is None:
            return ["--version"]
        return list(d.get("probe", {}).get("light_args") or ["--version"])

    def probe_local_acp_deep_check(self, name: str | None) -> bool:
        d = self.get(name)
        if d is None:
            return False
        return bool(d.get("probe", {}).get("local_acp_deep_check"))

    def usage_mode(self, name: str | None) -> str:
        d = self.get(name)
        if d is None:
            return "none"
        return d.get("usage", {}).get("mode") or "none"

    def sandbox_probe_engines(self) -> list[str]:
        out = []
        for canonical in sorted(self._by_canonical):
            d = self._by_canonical[canonical]
            if not d.get("capabilities", {}).get("sandbox_installable"):
                continue
            out.append(d.get("sandbox", {}).get("probe_cli") or canonical)
        return out

    def sandbox_engine_names(self) -> frozenset:
        """Names that identify a sandbox-installable engine.

        Holds the canonical engine id as well as the in-box CLI name
        (``sandbox.probe_cli``): registration stores the canonical engine slot in
        runtime names, so a whitelist of CLI names alone never matches a
        ``hwcloud:...`` composite name.
        """
        out = set(self.sandbox_probe_engines())
        for canonical, d in self._by_canonical.items():
            if d.get("capabilities", {}).get("sandbox_installable"):
                out.add(canonical)
        return frozenset(out)

    def im_session_valid_names(self) -> frozenset:
        return frozenset(
            c for c, d in self._by_canonical.items()
            if d.get("capabilities", {}).get("im_session_valid")
        )

    def supports_session_resume(self, name: str | None) -> bool:
        d = self.get(name)
        if d is None:
            return False
        caps = d.get("capabilities") or {}
        declared = caps.get("session_resume")
        if isinstance(declared, bool):
            return declared
        if d.get("protocol") == "acp":
            return True
        return d.get("canonical") in ("opencode", "hermes")

    def page_type(self, name: str | None) -> str:
        d = self.get(name)
        if d is None:
            return ""
        disp = d.get("display", {})
        return disp.get("page_type") or (name or "")

    def device_type_engines(self) -> list[str]:
        return sorted(
            c for c, d in self._by_canonical.items()
            if d.get("display", {}).get("device_types")
        )

    def sandbox_acp_deep_check(self, name: str | None) -> bool:
        d = self.get(name)
        return bool(d and d.get("sandbox", {}).get("acp_deep_check"))


def supports_session_resume(engine_name: str | None) -> bool:
    from src.domains.runtime.engine.instances import canonical_engine

    try:
        return get_registry().supports_session_resume(canonical_engine(engine_name))
    except Exception:  # noqa: BLE001 - 能力判定失败一律按不可续跑（升级告警兜底）
        return False


def get_registry() -> EngineDescriptorRegistry:
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = EngineDescriptorRegistry()
        return _singleton
