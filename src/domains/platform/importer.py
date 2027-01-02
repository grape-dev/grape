from __future__ import annotations

from src.kernel.config import log

import glob
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from src.kernel.config import CONFIG_DIR, log
from src.kernel.persistence.repositories_platform_object import (
    ChannelRepoLinkRepo,
    OAuthChannelRepo,
    RepoPlatformRepo,
)
from src.domains.platform.canonical import canonical_hash, strip_doc_keys
from src.domains.runtime.vcs.card_sources import _CARD_EXTENSION_FIELDS

PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
RESERVED_PROVIDERS = frozenset({"local", "default", "meta", "system", "admin", "session", "anonymous"})

CHANNELS_FILE = "oauth-providers.json"
LINK_FILE = "channel-repo-links.json"
PLATFORMS_DIR = "platforms"
STATE_META_KEY = "config_state"
LOCK_META_KEY = "config_import_lock"

CREDENTIAL_KEYS = ("client_id", "client_secret")


@dataclass
class Change:
    provider: str
    action: str
    reason: str = ""


@dataclass
class ScanReport:
    channels: list[Change] = field(default_factory=list)
    platforms: list[Change] = field(default_factory=list)
    links: dict[str, int] = field(default_factory=dict)
    orphaned: dict[str, list[str]] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    epoch_before: int = 0
    epoch_after: int = 0
    applied: bool = False

    @property
    def changed(self) -> int:
        acts = {"inserted", "updated", "restored"}
        return sum(1 for c in self.channels + self.platforms if c.action in acts)

    def summary(self) -> str:
        return (
            f"providers: channel={len(self.channels)} platform={len(self.platforms)} "
            f"changed={self.changed} "
            f"orphaned={sum(len(v) for v in self.orphaned.values())} failed={len(self.failed)} "
            f"epoch {self.epoch_before}->{self.epoch_after}"
        )



def _read_state() -> dict:
    from src.domains.mgmt.public import get_meta_value

    raw = get_meta_value(STATE_META_KEY) or ""
    if not raw:
        return {"epoch": 0, "migrated": False}
    try:
        data = json.loads(raw)
    except Exception:
        data = {}
    out = dict(data) if isinstance(data, dict) else {}
    out["epoch"] = int(out.get("epoch") or 0)
    out["migrated"] = bool(out.get("migrated"))
    return out


def _write_state(state: dict) -> None:
    from src.domains.mgmt.public import set_meta_value

    payload = dict(state)
    payload["epoch"] = int(payload.get("epoch") or 0)
    payload["migrated"] = bool(payload.get("migrated"))
    set_meta_value(STATE_META_KEY, json.dumps(payload))


def current_epoch() -> int:
    return _read_state()["epoch"]


def bump_epoch() -> int:
    st = _read_state()
    st["epoch"] = int(st.get("epoch") or 0) + 1
    _write_state(st)
    return st["epoch"]


def is_table_backed() -> bool:
    from src.kernel.persistence.engine import get_engine
    from sqlalchemy import select
    from src.kernel.persistence.models_platform_object import OAuthChannelModel

    st = _read_state()
    if st.get("migrated"):
        return True
    try:
        from sqlalchemy.orm import Session

        with Session(get_engine()) as s:
            return s.execute(select(OAuthChannelModel.id).limit(1)).first() is not None
    except Exception:
        return False


def mark_migrated() -> None:
    st = _read_state()
    st["migrated"] = True
    _write_state(st)


def acquire_import_lock(owner: str, ttl_s: int = 120) -> bool:
    from src.domains.mgmt.public import get_meta_value

    now = time.time()
    raw = get_meta_value(LOCK_META_KEY) or ""
    if raw:
        try:
            _o, _exp = raw.split("|", 1)
            if float(_exp) > now:
                return False
        except Exception as e:
            log.debug(f"platform importer: unparsable lock value {raw!r}: {e}")
    from src.domains.mgmt.public import set_meta_value

    set_meta_value(LOCK_META_KEY, f"{owner}|{now + ttl_s}")
    got = get_meta_value(LOCK_META_KEY) or ""
    return got.split("|", 1)[0] == owner


def release_import_lock(owner: str) -> None:
    from src.domains.mgmt.public import get_meta_value, set_meta_value

    raw = get_meta_value(LOCK_META_KEY) or ""
    if raw.split("|", 1)[0] == owner:
        set_meta_value(LOCK_META_KEY, "")



def _read_json(path: str) -> tuple[dict | None, str]:
    if not os.path.exists(path):
        return None, ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None, f"{os.path.basename(path)}: 顶层必须是对象"
        return data, ""
    except Exception as e:
        return None, f"{os.path.basename(path)}: JSON 解析失败: {e}"


def _valid_provider(provider: str) -> str:
    if not PROVIDER_RE.match(provider or ""):
        return f"provider 命名非法: {provider!r}（要求 ^[a-z][a-z0-9_-]{{1,31}}$）"
    if provider in RESERVED_PROVIDERS:
        return f"provider 使用保留字: {provider!r}"
    return ""


def _strip_credentials(raw: dict) -> tuple[dict, dict]:
    fields = dict(raw)
    creds: dict[str, str] = {}
    for key in CREDENTIAL_KEYS:
        if key in fields:
            val = fields.pop(key)
            if isinstance(val, str) and val.strip():
                creds[key] = val
    return fields, creds


def load_oauth_channels(config_dir: str | None = None) -> tuple[dict[str, dict], list[str]]:
    base = config_dir or CONFIG_DIR
    data, err = _read_json(os.path.join(base, CHANNELS_FILE))
    out: dict[str, dict] = {}
    errs: list[str] = [err] if err else []
    for provider, raw in (data or {}).items():
        if provider.startswith("_"):
            continue
        if not isinstance(raw, dict):
            errs.append(f"channel:{provider}: 值必须是对象")
            continue
        bad = _valid_provider(provider)
        if bad:
            errs.append(f"channel:{provider}: {bad}")
            continue
        fields, creds = _strip_credentials(raw)
        if creds:
            errs.append(f"channel:{provider}: 配置文件含凭据键 {sorted(creds)}（已剥离，请用管理面/迁移写入表加密列）")
        out[provider] = strip_doc_keys(fields)
    return out, errs


def load_repo_platforms(config_dir: str | None = None) -> tuple[dict[str, dict], list[str]]:
    base = config_dir or CONFIG_DIR
    out: dict[str, dict] = {}
    errs: list[str] = []
    for path in sorted(glob.glob(os.path.join(base, PLATFORMS_DIR, "*.json"))):
        provider = os.path.splitext(os.path.basename(path))[0]
        bad = _valid_provider(provider)
        if bad:
            errs.append(f"platform:{provider}: {bad}")
            continue
        data, err = _read_json(path)
        if err:
            errs.append(f"platform:{provider}: {err}")
            continue
        if data is not None:
            out[provider] = strip_doc_keys(data)
    return out, errs



def _default_links(channels: dict, platforms: dict) -> dict[str, list[dict]]:
    return {}


def load_channel_links(config_dir: str | None = None) -> tuple[dict[str, list[dict]], list[str]]:
    base = config_dir or CONFIG_DIR
    data, err = _read_json(os.path.join(base, LINK_FILE))
    errs: list[str] = [err] if err else []
    out: dict[str, list[dict]] = {}
    rows = (data or {}).get("links")
    if rows is None:
        return out, errs
    if not isinstance(rows, list):
        return out, errs + [f"link: links 必须是数组"]
    seen: set[tuple[str, str]] = set()
    for item in rows:
        if not isinstance(item, dict):
            errs.append("link: 条目必须是对象")
            continue
        oauth = str(item.get("oauth_provider") or "")
        repo = str(item.get("repo_provider") or "")
        if not oauth or not repo:
            errs.append("link: 缺 oauth_provider/repo_provider")
            continue
        if (oauth, repo) in seen:
            errs.append(f"link:{oauth}->{repo}: 重复声明")
            continue
        seen.add((oauth, repo))
        if oauth == repo:
            errs.append(f"link:{oauth}->{repo}: 同域配对无意义（渠道自己就是该平台），已忽略")
            continue
        out.setdefault(oauth, []).append({"repo_provider": repo, "source": "config"})
    return out, errs


def scan_and_apply(
    session: Session,
    *,
    config_dir: str | None = None,
    apply: bool = False,
    bump_epoch_after_commit: bool = True,
) -> ScanReport:
    report = ScanReport(epoch_before=current_epoch())
    channels, e1 = load_oauth_channels(config_dir)
    platforms, e2 = load_repo_platforms(config_dir)
    report.warnings.extend(e1 + e2)

    from src.kernel.persistence.models_platform_object import (
        OAuthChannelModel as _ChM, RepoPlatformModel as _PlM,
    )
    from src.kernel.persistence.repositories_platform_object import _PROTECTED, _column_names

    _platform_cols = _column_names(_PlM)
    _card_only_keys = {
        k for k in _CARD_EXTENSION_FIELDS if k not in _platform_cols
    }

    for fields in channels.values():
        fields.pop("pat_create_url", None)
        fields.pop("existence_url", None)
        fields.pop("org_existence_url", None)

    for fields in platforms.values():
        if "owner_identity_token_fallback" in fields:
            fields["owner_fallback"] = fields.pop("owner_identity_token_fallback")
        for key in _card_only_keys:
            fields.pop(key, None)

    platform_set = set(platforms)

    def _validate(tag: str, model, mapping: dict[str, dict]) -> dict[str, dict]:
        kept: dict[str, dict] = {}
        cols = _column_names(model)
        alias: dict[str, str] = {}
        for provider, fields in mapping.items():
            bad = sorted(
                k for k in fields
                if k not in cols and k not in _PROTECTED and alias.get(k) not in cols
            )
            if bad:
                report.failed.append(f"{tag}:{provider}: 未知配置键 {bad}（整条拒绝）")
                continue
            kept[provider] = fields
        return kept

    channels = _validate("channel", _ChM, channels)
    platforms = _validate("platform", _PlM, platforms)
    platform_set = set(platforms)

    links_by_channel, link_errs = load_channel_links(config_dir)
    report.failed.extend(link_errs)
    _link_path = os.path.join(config_dir or CONFIG_DIR, LINK_FILE)
    if not os.path.exists(_link_path):
        links_by_channel = _default_links(channels, platforms)
        report.warnings.append(
            f"link: 未提供 {LINK_FILE}：同域渠道天然可驱动本平台，跨名授权需显式声明（当前无跨名配对）")

    def _one(tag: str, bucket: list, fn, provider: str, fields: dict) -> None:
        try:
            with session.begin_nested():
                bucket.append(Change(provider, fn(session, provider, fields, canonical_hash(fields))))
        except Exception as e:
            report.failed.append(f"{tag}:{provider}: {type(e).__name__}: {e}")

    if apply:
        for provider, fields in channels.items():
            _one("channel", report.channels, OAuthChannelRepo.upsert_from_config, provider, fields)
        for provider, fields in platforms.items():
            _one("platform", report.platforms, RepoPlatformRepo.upsert_from_config, provider, fields)
        for provider in channels:
            links = []
            for item in links_by_channel.get(provider, []):
                if item["repo_provider"] not in platform_set:
                    report.failed.append(
                        f"link:{provider}->{item['repo_provider']}: 目标仓库平台不在 platforms/ 集合（整渠道拒绝）")
                    links = None
                    break
                links.append(item)
            if links is None:
                continue
            report.links[provider] = ChannelRepoLinkRepo.merge_for_oauth(
                session, provider, links, canonical_hash(links))
        for oauth in links_by_channel:
            if oauth not in channels:
                report.failed.append(f"link:{oauth}: oauth_provider 不在 oauth-providers.json（忽略该渠道的授权行）")

        report.orphaned["channels"] = OAuthChannelRepo.mark_orphaned(session, channels)
        report.orphaned["platforms"] = RepoPlatformRepo.mark_orphaned(session, platforms)
        report.applied = True
    else:
        for provider, fields in channels.items():
            row = OAuthChannelRepo.get(session, provider)
            action = "inserted" if row is None else (
                "manual_kept" if row.source == "manual" else
                "restored" if row.source == "orphaned" else
                "skipped" if (row.config_hash or "") == canonical_hash(fields) else "updated")
            report.channels.append(Change(provider, action))
        for provider, fields in platforms.items():
            row = RepoPlatformRepo.get(session, provider)
            action = "inserted" if row is None else (
                "manual_kept" if row.source == "manual" else
                "restored" if row.source == "orphaned" else
                "skipped" if (row.config_hash or "") == canonical_hash(fields) else "updated")
            report.platforms.append(Change(provider, action))
        for provider in channels:
            for item in links_by_channel.get(provider, []):
                if item["repo_provider"] not in platform_set:
                    report.failed.append(
                        f"link:{provider}->{item['repo_provider']}: 目标仓库平台不在 platforms/ 集合（整渠道拒绝）")
                    break
        report.orphaned["channels"] = [p for p in (r.provider for r in OAuthChannelRepo.list_all(session))
                                       if p not in channels]
        report.orphaned["platforms"] = [p for p in (r.provider for r in RepoPlatformRepo.list_all(session))
                                        if p not in platforms]

    _dirty = bool(report.changed) or any(bool(v) for v in report.orphaned.values())
    report.epoch_after = (bump_epoch() if (apply and _dirty and bump_epoch_after_commit)
                          else report.epoch_before)
    return report


def run_startup_import(session: Session, *, owner: str, config_dir: str | None = None) -> ScanReport:
    got = acquire_import_lock(owner)
    try:
        if not got:
            log.info("platform-object import: 另一实例持有导入锁，跳过（等 epoch 刷新）")
            return ScanReport(epoch_before=current_epoch(), epoch_after=current_epoch())
        report = scan_and_apply(session, config_dir=config_dir, apply=True,
                                bump_epoch_after_commit=False)
        session.commit()
        if report.changed or any(report.orphaned.values()):
            report.epoch_after = bump_epoch()
        mark_migrated()
        log.info("platform-object import: %s", report.summary())
        for w in report.warnings:
            log.warning("platform-object import warning: %s", w)
        for f in report.failed:
            log.error("platform-object import failed: %s", f)
        return report
    finally:
        if got:
            release_import_lock(owner)