from __future__ import annotations

import json
import os
import time
import urllib.request

from src.kernel.config import log

_DEFAULT_CARD_TIMEOUT = 10.0
_TIMEOUT_ENV = "GRAPE_PLATFORM_CARD_TIMEOUT"
_TIMEOUT_MAX = 30.0


def resolve_card_timeout(explicit: float | None = None) -> float:
    if explicit is not None:
        return float(explicit)
    raw = (os.environ.get(_TIMEOUT_ENV) or "").strip()
    if not raw:
        return _DEFAULT_CARD_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        log.warning(f"platform_card: {_TIMEOUT_ENV}={raw!r} 非数字，回落默认 "
                    f"{_DEFAULT_CARD_TIMEOUT}s")
        return _DEFAULT_CARD_TIMEOUT
    if not (0 < value <= _TIMEOUT_MAX):
        log.warning(f"platform_card: {_TIMEOUT_ENV}={raw!r} 超出 (0, {_TIMEOUT_MAX}] 秒，"
                    f"回落默认 {_DEFAULT_CARD_TIMEOUT}s")
        return _DEFAULT_CARD_TIMEOUT
    return value


class PlatformCardContractError(RuntimeError):
    pass


class PlatformCardUnavailableError(PlatformCardContractError):
    pass


_RETRY_ATTEMPTS = 2
_RETRY_DELAY = 0.5


class PlatformCardContractClient:

    PATH = "/api/runtime/platform-cards"

    def __init__(self, base_url: str | None = None, token: str | None = None,
                 timeout: float | None = None, opener=None):
        self._base_url = base_url
        self._token = token
        self._timeout = timeout
        self._opener = opener

    @property
    def timeout(self) -> float:
        return resolve_card_timeout(self._timeout)

    @property
    def opener(self):
        return self._opener or urllib.request.urlopen


    @property
    def base_url(self) -> str:
        if self._base_url is not None:
            return self._base_url.strip().rstrip("/")
        return (os.environ.get("RUNTIME_SERVER_URL") or "").strip().rstrip("/")

    @property
    def token(self) -> str:
        if self._token is not None:
            return self._token.strip()
        return (os.environ.get("RUNTIME_TOKEN") or "").strip()

    def configured(self) -> bool:
        return bool(self.base_url and self.token)


    def fetch_cards(self) -> dict[str, dict]:
        if not self.configured():
            raise PlatformCardContractError("未配置 RUNTIME_SERVER_URL / RUNTIME_TOKEN")
        last: PlatformCardUnavailableError | None = None
        for attempt in range(1, _RETRY_ATTEMPTS + 1):
            try:
                return self._fetch_once()
            except PlatformCardUnavailableError as e:
                last = e
                if attempt >= _RETRY_ATTEMPTS:
                    break
                log.warning(f"platform-cards contract: 第 {attempt} 次取卡失败（{e}），"
                            f"{_RETRY_DELAY}s 后重试")
                time.sleep(_RETRY_DELAY)
        assert last is not None
        raise last

    def _fetch_once(self) -> dict[str, dict]:
        url = f"{self.base_url}{self.PATH}"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {self.token}",
                     "Accept": "application/json"},
        )
        try:
            with self.opener(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", None) or 200
                body = resp.read().decode("utf-8", "replace") or "{}"
        except urllib.error.HTTPError as e:
            code = int(getattr(e, "code", 0) or 0)
            if code >= 500:
                raise PlatformCardUnavailableError(f"{url}: HTTP {code}") from e
            raise PlatformCardContractError(f"{url}: HTTP {code}") from e
        except Exception as e:  # noqa: BLE001 - 网络/超时统一归类为"通道不可用"
            raise PlatformCardUnavailableError(f"{url}: {e}") from e
        if not (200 <= int(status) < 300):
            if int(status) >= 500:
                raise PlatformCardUnavailableError(f"{url}: HTTP {status}")
            raise PlatformCardContractError(f"{url}: HTTP {status}")
        try:
            payload = json.loads(body)
        except Exception as e:  # noqa: BLE001
            raise PlatformCardContractError(f"{url}: 响应不是合法 JSON: {e}") from e
        cards = payload.get("cards") if isinstance(payload, dict) else None
        if not isinstance(cards, dict):
            raise PlatformCardContractError(f"{url}: 响应缺 cards 字典")
        if isinstance(payload, dict) and str(payload.get("error") or "").strip():
            raise PlatformCardUnavailableError(
                f"{url}: {str(payload.get('error')).strip()}")
        from src.domains.runtime.vcs.card_projection import SEMANTIC_EMPTY_KEYS
        out: dict[str, dict] = {}
        for prov, raw in cards.items():
            if not isinstance(raw, dict):
                continue
            out[str(prov)] = {
                str(k): v for k, v in raw.items()
                if str(k) in SEMANTIC_EMPTY_KEYS
                or not (isinstance(v, str) and v.strip() == "")
            }
        return out


class PlatformCardContractServer:

    def __init__(self, mgmt_service=None):
        self._mgmt = mgmt_service

    def _service(self):
        if self._mgmt is not None:
            return self._mgmt
        from src.kernel.gsb.provider import get_service  # noqa: PLC0415

        return get_service("mgmt")

    def snapshot(self, enabled_only: bool = True) -> dict:
        from src.kernel.config import log  # noqa: PLC0415

        try:
            rows = self._service().get_repo_platform_cards(enabled_only=bool(enabled_only)) or []
        except Exception as e:  # noqa: BLE001
            log.warning(f"platform-cards contract: 读 mgmt 平台卡失败（返回空卡）: {e}")
            return {"cards": {}, "error": "platform_cards_unavailable"}
        cards: dict[str, dict] = {}
        for row in rows:
            provider = str((row or {}).get("provider") or "")
            if provider:
                cards[provider] = dict(row)
        log.info(f"platform-cards contract: served {sorted(cards)}")
        return {"cards": cards}
