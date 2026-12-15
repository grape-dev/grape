from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol, TypedDict, runtime_checkable

log = logging.getLogger("sandbox-backends")


@dataclass
class ParsedConfig:
    endpoint: str
    api_key: str
    max_sandboxes: int = 10
    extra_config: dict = field(default_factory=dict)
    templates: list[dict] = field(default_factory=list)


class RuntimeConfig(TypedDict):
    platform: str
    name: str
    api_url: str
    api_key: str
    max_sandboxes: int


@dataclass
class FormField:
    name: str
    type: str
    label: str = ""
    help: str = ""
    default: Any = ""
    required: bool = False
    placeholder: str = ""
    options: list[dict] = field(default_factory=list)


@dataclass
class FormGroup:
    title: str = ""
    fields: list[FormField] = field(default_factory=list)
    show_when: str = ""


@dataclass
class FormSchema:
    groups: list[FormGroup] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "groups": [
                {
                    "title": g.title,
                    "show_when": g.show_when,
                    "fields": [
                        {
                            "name": f.name, "type": f.type, "label": f.label,
                            "help": f.help, "default": f.default,
                            "required": f.required, "placeholder": f.placeholder,
                            "options": f.options,
                        }
                        for f in g.fields
                    ],
                }
                for g in self.groups
            ]
        }


def coerce_provider_id(value) -> "int | str":
    if value is None or value == "":
        return 0
    s = str(value).strip()
    return int(s) if s.isdigit() else s


@runtime_checkable
class PlatformAdapter(Protocol):

    platform: str
    display_name: str
    priority: int
    is_cloud: bool

    def build_provider(self, *, audit, credential, seccomp, alert_engine, config):
        ...

    def parse_config_file(self, raw: dict) -> ParsedConfig:
        ...

    def normalize_db_config(self, db_row: dict) -> RuntimeConfig:
        ...

    def prepare_artifacts(self, config: dict, workdir: str, provider_id: "int | str") -> None:
        ...

    def validate_extra_config(self, raw: dict) -> dict:
        ...

    def health_check(self, config: dict) -> tuple[bool, str]:
        ...

    # --- 模板扫描（可选能力） ---
    def list_templates(self, config: dict) -> list[dict] | None:
        return None

    # --- 沙箱清点（可选能力，Issue #4453 W4/W5 收割与对账用） ---
    def list_sandboxes(self, config: dict) -> list[dict] | None:
        return None

    def sandbox_metadata(self, config: dict, sandbox_id: str) -> dict | None:
        return None

    def kill_sandbox(self, config: dict, sandbox_id: str) -> bool:
        ...

    def ui_schema(self) -> FormSchema:
        ...

    def cleanup(self, provider_id: "int | str", workdir: str) -> None:
        ...

    def build_transport(self, sandbox, hermes_bin: str, envs: dict):
        raise NotImplementedError



class TransportError(Exception):
    pass


class TransportTimeout(TransportError):
    pass


class TransportClosed(TransportError):
    pass


class ACPTransport(Protocol):
    def write(self, data: bytes) -> None: ...
    def readline(self, timeout: float = 30.0) -> str: ...
    def close(self) -> None: ...


def cert_artifact_key(provider_id, config: dict):
    _cuid = (config or {}).get("credential_uid") or ""
    _cuid = _cuid.strip()
    return _cuid[:8] if _cuid else provider_id
