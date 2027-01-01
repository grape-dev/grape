from __future__ import annotations

import json
from abc import ABC, abstractmethod
from typing import Callable, Iterable

from src.kernel.config import log
from src.kernel.ports._base import PortNotBound
from src.kernel.startup_metrics import record_startup_degraded
from src.domains.runtime.vcs.card_contract import (
    PlatformCardContractClient,
    PlatformCardContractError,
    PlatformCardUnavailableError,
)


_WEBHOOK_DECLARATION_FIELDS = (
    "webhook_action_map",
    "webhook_body_paths",
    "webhook_content_key_paths",
    "webhook_redact_keys",
    "webhook_object_family_paths",
)
_CARD_EXTENSION_FIELDS = ("pr_web_path", "scheme", "webhook_secret_mode", "webhook_path_b",
                          "webhook_sig_header", "webhook_sig_prefix",
                          "webhook_create_form", "owner_is_namespace",
                          "clone_url_template",
                          "invite_permission", "invite_permission_by_owner_type",
                          "maintainer_roles", "maintainer_roles_by_owner_type")


_ABSENT_SCALARS = (None, "")


def _declaration_absent(raw: dict, key: str) -> bool:
    if key not in raw:
        return True
    value = raw.get(key)
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        return len(value) == 0
    return value in _ABSENT_SCALARS


class PlatformCardSource(ABC):

    name: str = "unknown"

    @abstractmethod
    def raws(self) -> "dict[str, dict]":
        pass

    def __repr__(self) -> str:
        return f"<{type(self).__name__} name={self.name}>"


class MetaOverlaySource(PlatformCardSource):

    name = "meta"

    def __init__(self, read_text: Callable[[], str]):
        self._read_text = read_text

    def raws(self) -> "dict[str, dict]":
        try:
            raw_cfg = self._read_text() or ""
        except Exception as e:
            log.debug(f"platform_card: read meta failed ({e}), using defaults")
            return {}
        if not raw_cfg:
            return {}
        try:
            data = json.loads(raw_cfg)
        except Exception as e:
            log.warning(f"platform_card: vcs_providers_config 解析失败: {e}")
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(p): dict(raw or {}) for p, raw in data.items()
                if isinstance(raw, dict)}


class FileDirCardSource(PlatformCardSource):

    name = "file"

    def __init__(self, dir_path: str, read_raws: Callable[[str], "dict[str, dict]"],
                 isdir: Callable[[str], bool] | None = None):
        import os as _os

        self.dir_path = dir_path
        self._read_raws = read_raws
        self._isdir = isdir or _os.path.isdir

    def available(self) -> bool:
        return bool(self._isdir(self.dir_path))

    def raws(self) -> "dict[str, dict]":
        if not self.available():
            log.warning(f"platform_card: 配置目录缺失 {self.dir_path}，回退代码内置默认")
            return {}
        try:
            return self._read_raws(self.dir_path)
        except Exception as e:
            log.error(f"platform_card: 读文件卡失败 {self.dir_path}: {e}")
            return {}


class BuiltinCardSource(PlatformCardSource):

    name = "builtin"

    def __init__(self, defaults: "dict[str, dict]"):
        self._defaults = defaults

    def raws(self) -> "dict[str, dict]":
        return {p: dict(raw) for p, raw in self._defaults.items()}


class OwnerTableCardSource(PlatformCardSource):

    name = "table"

    def __init__(self, read_rows: Callable[..., "list[dict]"] | None = None,
                 ready: Callable[[], bool] | None = None,
                 has_owner_dsn: Callable[[], bool] | None = None,
                 skip_columns: Iterable[str] = ()):
        self._read_rows = read_rows
        self._ready = ready
        self._has_owner_dsn = has_owner_dsn
        self._skip = set(skip_columns)

    def _rows(self, enabled_only: bool) -> "list[dict]":
        if self._read_rows is not None:
            return self._read_rows(enabled_only=enabled_only)
        from src.kernel.gsb.provider import get_service

        return get_service("mgmt").get_repo_platform_cards(enabled_only=enabled_only)

    def _ready_state(self) -> bool:
        if self._ready is not None:
            return bool(self._ready())
        from src.domains.platform.public import is_table_backed

        return bool(is_table_backed())

    def _owner_dsn_state(self) -> str:
        probe = self._has_owner_dsn
        if probe is None:
            try:
                from src.kernel import db_registry

                probe = lambda: db_registry.uses_own_dsn("mgmt")
            except Exception:
                return "unknown"
        try:
            return "yes" if probe() else "no"
        except Exception:
            return "unknown"

    def raws(self) -> "dict[str, dict]":
        try:
            if not self._ready_state():
                log.debug("platform_card: 平台对象表未就绪（is_table_backed=False，"
                          f"owner_dsn={self._owner_dsn_state()}），跳过本地表读卡；"
                          "契约接口/文件卡/代码默认仍生效")
                return {}
            rows = self._rows(enabled_only=True) or []
        except PortNotBound as e:
            record_startup_degraded("card_source", "port_not_bound")
            log.debug("platform_card: kernel port 未就绪（启动窗口内属预期时序），"
                      f"本次表读卡让位给契约/文件卡/代码默认: {e}")
            return {}
        except Exception as e:
            record_startup_degraded("card_source", "read_failed")
            log.warning(f"repo_platforms table read failed, fallback to meta+file: {e}")
            return {}
        out: dict[str, dict] = {}
        for row in rows:
            provider = str((row or {}).get("provider") or "")
            if not provider:
                continue
            from src.domains.runtime.vcs.card_projection import row_to_card_raw
            out[provider] = row_to_card_raw(row, row.keys(), self._skip)
        return out


class CardOverridesSource(PlatformCardSource):

    name = "overrides"

    def __init__(self, read_text: Callable[[], str]):
        self._read_text = read_text

    def raws(self) -> "dict[str, dict]":
        from src.domains.runtime.vcs.card_overrides import CardOverrides

        try:
            return CardOverrides.from_json(self._read_text() or "").by_provider
        except Exception as e:
            log.warning(f"platform_card: vcs_platform_overrides 解析失败: {e}")
            return {}


class ServerContractCardSource(PlatformCardSource):

    name = "server contract"

    def __init__(self, client: PlatformCardContractClient | None = None):
        self._client = client or PlatformCardContractClient()
        self.degraded = ""

    def raws(self) -> "dict[str, dict]":
        self.degraded = ""
        if not self._client.configured():
            return {}
        try:
            cards = self._client.fetch_cards()
        except PlatformCardUnavailableError as e:
            self.degraded = "contract_unavailable"
            log.warning(f"platform_card: 服务端平台卡契约**通道不可用**（{e}）"
                        "——回落文件卡/代码默认；任务侧会看到 code="
                        "platform_card_contract_unavailable（不是「平台未注册」）")
            return {}
        except PlatformCardContractError as e:
            self.degraded = "contract_error"
            log.warning(f"platform_card: 服务端平台卡契约取卡失败（{e}）"
                        "——回落文件卡/代码默认")
            return {}
        if not cards:
            self.degraded = "contract_empty"
        from src.domains.runtime.vcs.card_projection import row_to_card_raw
        return {p: row_to_card_raw(raw, raw.keys()) for p, raw in cards.items()}


class PlatformCardAssembler:

    def __init__(self, meta: MetaOverlaySource,
                 file_source: FileDirCardSource,
                 builtin: BuiltinCardSource,
                 fallback_sources: "Iterable[PlatformCardSource]",
                 overrides_source: PlatformCardSource | None = None):
        self.last_degraded = ""
        self.meta = meta
        self.file_source = file_source
        self.builtin = builtin
        self.fallback_sources = tuple(fallback_sources)
        self.overrides_source = overrides_source


    def assemble_raws(self) -> "dict[str, dict]":
        if self.file_source.available():
            base = dict(self.file_source.raws())
        else:
            self.file_source.raws()
            base = self.builtin.raws()

        self.last_degraded = ""
        table_raws: dict[str, dict] = {}
        for source in self.fallback_sources:
            raws = source.raws()
            _deg = str(getattr(source, "degraded", "") or "")
            if _deg and _deg != "contract_empty" and not self.last_degraded:
                self.last_degraded = _deg
            if not raws:
                continue
            for provider, raw in raws.items():
                base[provider] = dict(self._credential_fields_from_base(raw, base.get(provider)))
                table_raws[provider] = dict(base[provider])
            log.info(f"platform cards from {source.name}: {sorted(raws)}")
            break

        for provider, raw in self.meta.raws().items():
            if provider in table_raws:
                continue
            merged = dict(base.get(provider) or {})
            merged.update(raw)
            base[provider] = merged

        if self.overrides_source is not None:
            for provider, raw in self.overrides_source.raws().items():
                if provider in table_raws:
                    continue
                base[provider] = {**(base.get(provider) or {}), **raw}

        if self.overrides_source is not None:
            _ov = self.overrides_source.raws()
            for _p, _fields in _ov.items():
                if _p in table_raws:
                    continue
                if _p in base and _fields:
                    _merged = dict(base[_p])
                    _merged.update(_fields)
                    base[_p] = _merged
            if _ov:
                log.info(f"platform card overrides applied: {sorted(_ov)}")
        return base


    @staticmethod
    def _credential_fields_from_base(raw: dict, base_raw: "dict | None") -> dict:
        from src.domains.runtime.vcs.card_projection import SEMANTIC_EMPTY_KEYS

        merged = dict(raw)
        base = base_raw or {}
        for key in SEMANTIC_EMPTY_KEYS:
            if _declaration_absent(merged, key):
                if key in base:
                    merged[key] = base[key]
                else:
                    merged.pop(key, None)
        for key in _WEBHOOK_DECLARATION_FIELDS + _CARD_EXTENSION_FIELDS:
            if _declaration_absent(merged, key) and key in base:
                merged[key] = base[key]
        return merged


    def build(self, builder: Callable[[str, dict], object],
              error_type: "type[Exception]") -> dict:
        cards = {}
        for provider, raw in self.assemble_raws().items():
            try:
                cards[provider] = builder(provider, raw)
                continue
            except error_type as e:
                fallback_raw = (self.file_source.raws().get(provider)
                                if self.file_source.available() else None)
                if fallback_raw is not None:
                    log.warning(f"platform_card: {provider} meta 合并卡非法（{e}），回退文件卡")
                    try:
                        cards[provider] = builder(provider, fallback_raw)
                        continue
                    except error_type as e2:
                        e = e2
                log.error(f"platform_card: {provider} 卡构建失败: {e}（整卡拒绝）")
        return cards

def default_assembler(config_dir: str,
                      read_config_dir: Callable[[str], "dict[str, dict]"],
                      defaults: "dict[str, dict]",
                      *,
                      read_meta: Callable[[], str] | None = None,
                      table_source: PlatformCardSource | None = None,
                      server_source: PlatformCardSource | None = None,
                      overrides_source: PlatformCardSource | None = None,
                      ) -> PlatformCardAssembler:
    meta = MetaOverlaySource(read_meta or _read_meta_via_mgmt)
    file_source = FileDirCardSource(config_dir, read_config_dir)
    builtin = BuiltinCardSource(defaults)
    fallbacks = [src for src in (table_source, server_source) if src is not None]
    return PlatformCardAssembler(meta=meta, file_source=file_source,
                                 builtin=builtin, fallback_sources=fallbacks,
                                 overrides_source=overrides_source)


def _read_meta_via_mgmt() -> str:
    from src.domains.mgmt import public as _mgmt_public

    return _mgmt_public.get_meta_value("vcs_providers_config") or ""
