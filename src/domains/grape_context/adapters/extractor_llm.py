from __future__ import annotations

import base64
import json
import os
import ssl
import time
import urllib.error
import urllib.request

from src.domains.grape_context.core.sanitize import sanitize_error, sanitize_url
from src.domains.grape_context.domain.errors import TransientError, ValidationError
from src.domains.grape_context.domain.models import (
    AggregateRequest,
    AggregateResult,
    ExtractRequest,
    Generated,
)
from src.kernel.config import log
from src.kernel.otel import external_call_span

# Use an explicit verifying opener: the process-wide urllib opener disables TLS
# certificate verification for legacy GitCode compatibility, which is not acceptable
# for the independent LLM endpoint configured here.
_LLM_OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def _strip_json(text: str) -> str:
    content = str(text or "").strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        content = "\n".join(lines).strip()
    return content


class LLMExtractorBackend:
    def __init__(self, config):
        self.config = config

    def _settings(self) -> dict:
        settings = self.config.settings() or {}
        llm = dict(settings.get("llm") or {})
        base_url = str(llm.get("base_url") or "").strip()
        model = str(llm.get("model") or "").strip()
        if not base_url or not model:
            raise ValidationError("grape-context LLM backend is not configured")
        return {
            "base_url": base_url,
            "model": model,
            "api_key_env": str(llm.get("api_key_env") or "GRAPE_CONTEXT_LLM_API_KEY"),
            "timeout": float(llm.get("timeout", 120) or 120),
            "max_images": int(llm.get("max_images", 8) or 8),
        }

    def _call(self, prompt: str, assets: list) -> dict:
        cfg = self._settings()
        messages = [{
            "role": "system",
            "content": "Return one JSON object matching the requested schema. No prose outside JSON.",
        }]
        if assets:
            parts: list[dict] = [{"type": "text", "text": prompt}]
            for asset in assets[:cfg["max_images"]]:
                mime = asset.mime or "image/png"
                data = base64.b64encode(asset.data).decode("ascii")
                parts.append({"type": "image_url",
                              "image_url": {"url": f"data:{mime};base64,{data}"}})
            messages.append({"role": "user", "content": parts})
        else:
            messages.append({"role": "user", "content": prompt})
        url = cfg["base_url"].rstrip("/")
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"
        body = {
            "model": cfg["model"],
            "messages": messages,
            "temperature": 0,
        }
        headers = {"Content-Type": "application/json"}
        api_key = os.environ.get(cfg["api_key_env"], "")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        request = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        safe_url = sanitize_url(url)
        started = time.monotonic()
        status = 0
        with external_call_span("llm", safe_url, {"llm.model": cfg["model"]}) as span:
            try:
                with _LLM_OPENER.open(request, timeout=cfg["timeout"]) as response:
                    status = int(getattr(response, "status", None) or 200)
                    raw = response.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                duration_ms = (time.monotonic() - started) * 1000
                log.warning(
                    f"grape-context llm request failed url={safe_url} model={cfg['model']} "
                    f"status={status} duration_ms={duration_ms:.0f} error=HTTP {status}")
                if span is not None:
                    try:
                        span.set_attribute("http.status_code", status)
                    except Exception:
                        pass
                retryable = exc.code == 429 or exc.code >= 500
                msg = f"LLM HTTP {exc.code}"
                if retryable:
                    raise TransientError(msg) from exc
                raise ValidationError(msg) from exc
            except Exception as exc:
                duration_ms = (time.monotonic() - started) * 1000
                reason = sanitize_error(exc)
                log.warning(
                    f"grape-context llm request failed url={safe_url} model={cfg['model']} "
                    f"status=0 duration_ms={duration_ms:.0f} error={reason}")
                raise TransientError(f"LLM request failed: {reason}") from exc
            duration_ms = (time.monotonic() - started) * 1000
            if span is not None:
                try:
                    span.set_attribute("http.status_code", status)
                except Exception:
                    pass
            log.info(
                f"grape-context llm request url={safe_url} model={cfg['model']} "
                f"status={status} duration_ms={duration_ms:.0f}")
            try:
                payload = json.loads(raw)
            except Exception as exc:
                raise ValidationError(
                    f"LLM response is not valid JSON: {sanitize_error(exc, 200)}") from exc
        try:
            content = payload["choices"][0]["message"]["content"]
            return json.loads(_strip_json(content))
        except Exception as exc:
            raise ValidationError(
                f"LLM response is not valid JSON: {sanitize_error(exc, 200)}") from exc

    def extract(self, request: ExtractRequest) -> Generated:
        payload = self._call(request.prompt, list(request.assets or []))
        return Generated(kind=request.kind, payload=payload if isinstance(payload, dict) else {})

    def aggregate(self, request: AggregateRequest) -> AggregateResult:
        payload = self._call(request.prompt, [])
        return AggregateResult(kind=request.kind,
                               payload=payload if isinstance(payload, dict) else {})
