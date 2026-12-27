import json, os, threading, tempfile, re
from datetime import datetime, timezone
from src.kernel.config import WORKSPACE_DIR, log

_repo_locks: dict[str, threading.Lock] = {}
_lock_guard = threading.Lock()


def _lock_for(repo_key: str) -> threading.Lock:
    with _lock_guard:
        if repo_key not in _repo_locks:
            _repo_locks[repo_key] = threading.Lock()
        return _repo_locks[repo_key]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _extract_num(issue_id: str) -> str:
    if not issue_id:
        return ""
    m = re.search(r"(\d+)", str(issue_id))
    if not m or m.group(1) == "0":
        return ""
    return m.group(1)


def _trunc_safe(data, limit: int = 1000) -> str:
    s = json.dumps(data, ensure_ascii=False, default=str) if not isinstance(data, str) else data
    return s[:limit]


def _redact(text, tokens):
    for t in tokens or []:
        if t:
            text = text.replace(t, "[REDACTED]")
    return text


def _legacy_base_dir(repo_key: str) -> str:
    return os.path.join(WORKSPACE_DIR, repo_key, "issues")


def _legacy_no_provider_dir(repo_key: str) -> str:
    from src.kernel.repo_key import from_repo_key
    return os.path.join(WORKSPACE_DIR, from_repo_key(repo_key), "issues")


def get_event_json_path(repo_key: str, issue_num) -> str:
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), "issues", str(issue_num), "event.json")


def _resolve_event_json_path(repo_key: str, issue_num) -> str:
    new = get_event_json_path(repo_key, issue_num)
    if os.path.exists(new):
        return new
    old_no_provider = os.path.join(_legacy_no_provider_dir(repo_key), str(issue_num), "event.json")
    if os.path.exists(old_no_provider):
        return old_no_provider
    legacy = _legacy_base_dir(repo_key)
    if ":" in (repo_key or "") and os.path.isdir(legacy):
        old = os.path.join(legacy, str(issue_num), "event.json")
        if os.path.exists(old):
            return old
    return new


def _atomic_write(path: str, data: dict):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        for _attempt in range(3):
            try:
                os.replace(tmp, path)
                return
            except OSError:
                import time as _t
                _t.sleep(0.05)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def _load(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log.warning(f"Archive load failed: {path}: {e}")
        return None


def _locate_by_seq(repo_key: str, seq: int, issue_num_hint: str = "") -> tuple[str, str]:
    from src.kernel.repo_key import from_repo_key
    if issue_num_hint:
        num = _extract_num(issue_num_hint)
        if num:
            return num, _resolve_event_json_path(repo_key, num)
        return "", ""
    try:
        from src.domains.runtime import public as _rt_ev
        row = _rt_ev.event_issue_id_by_seq(repo_key, seq)
        if row and row[0]:
            num = _extract_num(str(row[0]))
            if num:
                return num, _resolve_event_json_path(repo_key, num)
    except Exception as _e:
        log.warning(f"_locate_by_seq events lookup failed: repo={repo_key} seq={seq}: {_e}")
    from src.kernel.repo_key import workspace_repo_dir
    for base in (os.path.join(workspace_repo_dir(repo_key), "issues"),
                 _legacy_no_provider_dir(repo_key),
                 _legacy_base_dir(repo_key)):
        if not os.path.isdir(base):
            continue
        for d in sorted(os.listdir(base)):
            p = os.path.join(base, d, "event.json")
            arch = _load(p)
            if arch:
                for seg in arch.get("pipeline", []):
                    if seg.get("seq") == seq:
                        return d, p
    return "", ""


def init_event_json(repo_key, seq, evt, agent_type, runtime="", skill="", tokens=None):
    issue_num = _extract_num(evt.get("issue_id", ""))
    if not issue_num:
        return
    log.debug(f"Archive init (NOTE: stopped writing event.json): repo={repo_key}, issue=#{issue_num}, seq={seq}")


def append_event_archive_log(repo_key, seq, evt_type, data, tokens=None, issue_num_hint=""):
    log.debug(f"Archive append (NOTE: stopped writing event.json): repo={repo_key}, seq={seq}, type={evt_type}")


def record_a2a_to(repo_key, issue_num, target_agent):
    log.debug(f"Archive a2a_to (NOTE: stopped writing event.json): repo={repo_key}, issue={issue_num}, target={target_agent}")


def finalize_event_archive(repo_key, seq, status, exit_code=None, duration=None,
                           output=None, tokens=None, issue_num_hint=""):
    log.debug(f"Archive finalize (NOTE: stopped writing event.json): repo={repo_key}, seq={seq}, status={status}")


def load_event_json(repo_key, issue_num) -> dict | None:
    return _load(_resolve_event_json_path(repo_key, issue_num))


def build_issue_context(repo_key, issue_num, max_chars=4000) -> str:
    lines = [f"## Issue #{issue_num} 档案摘要"]
    gathered = False
    try:
        from src.domains.runtime.routes.issues import (_group_events_by_issue,
                                                      _issue_group_events)
        rk = repo_key or ""
        keys = [rk]
        if ":" in rk:
            from src.kernel.repo_key import repo_key_candidates
            for _alt in repo_key_candidates(rk):
                if _alt != rk:
                    keys.append(_alt)
                    break
        gmap = _group_events_by_issue(keys)
        if getattr(gmap, "read_failed", False):
            log.warning(f"event_archive: events 聚合读失败 repo={rk} #{issue_num}，显式降级到 archive 档案")
        events = _issue_group_events(gmap, keys, issue_num)
        if events:
            for ev in events:
                agent = ev.get("agent_type", "?")
                st = ev.get("status", "")
                icon = {"completed": "✓", "running": "▶", "failed": "✗", "pending": "○"}.get(st, "?")
                _o = ev.get("output") or {}
                concl = _o.get("conclusion", "") if isinstance(_o, dict) else ev.get("summary", "")
                arts = ", ".join(_o.get("artifacts", [])) if isinstance(_o, dict) else ""
                nxt = _o.get("next_step", "") if isinstance(_o, dict) else ""
                lines.append(f"- [{icon}] {agent}: {concl}{(' | 产出: ' + arts) if arts else ''}{(' | 下一步: ' + nxt) if nxt else ''}")
            if events:
                _last = events[-1].get("summary", "")
                if _last:
                    lines.append(f"Summary: {_last}")
                gathered = True
    except Exception:
        gathered = False
    if gathered:
        return "\n".join(lines)[:max_chars]
    arch = load_event_json(repo_key, str(issue_num).lstrip("#"))
    if not arch:
        return ""
    lines = [f"## Issue #{issue_num} 档案摘要"]
    if arch.get("summary"):
        lines.append(f"Summary: {arch['summary']}")
    for seg in arch.get("pipeline", []):
        agent = seg.get("agent", "?")
        st = seg.get("status", "")
        icon = {"completed": "✓", "running": "▶", "failed": "✗", "pending": "○"}.get(st, "?")
        concl = seg.get("output", {}).get("conclusion", "")
        arts = ", ".join(seg.get("output", {}).get("artifacts", []))
        nxt = seg.get("output", {}).get("next_step", "")
        lines.append(f"- [{icon}] {agent}: {concl}{(' | 产出: ' + arts) if arts else ''}{(' | 下一步: ' + nxt) if nxt else ''}")
    return "\n".join(lines)[:max_chars]
