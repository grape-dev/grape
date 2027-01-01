import json
import os
import re
import threading
import time
import urllib.request
import urllib.error
from collections import OrderedDict
from src.kernel.config import log
from src.kernel.url_boundary import separate_bare_url_description
from src.domains.runtime.vcs.redact import redact_text, redact_url

_LOG_BODY_MAX = 500

_ERROR_LOG_DEDUPER = None
_ERROR_LOG_LOCK = threading.Lock()


def _error_log_key(url: str, status_code) -> str:
    path = str(url or "").split("?", 1)[0]
    norm = re.sub(r"/\d+(?=/|$)", "/{n}", path)
    m = re.search(r"/(?:repos|projects)/([^/]+)(?:/([^/]+))?", norm)
    scope = "/".join(g for g in (m.group(1), m.group(2)) if g) if m else norm
    return f"{scope}:{status_code}"


def _error_log_deduper():
    global _ERROR_LOG_DEDUPER
    if _ERROR_LOG_DEDUPER is None:
        with _ERROR_LOG_LOCK:
            if _ERROR_LOG_DEDUPER is None:
                from src.kernel.log_dedupe import WindowDeduper
                try:
                    _win = max(1.0, float(os.environ.get(
                        "GRAPE_UPSTREAM_LOG_WINDOW_SECONDS", "") or 60.0))
                except (TypeError, ValueError):
                    _win = 60.0
                _ERROR_LOG_DEDUPER = WindowDeduper(_win)
    return _ERROR_LOG_DEDUPER


_HTTP_NOT_FOUND = 404
_HTTP_METHOD_NOT_ALLOWED = 405
_GITLAB_USERS_ENDPOINT = "/users?username={name}"

_PR_LINKED_ISSUES_UNSUPPORTED: dict[str, bool] = {}


_OPEN_TITLE_TTL_SECONDS = float(os.environ.get("ISSUE_DEDUP_TITLE_CACHE_TTL", "60"))
_OPEN_TITLE_MAX_REPOS = int(os.environ.get("ISSUE_DEDUP_TITLE_CACHE_REPOS_MAX", "200"))
_open_title_cache: dict[tuple, dict] = {}
_open_title_lock = threading.Lock()


_REF_404_TTL_ENV = "GRAPE_VCS_REF_404_TTL_SECONDS"
_REF_404_TTL_DEFAULT = 60
_REF_404_TTL_MIN = 60
_REF_404_TTL_MAX = 300
_REF_404_MAX_ENTRIES_ENV = "GRAPE_VCS_REF_404_MAX_ENTRIES"
_REF_404_MAX_ENTRIES_DEFAULT = 10000
REF_404_PERMANENT_TTL = 24 * 60 * 60


def _ref_404_max_entries() -> int:
    try:
        raw = int(os.environ.get(_REF_404_MAX_ENTRIES_ENV,
                                 str(_REF_404_MAX_ENTRIES_DEFAULT)))
    except (TypeError, ValueError):
        raw = _REF_404_MAX_ENTRIES_DEFAULT
    return max(100, raw)
class _BoundedTTLCache:
    def __init__(self, max_entries):
        self._entries: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
        self._lock = threading.Lock()
        self._max_entries = max_entries

    def get(self, key: str, *, copy_fn=None):
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry[0] <= now:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            value = entry[1]
        return copy_fn(value) if copy_fn else value

    def put(self, key: str, payload: dict, expires_at: float) -> None:
        now = time.monotonic()
        with self._lock:
            self._entries.pop(key, None)
            if len(self._entries) >= self._max_entries():
                for k in [k for k, v in self._entries.items() if v[0] <= now]:
                    self._entries.pop(k, None)
                while len(self._entries) >= self._max_entries():
                    self._entries.popitem(last=False)
            self._entries[key] = (expires_at, payload)
            self._entries.move_to_end(key)

    def pop(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def delete_matching(self, predicate) -> None:
        with self._lock:
            for k in [k for k in list(self._entries) if predicate(k)]:
                self._entries.pop(k, None)


_ref_404_cache = _BoundedTTLCache(_ref_404_max_entries)


def ref_404_neg_cache_ttl() -> int:
    try:
        raw = int(os.environ.get(_REF_404_TTL_ENV, str(_REF_404_TTL_DEFAULT)))
    except (TypeError, ValueError):
        raw = _REF_404_TTL_DEFAULT
    return max(_REF_404_TTL_MIN, min(_REF_404_TTL_MAX, raw))



def _ref_404_log_quiet(url: str) -> bool:
    u = str(url or "")
    return "/issues/" in u or "/issues?" in u

def _ref_404_key(repo_key: str, ident) -> str:
    return f"{str(repo_key or '').lower()}#{str(ident or '')}"


def get_cached_ref_404(repo_key: str, ident) -> "dict | None":
    result = _ref_404_cache.get(_ref_404_key(repo_key, ident), copy_fn=dict)
    if result is not None:
        try:
            from src.kernel.runtime_obs_metrics import record_vcs_cache
            record_vcs_cache("ref_404", "negative")
        except (ImportError, AttributeError, TypeError, ValueError) as _oe:
            log.debug(f"vcs cache observability skipped: {_oe}")
    return result


def remember_ref_404(repo_key: str, ident, detail: str = "", *, warn: bool = True,
                     ttl: "int | None" = None) -> dict:
    ttl = ref_404_neg_cache_ttl() if ttl is None else max(_REF_404_TTL_MIN, int(ttl))
    payload = {"error": "HTTP 404", "status_code": 404, "error_code": "ref_not_found",
               "detail": str(detail or "")[:_LOG_BODY_MAX], "neg_cached": True}
    _ref_404_cache.put(_ref_404_key(repo_key, ident), payload, time.monotonic() + ttl)
    try:
        from src.kernel.runtime_obs_metrics import record_vcs_cache
        record_vcs_cache("ref_404", "negative")
    except (ImportError, AttributeError, TypeError, ValueError) as _oe:
        log.debug(f"vcs cache observability skipped: {_oe}")
    if warn:
        log.warning(f"VcsApiClient: issue ref negative-cached repo_key={repo_key} "
                    f"ident={ident} ttl={ttl}s (upstream 404, retry suppressed until TTL)")
    return dict(payload)


def clear_ref_404_neg_cache() -> None:
    _ref_404_cache.clear()


_ISSUE_READBACK_TTL_ENV = "GRAPE_VCS_ISSUE_READBACK_TTL_SECONDS"
_ISSUE_READBACK_TTL_DEFAULT = 60.0
_ISSUE_READBACK_MAX_ENTRIES_ENV = "GRAPE_VCS_ISSUE_READBACK_MAX_ENTRIES"
_ISSUE_READBACK_MAX_ENTRIES_DEFAULT = 128
def issue_readback_cache_ttl() -> float:
    import math
    raw = os.environ.get(_ISSUE_READBACK_TTL_ENV, "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _ISSUE_READBACK_TTL_DEFAULT
    if not math.isfinite(value) or value <= 0:
        return _ISSUE_READBACK_TTL_DEFAULT
    return value


def _issue_readback_max_entries() -> int:
    try:
        raw = int(os.environ.get(_ISSUE_READBACK_MAX_ENTRIES_ENV,
                                 str(_ISSUE_READBACK_MAX_ENTRIES_DEFAULT)))
    except (TypeError, ValueError):
        raw = _ISSUE_READBACK_MAX_ENTRIES_DEFAULT
    return max(1, raw)


_issue_readback_cache = _BoundedTTLCache(_issue_readback_max_entries)


def _issue_readback_key(repo_key: str, ident) -> str:
    return _ref_404_key(repo_key, ident)


def _copy_issue_readback(value: dict) -> dict:
    out = dict(value or {})
    issue = out.get("issue")
    if isinstance(issue, dict):
        issue_copy = dict(issue)
        labels = issue_copy.get("labels")
        if isinstance(labels, list):
            issue_copy["labels"] = [dict(l) if isinstance(l, dict) else l for l in labels]
        out["issue"] = issue_copy
    return out


def get_cached_issue_readback(repo_key: str, ident) -> "dict | None":
    result = _issue_readback_cache.get(_issue_readback_key(repo_key, ident),
                                        copy_fn=_copy_issue_readback)
    if result is not None:
        try:
            from src.kernel.runtime_obs_metrics import record_vcs_cache
            record_vcs_cache("issue_readback", "hit")
        except (ImportError, AttributeError, TypeError, ValueError) as _oe:
            log.debug(f"vcs cache observability skipped: {_oe}")
    else:
        try:
            from src.kernel.runtime_obs_metrics import record_vcs_cache
            record_vcs_cache("issue_readback", "miss")
        except (ImportError, AttributeError, TypeError, ValueError) as _oe:
            log.debug(f"vcs cache observability skipped: {_oe}")
    return result


def remember_issue_readback(repo_key: str, ident, value: dict, *,
                            ttl: "float | None" = None) -> dict:
    ttl = issue_readback_cache_ttl() if ttl is None else float(ttl)
    payload = _copy_issue_readback(value)
    _issue_readback_cache.put(_issue_readback_key(repo_key, ident), payload,
                              time.monotonic() + ttl)
    try:
        from src.kernel.runtime_obs_metrics import record_vcs_cache
        record_vcs_cache("issue_readback", "store")
    except (ImportError, AttributeError, TypeError, ValueError) as _oe:
        log.debug(f"vcs cache observability skipped: {_oe}")
    return _copy_issue_readback(payload)


def invalidate_issue_readback(repo_key: str, ident=None) -> None:
    try:
        from src.kernel.runtime_obs_metrics import record_vcs_cache
        record_vcs_cache("issue_readback", "invalidated")
    except (ImportError, AttributeError, TypeError, ValueError) as _oe:
        log.debug(f"vcs cache observability skipped: {_oe}")
    if not repo_key:
        if ident is None:
            _issue_readback_cache.clear()
            return
        _issue_readback_cache.delete_matching(lambda k: k.endswith(f"#{ident}"))
        return
    if ident is None:
        prefix = _ref_404_key(repo_key, "")
        _issue_readback_cache.delete_matching(lambda k: k.startswith(prefix))
        return
    _issue_readback_cache.pop(_issue_readback_key(repo_key, ident))


def clear_issue_readback_cache() -> None:
    _issue_readback_cache.clear()


def _status_to_error_code(code) -> str:
    try:
        code = int(code)
    except (TypeError, ValueError):
        return "http_error"
    if code == 404:
        return "not_found"
    if code in (401, 403):
        return "auth_failed"
    if code >= 500:
        return "upstream_error"
    return "http_error"


def _open_title_key(provider: str, owner: str, repo: str) -> tuple:
    return ((provider or "").lower(), (owner or "").lower(), (repo or "").lower())


def _open_title_get(provider: str, owner: str, repo: str) -> dict | None:
    key = _open_title_key(provider, owner, repo)
    with _open_title_lock:
        ent = _open_title_cache.get(key)
        if not ent:
            return None
        if time.time() - ent.get("ts", 0) > _OPEN_TITLE_TTL_SECONDS:
            _open_title_cache.pop(key, None)
            return None
        return ent


def _open_title_put(provider: str, owner: str, repo: str,
                    titles: dict, complete: bool) -> None:
    key = _open_title_key(provider, owner, repo)
    with _open_title_lock:
        if key not in _open_title_cache and len(_open_title_cache) >= _OPEN_TITLE_MAX_REPOS:
            _oldest = min(_open_title_cache, key=lambda k: _open_title_cache[k].get("ts", 0))
            _open_title_cache.pop(_oldest, None)
        _open_title_cache[key] = {"titles": dict(titles), "complete": bool(complete),
                                  "ts": time.time()}


def remember_open_issue_title(provider: str, owner: str, repo: str, title: str,
                              number) -> None:
    if not title or number is None:
        return
    key = _open_title_key(provider, owner, repo)
    with _open_title_lock:
        ent = _open_title_cache.get(key)
        if ent is not None:
            ent["titles"][str(title).strip()] = number


def invalidate_open_issue_title_cache(provider: str, owner: str, repo: str) -> None:
    with _open_title_lock:
        _open_title_cache.pop(_open_title_key(provider, owner, repo), None)


_USER_IMAGE_URL_PREFIX = "https://raw.gitcode.com/user-images/"


USER_IMAGE_MAX_SIZE = 20 * 1024 * 1024
USER_IMAGE_TIMEOUT = 15
USER_IMAGE_MAX_COUNT = 8

_USER_ATTACHMENT_URL_RE = re.compile(r"https://gitcode\.com/user-attachments/[^\s\)\"'<>]+")
_USER_ATTACHMENT_URL_PREFIX = "https://gitcode.com/user-attachments/"
USER_ATTACHMENT_MAX_SIZE = 50 * 1024 * 1024
USER_ATTACHMENT_TIMEOUT = 60
CREATE_ISSUE_HTTP_TIMEOUT = 30
USER_ATTACHMENT_MAX_COUNT = USER_IMAGE_MAX_COUNT
_USER_ATTACHMENT_ALLOWED_CTYPES = ("image/", "video/", "application/octet-stream")
USER_ATTACHMENT_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"}
USER_ATTACHMENT_VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v", ".avi", ".mkv", ".flv"}
USER_ATTACHMENT_ALLOWED_EXTS = USER_ATTACHMENT_IMAGE_EXTS | USER_ATTACHMENT_VIDEO_EXTS
_CONTENT_TYPE_EXT_MAP = {
    "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp",
    "image/svg+xml": ".svg", "image/png": ".png", "image/bmp": ".bmp",
    "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov",
    "video/x-msvideo": ".avi", "video/x-matroska": ".mkv",
    "text/markdown": ".md", "text/plain": ".txt", "text/csv": ".csv",
    "application/pdf": ".pdf", "application/zip": ".zip",
    "application/json": ".json", "application/xml": ".xml",
    "application/x-yaml": ".yaml", "text/yaml": ".yaml",
}


def _user_images_base_for(provider: str) -> str:
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(provider)
        if card is not None:
            return (card.user_images_base or "").rstrip("/") + "/"
    except (ImportError, AttributeError, TypeError, ValueError) as _oe:
        log.debug(f"platform card user_images_base skipped: {_oe}")
    return _USER_IMAGE_URL_PREFIX


def paginate_pages(fetch_page, page_size: int = 100, max_pages: int = 20) -> list | dict:
    items: list = []
    for page in range(1, max_pages + 1):
        part = fetch_page(page)
        if isinstance(part, dict) and part.get("error"):
            return part
        if not isinstance(part, list) or not part:
            break
        items.extend(part)
        if len(part) < page_size:
            break
    return items


def extract_user_image_urls(text: "str | None", provider: str = "gitcode") -> list[str]:
    if not text:
        return []
    _base = _user_images_base_for(provider)
    base = _base.rstrip("/")
    if not base:
        return []
    base = base + "/"
    _re = re.compile(re.escape(base) + r'[^\s\)"\'<>]+')
    return list(dict.fromkeys(_re.findall(text)))


def extract_gitcode_user_image_urls(text: "str | None") -> list[str]:
    return extract_user_image_urls(text, "gitcode")


def _download_authed(url: str, token: str, *, allowed_prefix: str, ctype_prefixes: tuple,
                     max_size: int, timeout: int, accept: str = "", label: str = "asset",
                     ctype_error: str = "unsupported content-type") -> dict:
    if not url.startswith(allowed_prefix):
        return {"error": f"url not allowed (only {allowed_prefix})"}
    headers = {"Authorization": f"Bearer {token}"}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype_prefixes and not any(ctype.startswith(p) for p in ctype_prefixes):
                return {"error": f"{ctype_error}: {ctype or 'unknown'}"}
            chunks = []
            total = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_size:
                    return {"error": f"{label} exceeds size limit ({max_size} bytes)"}
                chunks.append(chunk)
            if total == 0:
                return {"error": f"empty {label} content"}
            content = b"".join(chunks)
            return {"content": content, "content_type": ctype, "size": total}
    except urllib.error.HTTPError as e:
        log.warning(f"{label} download failed: {redact_url(url)} -> HTTP {e.code}")
        return {"error": f"HTTP {e.code}"}
    except urllib.error.URLError as e:
        _reason = getattr(e, "reason", e)
        if "timed out" in str(_reason).lower() or "timeout" in str(_reason).lower():
            log.warning(f"{label} download failed: {redact_url(url)} -> timeout ({timeout}s)")
            return {"error": "timeout"}
        log.warning(f"{label} download failed: {redact_url(url)} -> {redact_text(_reason)}")
        return {"error": str(_reason)}
    except Exception as e:
        log.warning(f"{label} download failed: {redact_url(url)} -> {redact_text(e)}")
        return {"error": str(e)}


def _download_user_image(url: str, token: str, max_size: int = USER_IMAGE_MAX_SIZE,
                         timeout: int = USER_IMAGE_TIMEOUT) -> dict:
    return _download_authed(
        url, token, allowed_prefix=_USER_IMAGE_URL_PREFIX, ctype_prefixes=("image/",),
        max_size=max_size, timeout=timeout, accept="image/*", label="image",
        ctype_error="non-image content-type")


def extract_gitcode_user_attachment_urls(text: "str | None") -> list[str]:
    if not text:
        return []
    urls = _USER_ATTACHMENT_URL_RE.findall(text)
    return list(dict.fromkeys(urls))


def parse_gitcode_user_attachment(url: str) -> dict | None:
    from urllib.parse import urlsplit, unquote
    try:
        parts = urlsplit(url or "")
    except Exception:
        return None
    if (parts.netloc or "").lower() != "gitcode.com":
        return None
    segs = [s for s in (parts.path or "").split("/") if s]
    if len(segs) < 4 or segs[0] != "user-attachments" or segs[1] not in ("files", "assets"):
        return None
    original_name = unquote(segs[-1])
    key_segs = segs[2:-1]
    if not key_segs or not original_name:
        return None
    return {
        "url": url,
        "file_key": "-".join(key_segs),
        "original_name": original_name,
        "source_kind": segs[1],
    }


def _url_ext(url: str) -> str:
    last = (url or "").split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return os.path.splitext(last)[1].lower()


def attachment_kind(url: str, content_type: str = "") -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("image/"):
        return "image"
    if ct.startswith("video/"):
        return "video"
    ext = _url_ext(url)
    if ext in USER_ATTACHMENT_VIDEO_EXTS:
        return "video"
    if ext in USER_ATTACHMENT_IMAGE_EXTS:
        return "image"
    return "file"


def is_media_attachment_url(url: str) -> bool:
    ext = _url_ext(url)
    return (not ext) or ext in USER_ATTACHMENT_ALLOWED_EXTS


def _attachment_ext(url: str, content_type: str = "", kind: str = "",
                    allowed_exts: "set | None" = None) -> str:
    _allowed = USER_ATTACHMENT_ALLOWED_EXTS if allowed_exts is None else allowed_exts
    ext = _url_ext(url)
    if ext in _allowed:
        return ext
    ct = (content_type or "").split(";")[0].strip().lower()
    ct_ext = _CONTENT_TYPE_EXT_MAP.get(ct)
    if ct_ext in _allowed:
        return ct_ext
    return ""


def _download_user_attachment(url: str, token: str, max_size: int = USER_ATTACHMENT_MAX_SIZE,
                              timeout: int = USER_ATTACHMENT_TIMEOUT) -> dict:
    return _download_authed(
        url, token, allowed_prefix=_USER_ATTACHMENT_URL_PREFIX,
        ctype_prefixes=_USER_ATTACHMENT_ALLOWED_CTYPES, max_size=max_size, timeout=timeout,
        label="attachment", ctype_error="unsupported content-type")


USER_ATTACHMENT_FILE_ALLOWED_CTYPES = (
    "text/", "application/", "image/", "video/", "audio/",
)


def _download_user_attachment_file(url: str, token: str, max_size: int = USER_ATTACHMENT_MAX_SIZE,
                                   timeout: int = USER_ATTACHMENT_TIMEOUT) -> dict:
    return _download_authed(
        url, token, allowed_prefix=_USER_ATTACHMENT_URL_PREFIX,
        ctype_prefixes=USER_ATTACHMENT_FILE_ALLOWED_CTYPES, max_size=max_size, timeout=timeout,
        label="attachment", ctype_error="unsupported content-type")


_COMMENT_ATTACHMENT_PROXY_SECRET = (
    (os.environ.get("GRAPE_COMMENT_ATTACHMENT_PROXY_SECRET") or "").strip()
    or (os.environ.get("GRAPE_SERVICE_SECRET") or "").strip()
    or __import__("secrets").token_hex(32)
)
_COMMENT_ATTACHMENT_PROXY_PURPOSE = "comment_attachment_proxy:v1"
COMMENT_ATTACHMENT_PROXY_TTL = 600


def sign_comment_attachment_proxy(owner: str, repo: str, source_url: str,
                                  ttl: int = COMMENT_ATTACHMENT_PROXY_TTL) -> tuple[int, str]:
    import hashlib
    import hmac as _hmac
    import time as _time
    exp = int(_time.time()) + int(ttl)
    payload = f"{owner}/{repo}\x00{source_url or ''}\x00{exp}"
    sig = _hmac.new(_COMMENT_ATTACHMENT_PROXY_SECRET.encode(),
                    f"{_COMMENT_ATTACHMENT_PROXY_PURPOSE}\x00{payload}".encode(),
                    hashlib.sha256).hexdigest()
    return exp, sig


def verify_comment_attachment_proxy(owner: str, repo: str, source_url: str,
                                    exp, sig: str) -> bool:
    import hashlib
    import hmac as _hmac
    import time as _time
    try:
        exp_i = int(exp)
    except Exception:
        return False
    now = int(_time.time())
    if exp_i <= now or exp_i > now + int(COMMENT_ATTACHMENT_PROXY_TTL):
        return False
    payload = f"{owner}/{repo}\x00{source_url or ''}\x00{exp_i}"
    expected = _hmac.new(_COMMENT_ATTACHMENT_PROXY_SECRET.encode(),
                         f"{_COMMENT_ATTACHMENT_PROXY_PURPOSE}\x00{payload}".encode(),
                         hashlib.sha256).hexdigest()
    return _hmac.compare_digest(str(sig or ""), expected)


def _dedup_error_text(data: dict) -> str:
    import re as _re
    _err = str(data.get("error", ""))
    _m = _re.match(r"HTTP (\d{3})", _err)
    _code = f"({_m.group(1)})" if _m else ""
    return f"幂等查重失败（token 可能失效）: API request failed {_code}: {_err[:200]}"


def _verify_bot_token_401(provider: str, token: str) -> bool:
    try:
        from src.domains.mgmt.public import bot_token_status as _bts_proxy
        _rbs = _bts_proxy()
        _rbs._verify_token_live(provider, token)
        return False
    except Exception as e:
        from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
        return extract_http_status_from_exc(e) == 401


def _native_issue_number(n):
    from src.kernel.issue_ident import native_issue_number
    return native_issue_number(n)


# open Issue 枚举的分页参数（Issue #7692 回填）。
# B2 Critical：无硬编码默认值——env 未设时为 None（调用方必须显式传参或设 env）。
# 生产部署必须设置以下 env 变量（见 docs/issue-7692/pending-values.md）。
_OPEN_ISSUES_DEFAULT_PER_PAGE = (
    int(_v) if (_v := os.environ.get("OPEN_ISSUES_PER_PAGE")) and _v.strip() else None
)
_OPEN_ISSUES_DEFAULT_MAX_PAGES = (
    int(_v) if (_v := os.environ.get("OPEN_ISSUES_MAX_PAGES")) and _v.strip() else None
)
_OPEN_ISSUES_DEFAULT_TIMEOUT = (
    int(_v) if (_v := os.environ.get("OPEN_ISSUES_TIMEOUT")) and _v.strip() else None
)
_OPEN_ISSUE_STATES = ("open", "opened", "active")


def _open_issue_page_items(data) -> list:
    """归一上游分页响应；带 error 即抛（不把故障伪装成没有 Issue）。"""
    if isinstance(data, dict):
        if "error" in data:
            raise RuntimeError(_dedup_error_text(data))
        _cand = data.get("data") if isinstance(data.get("data"), list) else (
            data.get("items") or data.get("records") or [])
        return _cand or []
    return data if isinstance(data, list) else []


def _open_issue_from_item(it) -> dict | None:
    """单条归一为 number/title/user_login；PR、关闭态、缺少编号返回 None。"""
    if not isinstance(it, dict):
        return None
    # GitHub 的 /issues 会同时返回 PR（带 pull_request），必须排除，否则 PR 号被当 Issue 补发。
    if it.get("pull_request") or it.get("merge_request"):
        return None
    st = str(it.get("state") or "").lower()
    if st and st not in _OPEN_ISSUE_STATES:
        return None
    n = it.get("number") or it.get("iid") or it.get("id")
    if not n:
        return None
    _user = it.get("user") or it.get("author") or {}
    _login = ""
    if isinstance(_user, dict):
        _login = str(_user.get("login") or _user.get("username") or "")
    return {"number": _native_issue_number(n),
            "title": str(it.get("title") or ""),
            "user_login": _login}


def _issue_label_names(issue) -> list:
    if not isinstance(issue, dict):
        return []
    raw = issue.get("labels")
    if not raw:
        return []
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, dict):
        items = [raw]
    else:
        items = list(raw)
    out: list = []
    seen = set()
    for item in items:
        if isinstance(item, dict):
            item = item.get("name") or item.get("title") or ""
        name = str(item or "").strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(name)
    return out


class VcsPathContractError(ValueError):
    pass


class VcsApiClient:

    def __init__(self, provider: str, token: str, owner: str, repo: str):
        self.provider = provider
        self.token = token
        from src.kernel.repo_key import strip_provider_prefix
        self.owner = strip_provider_prefix(owner)
        self.repo = repo

    @property
    def _project_path(self) -> str:
        from urllib.parse import quote as _q
        return _q(f"{self.owner}/{self.repo}", safe="")


    def _ledger(self, content_type: str, content_id, issue_number, body: str = "",
                origin_task: str = "") -> None:
        try:
            from src.kernel.outbound_ledger import record_outbound, content_hash_md5
            from src.kernel.repo_key import to_repo_key
            if content_id is None or str(content_id) == "":
                return
            _rk = to_repo_key(f"{self.owner}/{self.repo}", self.provider)
            record_outbound(self.provider, _rk, content_type, str(content_id),
                            issue_number=str(issue_number or ""),
                            origin_task=origin_task or "",
                            content_hash=content_hash_md5(body) if body else "")
        except Exception as e:
            log.warning(f"VcsApiClient ledger record failed (non-blocking): {e}")

    def _invalidate_issue_readback(self, issue_number) -> None:
        try:
            from src.kernel.repo_key import to_repo_key
            invalidate_issue_readback(
                to_repo_key(f"{self.owner}/{self.repo}", self.provider), issue_number)
        except Exception as exc:
            log.debug(f"VcsApiClient: invalidate issue readback skipped: {exc}")

    def post_issue_comment(self, issue_number: int, body: str) -> dict:
        body = separate_bare_url_description(body)
        _resp = self._request("POST", self._generic_path(
            f"/repos/{self.owner}/{self.repo}/issues/{issue_number}/comments",
            f"/issues/{issue_number}/notes"), {"body": body})
        if isinstance(_resp, dict) and "error" not in _resp:
            from src.kernel.outbound_ledger import extract_content_id
            _cid = extract_content_id(_resp, "issue_comment")
            self._ledger("issue_comment", _cid or issue_number, issue_number, body)
        return _resp

    def list_issue_comments(self, issue_number: int, per_page: int = 100,
                            max_pages: int = 20, timeout: int = 30) -> list:
        _out: list = []
        _prev = None
        for _page in range(1, max_pages + 1):
            _resp = self._request("GET", self._generic_path(
                f"/repos/{self.owner}/{self.repo}/issues/{issue_number}"
                f"/comments?per_page={per_page}&page={_page}",
                f"/issues/{issue_number}/notes?per_page={per_page}&page={_page}"),
                timeout=timeout)
            if not isinstance(_resp, list) or not _resp:
                break
            if _resp == _prev:
                break
            _prev = _resp
            _out.extend(_resp)
            if len(_resp) < per_page:
                break
        return _out

    def list_pr_comments(self, pr_number: int, per_page: int = 100,
                         max_pages: int = 20, timeout: int = 30) -> list:
        if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
            raise ValueError(f"PR number must be a positive integer: {pr_number!r}")
        card = self._platform_card()
        if card is None:
            raise RuntimeError(
                f"PR comments unavailable: provider {self.provider!r} has no platform card")
        if card.dialect == "gitlab":
            _base = f"/projects/{self._project_path}/merge_requests/{pr_number}/notes"
        elif (getattr(card, "pr_comment_endpoint", "") or "pulls") == "issues":
            _base = f"/repos/{self.owner}/{self.repo}/issues/{pr_number}/comments"
        else:
            _base = f"/repos/{self.owner}/{self.repo}/pulls/{pr_number}/comments"
        _out: list = []
        _prev = None
        for _page in range(1, max_pages + 1):
            _resp = self._request(
                "GET", f"{_base}?per_page={per_page}&page={_page}", timeout=timeout)
            if not isinstance(_resp, list):
                raise RuntimeError(
                    f"PR comments unavailable: provider {self.provider!r} "
                    f"returned {type(_resp).__name__} for PR #{pr_number} page {_page}")
            if not _resp:
                break
            if _resp == _prev:
                break
            _prev = _resp
            _out.extend(_resp)
            if len(_resp) < per_page:
                break
        return _out



    def create_issue(self, title: str, body: str = "", assignee: str = "",
                     timeout: int = CREATE_ISSUE_HTTP_TIMEOUT,
                     priority: int | None = None, issue_type: str = "") -> dict:
        card = self._platform_card()
        if card is None:
            return self._unsupported()
        if self._dialect_is_gitlab():
            data: dict = {"title": title, "description": body}
            _ids = self._gitlab_assignee_ids(assignee)
            if _ids:
                data["assignee_ids"] = _ids
        else:
            data = {"title": title, "body": body}
            if assignee:
                data["assignee"] = assignee
        if priority is not None or issue_type:
            from src.domains.runtime.vcs.issue_create_fields import (
                issue_create_native_fields)
            data.update(issue_create_native_fields(self.provider, priority, issue_type))
        # D41/S61：issue 写端点形态按卡能力位派生（gitee 实弹观测：
        _form = card.api_auth == "query_token"
        if card.issue_write_form == "owner_param":
            data = dict(data)
            data["repo"] = self.repo
            return self._request("POST", f"/repos/{self.owner}/issues", data,
                                 form=_form, timeout=timeout)
        return self._request("POST", self._generic_path(
            f"/repos/{self.owner}/{self.repo}/issues", "/issues"), data,
            form=_form, timeout=timeout)

    def get_issue(self, issue_number: int, timeout: float = 30.0, *,
                  quiet_404: bool = False,
                  neg_cache_ttl: "int | None" = None) -> dict:
        from src.kernel.repo_key import to_repo_key
        _rk = to_repo_key(f"{self.owner}/{self.repo}", self.provider)
        _cached = get_cached_ref_404(_rk, issue_number)
        if _cached is not None:
            return _cached
        d = self._request("GET", self._generic_path(
            f"/repos/{self.owner}/{self.repo}/issues/{issue_number}",
            f"/issues/{issue_number}"), timeout=timeout)
        if isinstance(d, dict) and "error" not in d:
            return d
        if isinstance(d, dict) and str(d.get("status_code", "")) == "404":
            return remember_ref_404(_rk, issue_number,
                                    str(d.get("detail", "") or ""),
                                    warn=not quiet_404, ttl=neg_cache_ttl)
        return d

    def _ability(self, name: str, default: bool = False) -> bool:
        card = self._platform_card()
        if card is not None:
            val = getattr(card, name, None)
            if isinstance(val, bool):
                return val
        try:
            from importlib import import_module
            mod = import_module(f"src.domains.runtime.vcs.providers.{self.provider}")
        except Exception:
            return default
        val = getattr(mod, name.upper(), None)
        if val is None:
            return default
        return bool(val)

    def add_issue_labels(self, issue_number: int, labels: list, timeout: int = 30) -> dict:
        card = self._platform_card()
        if card is None:
            return self._unsupported()
        want = [str(x).strip() for x in (labels or []) if str(x).strip()]
        if not want:
            return {"labels": [], "changed": False}
        cur = self.get_issue(issue_number, timeout=timeout)
        if not isinstance(cur, dict) or "error" in cur:
            return {"error": "issue_read_failed", "detail": str(cur)[:200]}
        existing = _issue_label_names(cur)
        _have = {x.lower() for x in existing}
        if all(w.lower() in _have for w in want):
            return {"labels": existing, "changed": False}
        merged = existing + [w for w in want if w.lower() not in _have]
        if self._dialect_is_gitlab():
            _resp = self._request("PUT", self._generic_path("", f"/issues/{issue_number}"),
                                  {"add_labels": ",".join(want)}, timeout=timeout)
        elif self._ability("issue_update_owner_path"):
            _payload: dict = {"labels": (merged if self._ability("labels_array_form")
                                         else ",".join(merged))}
            _payload["repo"] = (self.repo if self._ability("issue_body_repo_bare")
                                else f"{self.owner}/{self.repo}")
            _title = str(cur.get("title") or "").strip()
            if _title:
                _payload["title"] = _title
            _resp = self._request(
                "PATCH", f"/repos/{self.owner}/issues/{issue_number}", _payload,
                form=getattr(card, "issue_write_form", "repo_path") == "owner_param",
                timeout=timeout)
        else:
            _resp = self._request(
                "PATCH", self._generic_path(
                    f"/repos/{self.owner}/{self.repo}/issues/{issue_number}",
                    f"/issues/{issue_number}"),
                {"labels": merged if self._ability("labels_array_form") else ",".join(merged)},
                timeout=timeout)
        if isinstance(_resp, dict) and "error" not in _resp:
            self._ledger("issue_meta", issue_number, issue_number)
            self._invalidate_issue_readback(issue_number)
        return _resp

    def update_issue_body(self, issue_number: int, body: str, title: str = "",
                          timeout: int = 30) -> dict:
        card = self._platform_card()
        if card is None:
            return self._unsupported()
        _title = str(title or "").strip()
        if self._dialect_is_gitlab():
            data = {"description": body}
            if _title:
                data["title"] = _title
            _resp = self._request("PUT", self._generic_path("", f"/issues/{issue_number}"),
                                  data, timeout=timeout)
        elif getattr(card, "issue_write_form", "repo_path") == "owner_param":
            if not _title:
                _info = self.get_issue(issue_number, timeout=timeout)
                _title = str(_info.get("title") or "").strip() if isinstance(_info, dict) else ""
                if not isinstance(_info, dict) or "error" in _info or not _title:
                    detail = str(_info)[:200] if not isinstance(_info, dict) or "error" in _info \
                        else "empty title"
                    log.warning(f"VcsApiClient.update_issue_body: title unavailable "
                                f"({self.provider}/{self.owner}/{self.repo}#{issue_number}): {detail}")
                    return {"error": "issue_title_unavailable", "detail": detail}
            _resp = self._request("PATCH", f"/repos/{self.owner}/issues/{issue_number}",
                                  {"body": body, "repo": self.repo, "title": _title},
                                  form=True, timeout=timeout)
        elif self._ability("issue_update_owner_path"):
            data = {"body": body,
                    "repo": (self.repo if self._ability("issue_body_repo_bare")
                             else f"{self.owner}/{self.repo}")}
            if not _title:
                cur = self.get_issue(issue_number, timeout=timeout)
                if isinstance(cur, dict) and "error" not in cur:
                    _title = str(cur.get("title") or "").strip()
            if _title:
                data["title"] = _title
            _resp = self._request(
                "PATCH", f"/repos/{self.owner}/issues/{issue_number}", data,
                timeout=timeout)
        else:
            _resp = self._request(
                "PATCH", self._generic_path(
                    f"/repos/{self.owner}/{self.repo}/issues/{issue_number}",
                    f"/issues/{issue_number}"), {"body": body}, timeout=timeout)
        if isinstance(_resp, dict) and "error" not in _resp:
            self._ledger("issue_edit", issue_number, issue_number, body)
            self._invalidate_issue_readback(issue_number)
        return _resp


    def close_issue(self, issue_number: int) -> dict:
        card = self._platform_card()
        if card is None:
            return self._unsupported()
        if self._dialect_is_gitlab():
            _resp = self._request("PUT", self._generic_path(
                "", f"/issues/{issue_number}"), {"state_event": "close"})
        elif getattr(card, "issue_write_form", "repo_path") == "owner_param":
            try:
                _info = self.get_issue(issue_number)
                _title = str(_info.get("title") or "") if isinstance(_info, dict) else ""
            except Exception:
                _title = ""
            _resp = self._request("PATCH", f"/repos/{self.owner}/issues/{issue_number}",
                                  {"state": "closed", "repo": self.repo, "title": _title}, form=True)
        elif card.api_auth == "query_token":
            try:
                _info = self.get_issue(issue_number)
                _title = str(_info.get("title") or "") if isinstance(_info, dict) else ""
            except Exception:
                _title = ""
            _resp = self._request("PATCH", self._generic_path(
                f"/repos/{self.owner}/{self.repo}/issues/{issue_number}",
                f"/issues/{issue_number}"),
                {"state": "close", "repo": f"{self.owner}/{self.repo}", "title": _title})
        else:
            _resp = self._request("PATCH", self._generic_path(
                f"/repos/{self.owner}/{self.repo}/issues/{issue_number}",
                f"/issues/{issue_number}"), {"state": "closed"})
        if isinstance(_resp, dict) and "error" not in _resp:
            self._ledger("issue_close", issue_number, issue_number)
            self._invalidate_issue_readback(issue_number)
        return _resp


    def find_open_issue_by_title(self, title: str, max_pages: int = 1000,
                                 timeout: int = 30,
                                 exclude_number=None) -> "int | None":
        try:
            return self._find_open_issue_impl(title, max_pages, timeout,
                                               exclude_number=exclude_number)
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"幂等查重失败（token 可能失效）: {e}")

    def _find_open_issue_impl(self, title: str, max_pages: int, timeout: int = 30,
                              exclude_number=None) -> "int | None":
        import urllib.parse as _up
        _card = self._platform_card()
        _use_cache = exclude_number is None
        if _card is not None and _card.issue_search:
            _q = _up.quote(f'{title} in:title repo:{self.owner}/{self.repo} is:issue is:open')
            data = self._request("GET", f"/search/issues?q={_q}&per_page=5", timeout=timeout)
            if isinstance(data, dict) and "error" in data:
                raise RuntimeError(_dedup_error_text(data))
            if not isinstance(data, dict) or "items" not in data:
                _msg = data.get("message", "") if isinstance(data, dict) else str(data)[:200]
                if _msg:
                    raise RuntimeError(f"幂等查重失败（GitHub API 异常）: {_msg}")
                return None
            for it in (data.get("items") or []):
                if isinstance(it, dict) and str(it.get("title") or "").strip() == title.strip():
                    n = it.get("number")
                    if not n:
                        continue
                    if exclude_number is not None and str(_native_issue_number(n)) == str(exclude_number):
                        continue
                    return _native_issue_number(n)
            return None
        _title = title.strip()
        _cached = _open_title_get(self.provider, self.owner, self.repo) if _use_cache else None
        if _cached is not None:
            if _title in _cached["titles"]:
                return _cached["titles"][_title]
            if _cached.get("complete"):
                return None
        _seen: dict = dict(_cached["titles"]) if _cached else {}
        _found = None
        page = 1
        _complete = False
        while page <= max_pages:
            data = self._request(
                "GET",
                self._generic_path(
                    f"/repos/{self.owner}/{self.repo}/issues?state=open&per_page=50&page={page}",
                    f"/issues?state=opened&per_page=50&page={page}",
                ), timeout=timeout)
            if isinstance(data, dict):
                if "error" in data:
                    raise RuntimeError(_dedup_error_text(data))
                _cand = data.get("data") if isinstance(data.get("data"), list) else (
                    data.get("items") or data.get("records") or [])
                items = _cand or []
            else:
                items = data if isinstance(data, list) else []
            if not items:
                _complete = True
                break
            for it in items:
                if not isinstance(it, dict):
                    continue
                _t = str(it.get("title") or "").strip()
                st = str(it.get("state") or "").lower()
                if not _t or st not in ("open", "opened", "active", "1", "todo"):
                    continue
                n = it.get("number") or it.get("iid") or it.get("id")
                if not n:
                    continue
                _seen.setdefault(_t, _native_issue_number(n))
                if _t == _title and _found is None:
                    if (exclude_number is not None
                            and str(_native_issue_number(n)) == str(exclude_number)):
                        continue
                    _found = _native_issue_number(n)
                    break
            if _found is not None:
                break
            if len(items) < 50:
                _complete = True
                break
            page += 1
        if _use_cache:
            _open_title_put(self.provider, self.owner, self.repo, _seen, _complete)
        return _found

    def get_issue_state(self, issue_number: int) -> str:

        resp = self.get_issue(issue_number)
        if isinstance(resp, dict) and "error" not in resp:
            return str(resp.get("state", "")).lower()
        return ""

    def list_open_issues(self, max_pages: int | None = _OPEN_ISSUES_DEFAULT_MAX_PAGES,
                         per_page: int | None = _OPEN_ISSUES_DEFAULT_PER_PAGE,
                         timeout: int | None = _OPEN_ISSUES_DEFAULT_TIMEOUT,
                         on_page=None) -> list:
        """分页枚举 open Issue（Issue #7692 历史回填，只读）。

        形态兼容 {data:[]}/items/records/list；state 只保留 open/opened/active；
        PR 项（``pull_request``/``merge_request``）排除。上游错误抛 RuntimeError
        （不把鉴权/运行故障伪装成「没有 Issue」）。``on_page(page)`` 在每页响应
        到达后回调，供长枚举的调用方刷新活性心跳。

        ``max_pages``/``per_page``/``timeout`` 为 None 时抛 ValueError——
        生产部署必须通过 env 或显式传参设置（B2 Critical）。
        """
        if max_pages is None or per_page is None or timeout is None:
            raise ValueError(
                "list_open_issues requires max_pages, per_page, timeout — "
                "set OPEN_ISSUES_MAX_PAGES / OPEN_ISSUES_PER_PAGE / OPEN_ISSUES_TIMEOUT "
                "env vars or pass explicitly")
        _out: list = []
        _seen: set = set()
        page = 1
        while page <= max_pages:
            data = self._request(
                "GET",
                self._generic_path(
                    f"/repos/{self.owner}/{self.repo}/issues"
                    f"?state=open&per_page={per_page}&page={page}",
                    f"/issues?state=opened&per_page={per_page}&page={page}",
                ), timeout=timeout)
            items = _open_issue_page_items(data)
            if on_page is not None:
                on_page(page)
            if not items:
                break
            for it in items:
                issue = _open_issue_from_item(it)
                if issue is None or issue["number"] in _seen:
                    continue
                _seen.add(issue["number"])
                _out.append(issue)
            if len(items) < per_page:
                break
            page += 1
        return _out

    def create_pr(self, title: str, head: str, base: str, body: str = "",
                  origin_task: str = "") -> dict:
        data = {"title": title, "head": head, "base": base, "body": body}
        _resp = self._request("POST", self._generic_path(
            f"/repos/{self.owner}/{self.repo}/pulls", "/merge_requests"), data)
        if isinstance(_resp, dict) and "error" not in _resp:
            from src.kernel.outbound_ledger import extract_content_id
            self._ledger("pr", extract_content_id(_resp, "issue"), "", body,
                         origin_task=origin_task)
        return _resp

    def merge_pr(self, pr_number: int, merge_method: str = "", title: str = "") -> dict:
        _body = {k: v for k, v in {"merge_method": (merge_method or "").strip(),
                                   "title": (title or "").strip()}.items() if v}
        if self._dialect_is_gitlab():
            _gl_body = {"squash": True} if _body.get("merge_method") == "squash" else {}
            _resp = self._request("PUT", self._generic_path(
                "", f"/merge_requests/{pr_number}/merge"), _gl_body)
        else:
            _resp = self._request("PUT", self._generic_path(
                f"/repos/{self.owner}/{self.repo}/pulls/{pr_number}/merge",
                f"/merge_requests/{pr_number}/merge"), _body or {})
        if isinstance(_resp, dict) and "error" not in _resp:
            self._ledger("pr_merge", pr_number, "")
        return _resp

    def get_pr(self, pr_number: int) -> dict:
        return self._request("GET", self._generic_path(
            f"/repos/{self.owner}/{self.repo}/pulls/{pr_number}",
            f"/merge_requests/{pr_number}"))

    def pr_linked_issues(self, pr_number: int, timeout: int = 30) -> list:
        if _PR_LINKED_ISSUES_UNSUPPORTED.get(self.provider):
            return []
        if self._dialect_is_gitlab():
            path = self._generic_path("", f"/merge_requests/{pr_number}/closes_issues")
        else:
            path = f"/repos/{self.owner}/{self.repo}/pulls/{pr_number}/issues"
        resp = self._request("GET", path, timeout=timeout)
        if isinstance(resp, list):
            return resp
        if isinstance(resp, dict) and resp.get("status_code") in (_HTTP_NOT_FOUND, _HTTP_METHOD_NOT_ALLOWED):
            _PR_LINKED_ISSUES_UNSUPPORTED[self.provider] = True
        return []

    def list_branches(self, max_pages: int = 5, per_page: int = 100,
                      with_truncation: bool = False):
        branches: list[dict] = []
        if self._dialect_is_gitlab():
            path = f"/projects/{self._project_path}/repository/branches"
        else:
            path = f"/repos/{self.owner}/{self.repo}/branches"
        page = 1
        while page <= max_pages:
            data = self._card_or_legacy_get(f"{path}?per_page={per_page}&page={page}")
            if isinstance(data, dict) and data.get("error"):
                if with_truncation:
                    raise RuntimeError(str(data.get("error")))
                break
            if not isinstance(data, list) or not data:
                break
            for b in data:
                branches.append({"name": b.get("name", ""),
                                 "protected": bool(b.get("protected", False))})
            if len(data) < per_page:
                return (branches, False) if with_truncation else branches
            page += 1
        truncated = page > max_pages
        return (branches, truncated) if with_truncation else branches

    def get_default_branch(self) -> str:
        if self._dialect_is_gitlab():
            path = f"/projects/{self.owner}%2F{self.repo}"
        else:
            path = f"/repos/{self.owner}/{self.repo}"
        info = self._request("GET", path)
        if isinstance(info, dict) and not info.get("error"):
            return str(info.get("default_branch") or "")
        return ""

    def list_prs(self, state: str = "all", head: str = "",
                 max_pages: int = 20, page: int = 0,
                 per_page: int = 100,
                 timeout: "float | None" = None) -> list | dict:
        _card = self._platform_card()
        if _card is None:
            return {"error": f"unsupported provider: {self.provider}"}
        _size = max(1, int(per_page or 100))

        def _get(path):
            if timeout is None:
                return self._request("GET", path)
            return self._request("GET", path, timeout=timeout)

        if self._dialect_is_gitlab():
            _gl_state = "opened" if str(state or "").strip().lower() == "open" else state

            def _fetch(_page):
                path = (f"/projects/{self._project_path}/merge_requests"
                        f"?state={_gl_state}&per_page={_size}&page={_page}")
                return self._request("GET", path)
        else:
            _head_val = (f"{self.owner}:{head}"
                         if getattr(_card, "pr_head_filter", "owner_ref") == "owner_ref"
                         else head)
            _head_q = f"&head={_head_val}" if head else ""
            def _fetch(_page):
                path = (f"/repos/{self.owner}/{self.repo}/pulls?state={state}"
                        f"{_head_q}&per_page={_size}&page={_page}")
                return _get(path)
        if page and int(page) > 0:
            return _fetch(int(page))
        return paginate_pages(_fetch, page_size=_size, max_pages=max_pages)

    def list_issues(self, state: str = "all", max_pages: int = 20,
                    per_page: int = 100,
                    timeout: int | None = None,
                    page: int = 0) -> list | dict:
        """分页枚举 Issue（默认 per_page 取平台列表接口上限 100）。"""
        _card = self._platform_card()
        if _card is None:
            return {"error": f"unsupported provider: {self.provider}"}
        _size = max(1, int(per_page or 100))

        def _fetch(_page):
            if self._dialect_is_gitlab():
                path = (f"/projects/{self._project_path}/issues"
                        f"?state={state}&per_page={_size}&page={_page}")
            else:
                path = (f"/repos/{self.owner}/{self.repo}/issues"
                        f"?state={state}&per_page={_size}&page={_page}")
            data = (self._request("GET", path) if timeout is None
                    else self._request("GET", path, timeout=timeout))
            if isinstance(data, dict):
                if data.get("error"):
                    return data
                items = (data.get("items") or data.get("data") or data.get("list")
                         or data.get("records") or [])
                return items if isinstance(items, list) else []
            return data

        if page and int(page) > 0:
            return _fetch(int(page))
        return paginate_pages(_fetch, page_size=_size, max_pages=max_pages)

    def list_prs_for_issue(self, issue_number, head: str = "",
                           state: str = "all", max_pages: int = 20,
                           per_page: int = 100) -> list | dict:
        """按 Issue 定向反查关联 PR（优先 head 精确分支，再分页扫描命中即停）。

        数万 PR 的仓库全量翻页会拖到墙钟超时，把已关联的 PR 漏成「无 PR」（Issue
        #6813）。交付 PR 新建后坐落于列表最前，且多数 head 分支即 ``feat/issue-N``，
        命中即停能把查询钉在极少请求内。未命中时回退有界分页扫描，覆盖与改造前
        ``list_prs(state="all")`` 的全量路径（默认 20 页）一致，避免分支已合并/删除
        或 head 非精确 ``feat/issue-N`` 的关联 PR 落在后页被漏判。PR↔Issue 关联口径
        复用 ``extract_pr_issue_nums``（声明式关联、``/issues/N`` 与标题非自身裸
        ``#N`` 参与；正文裸 ``#N`` 与评论背景不参与，且本方法不拉取 PR 评论），
        与通知/对账同源。

        head 探测失败（平台过滤报错）降级为未命中并继续扫描，仅当扫描同样失败才
        返回 error：head 过滤异常不应把已交付任务判成查询失败（同 #6813 误杀族）。
        """
        try:
            issue_number = int(issue_number)
        except (TypeError, ValueError):
            return {"error": f"invalid issue number: {issue_number!r}"}
        if issue_number <= 0:
            return []
        from src.domains.runtime.vcs.issue_ref_filter import extract_pr_issue_nums

        def _linked(prs) -> list:
            out = []
            for pr in prs or []:
                if isinstance(pr, dict) and issue_number in extract_pr_issue_nums(pr):
                    out.append(pr)
            return out

        size = max(1, int(per_page or 100))
        if head:
            first = self.list_prs(state=state, head=head, max_pages=1,
                                  page=1, per_page=size)
            if isinstance(first, dict):
                log.warning(f"list_prs_for_issue: head probe failed "
                            f"head={head!r}, fallback to paged scan: "
                            f"{str(first.get('error') or first)[:160]}")
            else:
                hit = _linked(first)
                if hit:
                    return hit
        matched: list = []
        for p in range(1, max(1, int(max_pages or 1)) + 1):
            part = self.list_prs(state=state, page=p, per_page=size)
            if isinstance(part, dict):
                return part
            if not isinstance(part, list) or not part:
                break
            matched.extend(_linked(part))
            if matched:
                break
            if len(part) < size:
                break
        return matched

    def _dialect_is_gitlab(self) -> bool:
        card = self._platform_card()
        return bool(card is not None and card.dialect == "gitlab")

    def _gitlab_users_by_username(self, username: str, timeout: "int | None" = None) -> "list | dict":
        from urllib.parse import quote as _quote
        _name = str(username or "").strip()
        if not _name:
            return []
        _path = _GITLAB_USERS_ENDPOINT.format(name=_quote(_name, safe=""))
        if timeout is None:
            return self._request("GET", _path)
        return self._request("GET", _path, timeout=timeout)

    def _gitlab_assignee_ids(self, assignee: str) -> list:
        _raw = str(assignee or "").strip()
        if not _raw:
            return []
        if _raw.isdigit():
            return [int(_raw)]
        try:
            users = self._gitlab_users_by_username(_raw)
        except Exception as e:
            log.warning(f"gitlab assignee resolve failed ({_raw}): {e}")
            return []
        if not isinstance(users, list):
            log.warning(f"gitlab assignee resolve failed ({_raw}): {users}")
            return []
        for u in users:
            if not isinstance(u, dict):
                continue
            if str(u.get("username", "")).lower() == _raw.lower() and u.get("id"):
                return [int(u["id"])]
        log.warning(f"gitlab assignee not found: {_raw}")
        return []

    def create_branch(self, branch_name: str, refs: str = "main") -> dict:
        card = self._platform_card()
        if self._dialect_is_gitlab():
            return self._card_request("POST",
                f"/projects/{self._project_path}/repository/branches",
                {"branch": branch_name, "ref": refs}, form=True)
        if card is not None and getattr(card, "branch_create_form", "form") == "refs_sha":
            base = refs or "main"
            info = self._card_request("GET", f"/repos/{self.owner}/{self.repo}/branches/{base}")
            sha = ((info or {}).get("commit") or {}).get("sha", "") if isinstance(info, dict) else ""
            if not sha:
                rinfo = self._card_request("GET", f"/repos/{self.owner}/{self.repo}")
                default_branch = (rinfo or {}).get("default_branch", "main") if isinstance(rinfo, dict) else "main"
                info = self._card_request("GET",
                    f"/repos/{self.owner}/{self.repo}/branches/{default_branch}")
                sha = ((info or {}).get("commit") or {}).get("sha", "") if isinstance(info, dict) else ""
            if not sha:
                return {"error": "no base sha", "status_code": 502}
            return self._card_request("POST", f"/repos/{self.owner}/{self.repo}/git/refs",
                {"ref": f"refs/heads/{branch_name}", "sha": sha})
        return self._card_request("POST", f"/repos/{self.owner}/{self.repo}/branches",
            {"branch_name": branch_name, "refs": refs}, form=True)

    def get_file(self, path: str, ref: str = "") -> dict:
        path = str(path or "").strip().lstrip("/")
        if not path:
            return {"content": "", "endpoint": ""}
        import base64
        from urllib.parse import quote

        if self._dialect_is_gitlab():
            rinfo = self._card_request("GET", f"/projects/{self._project_path}")
            if isinstance(rinfo, dict) and rinfo.get("error"):
                return {"content": "", "endpoint": "",
                        "error": rinfo.get("error"),
                        "status_code": rinfo.get("status_code")}
            default_branch = (
                (rinfo or {}).get("default_branch", "main")
                if isinstance(rinfo, dict) else "main"
            )
            branch = ref or default_branch
            data = self._card_request(
                "GET",
                f"/projects/{self._project_path}/repository/files/"
                f"{quote(path, safe='')}?ref={branch}",
            )
            if isinstance(data, dict) and data.get("error"):
                return {"content": "", "endpoint": "",
                        "error": data.get("error"),
                        "status_code": data.get("status_code")}
            content = (data or {}).get("content", "") if isinstance(data, dict) else ""
            if content:
                try:
                    return {"content": base64.b64decode(content).decode("utf-8"),
                            "endpoint": "gitlab_file"}
                except Exception:
                    return {"content": "", "endpoint": "",
                            "error": "file decode failed"}
            return {"content": "", "endpoint": ""}

        suffix = f"?ref={ref}" if ref else ""
        data = self._card_request(
            "GET", f"/repos/{self.owner}/{self.repo}/contents/{path}{suffix}")
        if isinstance(data, dict) and data.get("error"):
            return {"content": "", "endpoint": "",
                    "error": data.get("error"),
                    "status_code": data.get("status_code")}
        if not isinstance(data, dict):
            return {"content": "", "endpoint": ""}
        content = data.get("content", "")
        if not content:
            return {"content": "", "endpoint": ""}
        try:
            return {"content": base64.b64decode(content).decode("utf-8"),
                    "endpoint": "contents"}
        except Exception:
            return {"content": "", "endpoint": "", "error": "file decode failed"}

    def get_tree(self, sha: str, recursive: bool = False,
                 page: int = 0, per_page: int = 0) -> dict:
        if self._dialect_is_gitlab():
            return {"error": "tree api unsupported for gitlab dialect",
                    "unsupported": True}
        from urllib.parse import quote
        path = (f"/repos/{self.owner}/{self.repo}/git/trees/"
                f"{quote(str(sha or ''), safe='')}")
        params = []
        if recursive:
            params.append("recursive=1")
        if page:
            params.append(f"page={int(page)}")
        if per_page:
            params.append(f"per_page={int(per_page)}")
        if params:
            path += "?" + "&".join(params)
        return self._card_request("GET", path)

    def get_blob_bytes(self, blob_sha: str) -> bytes:
        if self._dialect_is_gitlab():
            raise NotImplementedError("blob api unsupported for gitlab dialect")
        from urllib.parse import quote
        import base64 as _b64
        data = self._card_request(
            "GET", f"/repos/{self.owner}/{self.repo}/git/blobs/"
                   f"{quote(str(blob_sha or ''), safe='')}")
        if not isinstance(data, dict) or data.get("error"):
            return b""
        content = data.get("content") or ""
        if not content:
            return b""
        if str(data.get("encoding") or "").lower() == "base64":
            try:
                return _b64.b64decode(content, validate=False)
            except Exception:
                return b""
        if isinstance(content, str):
            return content.encode("utf-8")
        return b""

    def get_readme(self) -> dict:
        if self._dialect_is_gitlab():
            rinfo = self._card_request("GET", f"/projects/{self._project_path}")
            default_branch = (rinfo or {}).get("default_branch", "main") if isinstance(rinfo, dict) else "main"
            data = self._card_request("GET",
                f"/projects/{self._project_path}/repository/files/README.md?ref={default_branch}")
            content = (data or {}).get("content", "") if isinstance(data, dict) else ""
            if content:
                try:
                    import base64
                    return {"content": base64.b64decode(content).decode("utf-8"), "endpoint": "gitlab_file"}
                except Exception:
                    return {"content": "", "endpoint": ""}
            return {"content": "", "endpoint": ""}
        import base64
        for endpoint, path in (("readme", f"/repos/{self.owner}/{self.repo}/readme"),
                               ("contents", f"/repos/{self.owner}/{self.repo}/contents/README.md"),
                               ("contents_lower", f"/repos/{self.owner}/{self.repo}/contents/readme.md")):
            data = self._card_request("GET", path)
            content = (data or {}).get("content", "") if isinstance(data, dict) else ""
            if not content or (isinstance(data, dict) and data.get("error")):
                continue
            try:
                return {"content": base64.b64decode(content).decode("utf-8"), "endpoint": endpoint}
            except Exception:
                continue
        return {"content": "", "endpoint": ""}


    def _card_or_legacy_get(self, path: str) -> dict:
        return self._request("GET", path)


    def get_repo_info(self, timeout: int = 30) -> dict:
        return self._request("GET", self._generic_path(
            f"/repos/{self.owner}/{self.repo}", ""), timeout=timeout)

    def get_user(self, username: str, timeout: "int | None" = None) -> dict:
        from urllib.parse import quote as _quote
        _name = str(username or "").strip()
        if not _name:
            return {"error": "empty username"}
        if self._dialect_is_gitlab():
            _data = self._gitlab_users_by_username(_name, timeout=timeout)
            if isinstance(_data, dict):
                return _data
            if not isinstance(_data, list):
                return {"error": "unexpected gitlab users response"}
            for _user in _data:
                if not isinstance(_user, dict):
                    continue
                if str(_user.get("username") or "").strip().lower() == _name.lower():
                    return _user
            return {"error": f"HTTP {_HTTP_NOT_FOUND}", "status_code": _HTTP_NOT_FOUND}
        if timeout is None:
            return self._request("GET", f"/users/{_quote(_name, safe='')}")
        return self._request("GET", f"/users/{_quote(_name, safe='')}", timeout=timeout)

    def repo_exists(self, timeout: int = 30) -> bool:
        info = self.get_repo_info(timeout=timeout)
        if isinstance(info, dict) and str(info.get("error", "")).strip() == "HTTP 404":
            return False
        return True


    def download_user_attachment(self, url: str, max_size: int = USER_ATTACHMENT_MAX_SIZE,
                                 timeout: int = USER_ATTACHMENT_TIMEOUT) -> dict:
        return _download_user_attachment(url, self.token, max_size=max_size, timeout=timeout)


    def download_user_attachment_file(self, url: str, max_size: int = USER_ATTACHMENT_MAX_SIZE,
                                      timeout: int = USER_ATTACHMENT_TIMEOUT) -> dict:
        return _download_user_attachment_file(url, self.token, max_size=max_size, timeout=timeout)


    def download_user_image(self, url: str, max_size: int = USER_IMAGE_MAX_SIZE,
                            timeout: int = USER_IMAGE_TIMEOUT) -> dict:
        return _download_user_image(url, self.token, max_size=max_size, timeout=timeout)


    def _platform_card(self):
        try:
            from src.domains.runtime.vcs.platform_card import get_platform_card
            return get_platform_card(self.provider)
        except Exception:
            return None

    def _card_request(self, method: str, path: str, data: dict | None = None,
                      form: bool = False, timeout: int = 30) -> dict:
        card = self._platform_card()
        if card is None:
            return self._unsupported()
        url = f"{card.api_base}{path}"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        auth = card.api_auth
        if auth == "query_token":
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}access_token={self.token}"
        elif auth == "token_header":
            headers["Authorization"] = f"token {self.token}"
            headers["Accept"] = "application/vnd.github.v3+json"
        elif auth == "private_token":
            headers["PRIVATE-TOKEN"] = self.token
        else:
            headers["Authorization"] = f"Bearer {self.token}"
        if form and data:
            import urllib.parse as _up
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            return self._do_request(url, method, _up.urlencode(data), headers=headers,
                                    timeout=timeout)
        return self._do_request(url, method, data, headers=headers, timeout=timeout)

    def _generic_path(self, github_style: str, gitlab_style: "str | None" = None) -> str:
        card = self._platform_card()
        if card and card.dialect == "gitlab" and gitlab_style is not None:
            path = f"/projects/{self._project_path}{gitlab_style}"
            return self._assert_gitlab_path(path)
        if not github_style and gitlab_style is not None:
            path = f"/projects/{self._project_path}{gitlab_style}"
            return self._assert_gitlab_path(path)
        if card and card.dialect == "gitlab":
            raise VcsPathContractError(
                f"{self.provider}: gitlab 方言端点必须给出 gitlab_style"
                f"（收到 github 形态 {github_style!r}）")
        return github_style

    def _assert_gitlab_path(self, path: str) -> str:
        if path.startswith("/repos/"):
            raise VcsPathContractError(f"{self.provider}: gitlab 路径不得以 /repos/ 开头: {path}")
        return path

    def _unsupported(self) -> dict:
        return {"error": f"unsupported provider: {self.provider}"}

    def _request(self, method: str, path: str, data: dict | None = None,
                 form: bool = False, timeout: int = 30) -> dict:
        result = self._card_request(method, path, data, form=form, timeout=timeout)
        self._note_auth_failure(result, method)
        return result

    def _note_auth_failure(self, result, method: str) -> None:
        if str(method or "").upper() in ("GET", "HEAD", "OPTIONS"):
            return
        if not isinstance(result, dict):
            return
        _code = result.get("status_code")
        if _code is None:
            from src.domains.runtime.vcs.token_error import extract_http_status_from_result
            _code = extract_http_status_from_result(result)
        if _code != 401:
            return
        try:
            from src.kernel.repo_key import to_repo_key
            from src.domains.mgmt.public import bot_token_status as _bts_proxy
            _rbs = _bts_proxy()
            _rk = to_repo_key(f"{self.owner}/{self.repo}", provider=self.provider)
            if not _rbs.is_repo_bot_token(_rk, self.token):
                return
            if not _verify_bot_token_401(self.provider, self.token):
                return
            _rbs.record_invalid(_rk)
        except Exception as e:
            from src.kernel.config import log
            log.debug("VcsApiClient: record invalid bot token failed: %s", e)

    @staticmethod
    def _do_request(url: str, method: str, data: "dict | str | bytes | None" = None,
                    headers: dict | None = None,
                    _span_target: str = "", timeout: int = 30) -> dict:
        if not _span_target:
            from urllib.parse import urlparse as _up
            _p = _up(url)
            _span_target = "%s%s" % (_p.netloc.split(".")[0], _p.path)
        from src.kernel.otel import external_call_span
        with external_call_span("vcs", _span_target,
                                {"vcs.method": method, "vcs.path": _span_target}) as _span:
            try:
                _t0 = time.monotonic()
                if isinstance(data, (bytes, str)):
                    body = data.encode("utf-8") if isinstance(data, str) else data
                else:
                    body = json.dumps(data).encode("utf-8") if data else None
                req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
                from src.domains.mgmt.user.repo_manager import upstream_timeout_seconds
                if timeout == 30:
                    timeout = upstream_timeout_seconds()
                from src.kernel.upstream_http import open_with_policy as _open_policy
                with _open_policy(req, timeout=timeout) as resp:
                    _status = int(getattr(resp, "status", 200) or 200)
                    payload = json.loads(resp.read().decode("utf-8"))
                    if _span is not None:
                        _span.set_attribute("http.status_code", _status)
                        _span.set_attribute("vcs.result", "ok" if "error" not in payload else "api_error")
                _elapsed_ms = (time.monotonic() - _t0) * 1000
                _ok_line = (f"VcsApiClient: {method} {redact_url(url)} → {_status} "
                            f"({_elapsed_ms:.0f}ms)")
                if str(method or "").upper() in ("GET", "HEAD", "OPTIONS"):
                    log.debug(_ok_line)
                else:
                    log.info(_ok_line)
                return payload
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode()
                except Exception:
                    pass
                _err_code = _status_to_error_code(e.code)
                _security_detail = None
                try:
                    from src.kernel.account_security import (
                        is_account_security_blocked, build_error_detail)
                    if is_account_security_blocked(e.code, err_body):
                        _security_detail = build_error_detail(e.code, err_body)
                        _err_code = _security_detail["error_code"]
                except Exception as _ase:
                    _security_detail = None
                    log.debug(f"VcsApiClient: account security classify skipped: "
                              f"{type(_ase).__name__}: {_ase}")
                if method == "GET" and e.code == 404 and _ref_404_log_quiet(url):
                    log.debug(f"VcsApiClient: {method} {redact_url(url)} → HTTP 404 "
                              f"(covered by ref-404 negative cache)")
                else:
                    try:
                        _dec = _error_log_deduper().note(
                            _error_log_key(url, e.code))
                    except Exception:
                        _dec = None
                    if _dec is None or _dec.emit_full:
                        log.warning(f"VcsApiClient: {method} {redact_url(url)} → HTTP {e.code}: "
                                    f"{redact_text(err_body)[:_LOG_BODY_MAX]}"
                                    + (f" | folded_prev_window={_dec.folded}" if _dec and _dec.folded
                                       else ""))
                    else:
                        log.debug(f"VcsApiClient: {method} {redact_url(url)} → HTTP {e.code} "
                                  f"(deduped folded={_dec.folded})")
                if _span is not None:
                    _span.set_attribute("http.status_code", e.code)
                    _span.set_attribute("vcs.result", "http_error")
                _err_payload = {"error": f"HTTP {e.code}", "status_code": e.code,
                                "detail": err_body, "error_code": _err_code}
                if _security_detail:
                    for _k in ("retryable", "action", "account", "upstream_excerpt"):
                        if _k in _security_detail:
                            _err_payload[_k] = _security_detail[_k]
                    _err_payload["message"] = _security_detail.get("message") or ""
                return _err_payload
            except Exception as e:
                log.warning(f"VcsApiClient: {method} {redact_url(url)} → {redact_text(e)}")
                if _span is not None:
                    _span.set_attribute("vcs.result", "exception")
                return {"error": str(e), "error_code": "network_error"}


def create_pr_for_repo(repo_key: str, token: str, title: str, head: str, base: str,
                        body: str = "", origin_task: str = "") -> dict:
    from src.kernel.repo_key import parse_repo_key
    provider, owner, repo = parse_repo_key(repo_key)
    client = VcsApiClient(provider=provider, token=token, owner=owner, repo=repo)
    return client.create_pr(title=title, head=head, base=base, body=body,
                            origin_task=origin_task)

def create_client(repo_key: str, token: str = "") -> "VcsApiClient":
    from src.kernel.repo_key import parse_repo_key
    provider, owner, repo = parse_repo_key(repo_key)
    if not token:
        try:
            from src.domains.mgmt.public import get_gitcode_token
            token = get_gitcode_token(repo_key=repo_key) or ""
        except Exception:
            pass
    return VcsApiClient(provider, token, owner, repo)
