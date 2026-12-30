from urllib.parse import urlsplit
import re


def skill_upload_url_display(url: str) -> str:
    raw = str(url or "").strip()
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname or ""
        if host:
            port = f":{parsed.port}" if parsed.port else ""
            scheme = f"{parsed.scheme}://" if parsed.scheme else ""
            return f"{scheme}{host}{port}{parsed.path or ''}"
    except Exception:
        pass
    return "<url>"


def sanitize_skill_upload_error(url: str, exit_code, output, limit: int = 200) -> str:
    raw = str(output or "")
    if url:
        raw = raw.replace(str(url), skill_upload_url_display(url))
    raw = re.sub(r"(?i)(https?://[^\s?#]+)\?[^\s]*", r"\1", raw)
    raw = re.sub(
        r"(?i)\b(token|signature|sig|access_key|secret_key|x-amz-[a-z-]+)"
        r"(\s*[=:]\s*)(?!\*\*\*)[^\s,;&\"'<>]+",
        r"\1\2***", raw)
    try:
        from src.domains.runtime.engine.payload_guard import redact
        raw = redact(raw)
    except Exception:
        pass
    detail = raw.strip()[:limit]
    return f"url={skill_upload_url_display(url)} (exit={exit_code}): {detail}"


def skill_upload_shell_command(*, obs_url: str, tmp_zip: str, skill_dir: str) -> str:
    import shlex as _shlex
    qurl = _shlex.quote(obs_url)
    qtmp = _shlex.quote(tmp_zip)
    qdir = _shlex.quote(skill_dir)
    return (
        f"rm -f {qtmp}; "
        f"curl -fsSL -w '\\nhttp_code=%{{http_code}}' --max-time 60 {qurl} -o {qtmp} 2>&1; "
        f"rc=$?; echo \"curl_rc=$rc\"; "
        f"if [ $rc -ne 0 ]; then rm -f {qtmp}; exit $rc; fi; "
        f"if [ ! -s {qtmp} ]; then echo 'empty_archive'; rm -f {qtmp}; exit 4; fi; "
        f"if ! head -c2 {qtmp} | grep -q PK; then echo 'not_a_zip'; rm -f {qtmp}; exit 3; fi; "
        f"mkdir -p {qdir}; "
        f"unzip -q {qtmp} -d {qdir}; urc=$?; rm -f {qtmp}; exit $urc"
    )
