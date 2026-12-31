from src.domains.runtime.agents.common.skill_obs import (
    SKILL_OBS_ERROR_TEXT_LIMIT,
    obs_url_display,
    sanitize_obs_error_text,
)


def sanitize_skill_upload_error(url: str, exit_code, output,
                                limit: int = SKILL_OBS_ERROR_TEXT_LIMIT) -> str:
    detail = sanitize_obs_error_text(output, url, limit=limit)
    return f"url={obs_url_display(url)} (exit={exit_code}): {detail}"


def skill_upload_shell_command(*, obs_url: str, tmp_zip: str, skill_dir: str) -> str:
    import shlex as _shlex
    qurl = _shlex.quote(obs_url)
    qtmp = _shlex.quote(tmp_zip)
    qdir = _shlex.quote(skill_dir)
    _tmp_dir = f"{(skill_dir or '').rstrip('/')}.grape-upload-tmp"
    qtmdir = _shlex.quote(_tmp_dir)
    unsafe_entries = (
        f"if unzip -Z1 {qtmp} | grep -Eq '(^/|\\.\\.)'; "
        f"then echo 'unsafe_zip_path'; rm -f {qtmp}; exit 6; fi; "
    )
    return (
        f"rm -f {qtmp}; rm -rf {qtmdir}; "
        f"curl -fsSL -w '\\nhttp_code=%{{http_code}}' --max-time 60 {qurl} -o {qtmp} 2>&1; "
        f"rc=$?; echo \"curl_rc=$rc\"; "
        f"if [ $rc -ne 0 ]; then rm -f {qtmp}; exit $rc; fi; "
        f"if [ ! -s {qtmp} ]; then echo 'empty_archive'; rm -f {qtmp}; exit 4; fi; "
        f"if ! head -c2 {qtmp} | grep -q PK; then echo 'not_a_zip'; rm -f {qtmp}; exit 3; fi; "
        f"if ! unzip -Z1 {qtmp} >/dev/null 2>&1; then echo 'invalid_zip'; rm -f {qtmp}; exit 5; fi; "
        + unsafe_entries +
        f"mkdir -p {qtmdir}; "
        f"unzip -q {qtmp} -d {qtmdir}; urc=$?; rm -f {qtmp}; "
        f"if [ $urc -ne 0 ]; then echo 'unzip_failed'; rm -rf {qtmdir}; exit $urc; fi; "
        f"rm -rf {qdir}; mv {qtmdir} {qdir} || {{ rm -rf {qtmdir}; exit 7; }}"
    )