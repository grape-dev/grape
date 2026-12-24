from __future__ import annotations

import http.client
import json
from urllib.parse import urlparse

from src.kernel.config import log
from src.domains.mgmt.plugin_market.compat import PluginGenerationError, source_error
from src.domains.mgmt.plugin_market.validator import (
    PinnedHTTPSConnection,
    TargetRejected,
    probe_ssl_context,
    resolve_remote_target,
)

def _redact_url(url: str) -> str:
    import re as _re
    return _re.sub(r'([?&](?:token|key|secret|sign|ticket)=)[^&]*', r'\1***', url)

DEFAULT_TIMEOUT = 10.0
MAX_SOURCE_BYTES = 2 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_USER_AGENT = "grape-plugin-market/1.0"


def _open_connection(target, timeout: float):
    if target.scheme == "https":
        return PinnedHTTPSConnection(
            target.pinned_ip, target.host, port=target.port, timeout=timeout,
            context=probe_ssl_context())
    return http.client.HTTPConnection(target.pinned_ip, port=target.port, timeout=timeout)


def _request(target, method: str, *, headers: dict, body: bytes | None,
             timeout: float, max_bytes: int) -> tuple:
    conn = _open_connection(target, timeout)
    try:
        try:
            conn.request(method, target.request_path, body=body, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            chunks: list = []
            total = 0
            while True:
                chunk = resp.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise PluginGenerationError([source_error(
                        "source.too_large",
                        f"源响应体超过上限 {max_bytes} 字节，已中断读取",
                        "请精简文档（如只保留需要的 paths）或改用可直达的更小文档地址",
                    )])
                chunks.append(chunk)
            return status, b"".join(chunks)
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise PluginGenerationError([source_error(
                "source.unreachable", f"源地址连接失败: {e}",
                "确认 URL 可从服务端出网访问（内网/环回地址一律拒绝）",
            )]) from None
    finally:
        conn.close()


def _check_status(status: int, url: str) -> None:
    if 300 <= status < 400:
        raise PluginGenerationError([source_error(
            "source.redirect",
            f"源地址返回重定向（HTTP {status}），生成器不跟随重定向",
            "请填写重定向后的最终文档地址（不跟随可避免绕过私网复核）",
        )])
    if status >= 400:
        raise PluginGenerationError([source_error(
            "source.http_status",
            f"源地址返回 HTTP {status}: {url}",
            "确认文档地址可直接访问（免登录/免鉴权），或改用可公开访问的地址",
        )])


def _decode_text(payload: bytes) -> str:
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise PluginGenerationError([source_error(
            "source.encoding",
            "源响应体不是 UTF-8 文本（生成器仅解析文本文档）",
            "请提供 JSON/YAML 文本文档（禁止二进制或其它编码）",
        )]) from None


def _target(url: str, allow_private: bool):
    try:
        target = resolve_remote_target(url, allow_private=allow_private)
    except TargetRejected as e:
        raise PluginGenerationError([e.error]) from None
    if target.scheme != "https" and not allow_private:
        raise PluginGenerationError([source_error(
            "source.https_required",
            "源地址必须使用 https",
            "将源地址改为 https；仅本机测试可通过 allow_private 使用 http",
        )])
    return target


def fetch_text(url: str, *, timeout: float = DEFAULT_TIMEOUT,
               max_bytes: int = MAX_SOURCE_BYTES, allow_private: bool = False) -> str:
    target = _target(url, allow_private)
    status, payload = _request(
        target, "GET",
        headers={
            "Host": target.netloc,
            "Connection": "close",
            "User-Agent": _USER_AGENT,
            "Accept": "application/json, application/yaml, text/yaml, text/plain, */*",
        },
        body=None, timeout=timeout, max_bytes=max_bytes,
    )
    log.info("source_fetch GET %s -> status=%s bytes=%s timeout=%ss",
             _redact_url(url), status, len(payload) if payload else 0, timeout)
    _check_status(status, url)
    return _decode_text(payload)


def post_json(url: str, payload: dict, *, timeout: float = DEFAULT_TIMEOUT,
              max_bytes: int = MAX_SOURCE_BYTES, allow_private: bool = False) -> dict:
    target = _target(url, allow_private)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    status, raw = _request(
        target, "POST",
        headers={
            "Host": target.netloc,
            "Connection": "close",
            "User-Agent": _USER_AGENT,
            "Accept": "application/json, text/event-stream, */*",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        },
        body=body, timeout=timeout, max_bytes=max_bytes,
    )
    log.info("source_fetch POST %s -> status=%s bytes=%s timeout=%ss",
             _redact_url(url), status, len(raw) if raw else 0, timeout)
    _check_status(status, url)
    return _parse_json_object(_decode_text(raw), url)


def _parse_json_object(text: str, url: str = "") -> dict:
    try:
        data = json.loads(text)
    except (ValueError, TypeError) as e:
        raise PluginGenerationError([source_error(
            "source.json",
            f"源响应不是合法 JSON: {e}" + (f"（{url}）" if url else ""),
            "确认地址返回 JSON（而非 HTML 登录页/错误页）",
        )]) from None
    if not isinstance(data, dict):
        raise PluginGenerationError([source_error(
            "source.json_object",
            "源响应顶层不是 JSON 对象，无法作为清单/文档解析",
            "确认地址返回 OpenAPI/JSON-RPC 文档对象",
        )])
    return data


def parse_openapi_document(text: str) -> dict:
    raw = (text or "").strip()
    if not raw:
        raise PluginGenerationError([source_error(
            "doc.empty", "文档内容为空", "确认文档地址返回非空内容（非 204/空响应）")])
    document = None
    try:
        document = json.loads(raw)
    except (ValueError, TypeError):
        try:
            import yaml
            document = yaml.safe_load(raw)
        except Exception as e:
            raise PluginGenerationError([source_error(
                "doc.parse",
                f"文档既不是合法 JSON 也不是合法 YAML: {e}",
                "确认文档地址返回 OpenAPI JSON 或 YAML 原文",
            )]) from None
    if not isinstance(document, dict):
        raise PluginGenerationError([source_error(
            "doc.not_object",
            f"文档顶层必须是 OpenAPI 对象，实际为 {type(document).__name__}",
            "确认地址指向 OpenAPI 文档根（而非 paths 片段）",
        )])
    return document
