from __future__ import annotations

import ipaddress
import socket
import ssl
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from src.domains.grape_context.core.sanitize import sanitize_error
from src.kernel.config import log
from src.kernel.otel import external_call_span
from src.domains.grape_context.domain.errors import (
    AssetFetchError,
    NotFoundError,
    TransientError,
    ValidationError,
)
from src.domains.grape_context.domain.models import Asset, AssetRef, Snapshot, SourceRef, UnitTrigger
from src.domains.grape_context.kinds.registry import KindRegistry


_DEFAULT_ASSET_MAX_BYTES = 10 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise AssetFetchError(req.full_url, f"redirect {code} not allowed", retryable=False)


class IssueSourceAdapter:
    def __init__(self, kinds: KindRegistry, config):
        self.kinds = kinds
        self.config = config

    def _client(self, ref: SourceRef):
        from src.domains.runtime.vcs.api_client import VcsApiClient
        from src.domains.mgmt.public import repo_token_with_refresh

        repo_key = f"{ref.provider}:{ref.owner}/{ref.repo}"
        try:
            token = repo_token_with_refresh(repo_key) or ""
        except Exception:
            token = ""
        return VcsApiClient(provider=ref.provider, token=token,
                            owner=ref.owner, repo=ref.repo)

    @staticmethod
    def _raise_for_error(response: Any, what: str) -> None:
        if not isinstance(response, dict) or "error" not in response:
            return
        status = response.get("status_code")
        try:
            code = int(status)
        except (TypeError, ValueError):
            code = 0
        if code in (404, 410):
            raise NotFoundError(f"{what}: {response.get('error')}")
        raise TransientError(f"{what}: {response.get('error')}")

    def fetch_snapshot(self, ref: SourceRef) -> Snapshot:
        kind = self.kinds.resolve(ref.kind)
        try:
            number = int(str(ref.object_id))
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"invalid issue number: {ref.object_id!r}") from exc
        client = self._client(ref)
        issue = client.get_issue(number)
        self._raise_for_error(issue, "get_issue")
        if not isinstance(issue, dict):
            raise TransientError("issue payload is invalid")
        raw_comments = client.list_issue_comments(number)
        comments: list[dict[str, Any]] = []
        if isinstance(raw_comments, list):
            for c in raw_comments:
                if not isinstance(c, dict):
                    continue
                user = c.get("user") or c.get("author") or {}
                author = user.get("login") or user.get("username") or user.get("name") if isinstance(user, dict) else user
                comments.append({
                    "id": c.get("id") or c.get("note_id") or c.get("comment_id"),
                    "author": author or "",
                    "created_at": c.get("created_at") or c.get("created") or c.get("updated_at"),
                    "body": c.get("body") or c.get("text") or c.get("note") or "",
                    "reply_to": c.get("reply_to") or c.get("in_reply_to_id") or "",
                    "url": c.get("html_url") or c.get("web_url") or c.get("url") or "",
                })
        linked_prs: list[dict[str, Any]] = []
        try:
            # <undecided: linked PR page distribution; bound avoids unbounded upstream reads>
            prs = client.list_prs_for_issue(number, max_pages=2)
            if isinstance(prs, list):
                for pr in prs:
                    if not isinstance(pr, dict):
                        continue
                    num = pr.get("number") if pr.get("number") is not None else pr.get("iid")
                    if num is None:
                        continue
                    linked_prs.append({
                        "number": num,
                        "url": pr.get("html_url") or pr.get("web_url") or pr.get("url") or "",
                    })
        except Exception as exc:
            log.warning(
                f"grape-context linked PR lookup failed for issue {number}: "
                f"{sanitize_error(exc)}")
            linked_prs = []
        closed_by = issue.get("closed_by")
        linked_commits = issue.get("linked_commits") or []
        raw = {
            "issue": issue,
            "comments": comments,
            "linked_prs": linked_prs,
            "linked_commits": linked_commits,
            "closed_by": closed_by,
        }
        return kind.decode_snapshot(ref, raw)

    def fetch_asset(self, ref: AssetRef) -> Asset:
        settings = self.config.settings() or {}
        timeout = float(settings.get("asset_timeout_seconds", 20) or 20)
        url = str(ref.url or "").strip()
        parts = urlsplit(url)
        if parts.scheme.lower() != "https" or not parts.hostname:
            raise AssetFetchError(url, "only https URLs are allowed", retryable=False)
        if parts.username or parts.password:
            raise AssetFetchError(url, "credentials in URL are not allowed", retryable=False)
        if parts.port not in (None, 443):
            raise AssetFetchError(url, "non-default port is not allowed", retryable=False)
        host = parts.hostname.lower()
        source_ref = ref.source_ref
        if source_ref is None:
            raise AssetFetchError(url, "asset source context is missing", retryable=False)
        try:
            from src.domains.runtime.vcs.platform_card import get_platform_card

            card = get_platform_card(source_ref.provider)
        except Exception:
            card = None
        if card is None:
            raise AssetFetchError(url, "platform card is not available", retryable=False)
        def _host_of(value: str) -> str:
            raw = str(value or "").strip()
            if not raw:
                return ""
            parsed = urlsplit(raw if "://" in raw else f"//{raw}")
            return (parsed.hostname or "").lower()

        allowed: set[str] = set()
        for value in (getattr(card, "host", ""), getattr(card, "user_images_base", ""),
                      getattr(card, "download_base", ""), getattr(card, "api_base", "")):
            host_value = _host_of(value)
            if host_value:
                allowed.add(host_value)
        if host not in allowed:
            raise AssetFetchError(url, "host is not allowed", retryable=False)
        try:
            infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except Exception as exc:
            raise AssetFetchError(url, sanitize_error(f"dns lookup failed: {exc}", 200),
                                  retryable=True) from exc
        for info in infos:
            address = info[4][0]
            try:
                ip = ipaddress.ip_address(address)
            except ValueError:
                continue
            mapped = getattr(ip, "ipv4_mapped", None)
            if mapped is not None:
                ip = mapped
            if (not ip.is_global or ip.is_private or ip.is_loopback
                    or ip.is_link_local or ip.is_reserved or ip.is_multicast
                    or ip.is_unspecified):
                raise AssetFetchError(url, "resolved address is not allowed", retryable=False)
        headers = {"User-Agent": "grape-context/1.0"}
        try:
            from src.domains.mgmt.public import repo_token_with_refresh

            token = repo_token_with_refresh(f"{source_ref.provider}:{source_ref.owner}/{source_ref.repo}") or ""
        except Exception:
            token = ""
        if token and host == _host_of(getattr(card, "host", "")):
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, headers=headers, method="GET")
        context = ssl.create_default_context()
        ca_bundle = str(getattr(card, "ca_bundle", "") or "")
        if ca_bundle:
            try:
                context = ssl.create_default_context(cafile=ca_bundle)
            except Exception as exc:
                log.warning(f"grape-context asset fetch CA bundle ignored host={host}: "
                            f"{sanitize_error(exc, 120)}")
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=context), _NoRedirect)
        max_size = int(settings.get("asset_max_bytes", _DEFAULT_ASSET_MAX_BYTES) or 0)
        if max_size <= 0:
            max_size = _DEFAULT_ASSET_MAX_BYTES
        safe_path = sanitize_error(parts.path or "/")
        started = time.monotonic()
        status = 0
        with external_call_span("http", f"{host}{safe_path}",
                                {"asset.host": host, "http.method": "GET"}) as span:
            try:
                with opener.open(request, timeout=timeout) as response:
                    status = int(getattr(response, "status", None) or 200)
                    ctype = str(response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if not ctype.startswith("image/"):
                        raise AssetFetchError(url, f"unexpected content type: {ctype}",
                                              retryable=False)
                    data = response.read(max_size + 1)
            except AssetFetchError as exc:
                duration_ms = (time.monotonic() - started) * 1000
                log.warning(
                    f"grape-context asset fetch failed host={host} path={safe_path} "
                    f"status={status} duration_ms={duration_ms:.0f} "
                    f"error={sanitize_error(exc.reason)}")
                if span is not None:
                    try:
                        span.set_attribute("http.status_code", status)
                    except Exception:
                        pass
                raise
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                duration_ms = (time.monotonic() - started) * 1000
                log.warning(
                    f"grape-context asset fetch failed host={host} path={safe_path} "
                    f"status={status} duration_ms={duration_ms:.0f} error=HTTP {status}")
                if span is not None:
                    try:
                        span.set_attribute("http.status_code", status)
                    except Exception:
                        pass
                if exc.code in (404, 410):
                    raise AssetFetchError(url, f"HTTP {exc.code}", retryable=False) from exc
                retryable = exc.code == 429 or exc.code >= 500
                raise AssetFetchError(url, f"HTTP {exc.code}", retryable=retryable) from exc
            except Exception as exc:
                duration_ms = (time.monotonic() - started) * 1000
                reason = sanitize_error(exc, 200)
                log.warning(
                    f"grape-context asset fetch failed host={host} path={safe_path} "
                    f"status=0 duration_ms={duration_ms:.0f} error={reason}")
                raise AssetFetchError(url, reason, retryable=True) from exc
            duration_ms = (time.monotonic() - started) * 1000
            if span is not None:
                try:
                    span.set_attribute("http.status_code", status)
                except Exception:
                    pass
            if len(data) > max_size:
                log.warning(
                    f"grape-context asset fetch failed host={host} path={safe_path} "
                    f"status={status} duration_ms={duration_ms:.0f} error=image is too large")
                raise AssetFetchError(url, "image is too large", retryable=False)
            log.info(
                f"grape-context asset fetch host={host} path={safe_path} status={status} "
                f"bytes={len(data)} mime={ctype} duration_ms={duration_ms:.0f}")
            return Asset(data=data, mime=ctype, url=url)

    def handle_webhook(self, payload: dict[str, Any], provider: str,
                       target_key: str | None = None) -> list[UnitTrigger]:
        targets = [self.config.load(target_key)] if target_key else self.config.list_targets()
        repo_full = ""
        repo_obj = payload.get("repository") if isinstance(payload.get("repository"), dict) else None
        project = payload.get("project") if isinstance(payload.get("project"), dict) else None
        if repo_obj:
            repo_full = str(repo_obj.get("full_name") or repo_obj.get("path_with_namespace") or "")
        if not repo_full and project:
            repo_full = str(project.get("path_with_namespace") or project.get("full_name") or "")
        if not repo_full:
            repo_full = str(payload.get("full_name") or "")
        if not repo_full:
            return []
        triggers: list[UnitTrigger] = []
        for target in targets:
            if target is None:
                continue
            for binding in target.sources:
                if (binding.provider or "").lower() != (provider or "").lower():
                    continue
                if repo_full.lower() != f"{binding.owner}/{binding.repo}".lower():
                    continue
                try:
                    kind = self.kinds.resolve(binding.kind)
                    kind.validate_binding(binding)
                    triggers.extend(kind.normalize_event(payload, target.target_key, binding))
                except Exception as exc:
                    log.debug(
                        f"grape-context webhook normalization skipped: "
                        f"{sanitize_error(exc)}")
                    continue
        return triggers
