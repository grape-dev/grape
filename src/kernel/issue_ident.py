
import re

_IDENT_RE = re.compile(r"[A-Z][A-Z0-9]*")

MAX_IDENT_LEN = 32

PR_SUBSCRIPTION_PREFIX = "#pr_"

STRING_IDENT_PROVIDERS = ("gitee",)

SYNTHETIC_CARD_PREFIX = "autopilot-"

PSEUDO_IDENT_PREFIXES = ("pr_", "pr-", "pr:")

SYNTHETIC_CARD_STAGE = "synthetic/pr"
DEFAULT_CARD_STAGE = "vod"


def _card_ident_text(value, ident=None) -> str:
    raw = ident if ident is not None else value
    return str(raw if raw is not None else "").strip().lstrip("#").strip()


def is_synthetic_card_ident(value, ident=None) -> bool:
    text = _card_ident_text(value, ident)
    if text in ("", "0"):
        return True
    return text.lower().startswith(PSEUDO_IDENT_PREFIXES)


def synthetic_card_kind(value, ident=None) -> str:
    text = _card_ident_text(value, ident).lower()
    if text.startswith(PSEUDO_IDENT_PREFIXES):
        return "pr_subscription"
    if text in ("", "0"):
        return "assignee_subscription"
    return ""


def synthetic_card_ref(value, card_id=None) -> str:
    if not is_synthetic_card_ident(value):
        return ""
    kind = synthetic_card_kind(value) or "synthetic"
    cid = str(card_id if card_id is not None else "").strip()
    return f"synthetic:{kind}:{cid}" if cid else f"synthetic:{kind}"


def card_stage_for_new_issue(value, current_stage: str = "") -> str:
    if is_synthetic_card_ident(value):
        return SYNTHETIC_CARD_STAGE
    current = str(current_stage or "").strip()
    return current or DEFAULT_CARD_STAGE

AUTOPILOT_EVENT_SEQ_BASE = 900_000_000

_AUTOPILOT_ISSUE_REF_RE = re.compile(re.escape(SYNTHETIC_CARD_PREFIX) + r"[a-z]+")


def is_autopilot_event_seq(value) -> bool:
    try:
        return int(value or 0) >= AUTOPILOT_EVENT_SEQ_BASE
    except (TypeError, ValueError):
        return False


def _event_seq_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _seq_domain_of(seq: int) -> str:
    if is_autopilot_event_seq(seq):
        return "autopilot"
    return "live" if seq > 0 else "none"


def event_seq_domain(value) -> str:
    return _seq_domain_of(_event_seq_int(value))


def event_seq_domain_fields(value) -> dict:
    seq = _event_seq_int(value)
    return {"seq_domain": _seq_domain_of(seq), "no_seq_mapping": seq == 0}


def is_autopilot_issue_ref(value) -> bool:
    if value is None:
        return False
    t = str(value).strip().lstrip("#").strip()
    return bool(_AUTOPILOT_ISSUE_REF_RE.fullmatch(t))


def autopilot_task_id_from_issue_ref(value) -> int:
    if not is_autopilot_issue_ref(value):
        return 0
    t = str(value).strip().lstrip("#").strip()[len(SYNTHETIC_CARD_PREFIX):]
    n = 0
    for ch in t:
        n = n * 26 + (ord(ch) - ord("a") + 1)
    return n

_CARD_IDENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]*")


def normalize_issue_ident(value) -> str:
    if value is None:
        return ""
    t = str(value).strip().lstrip("#").strip()
    if not t or len(t) > MAX_IDENT_LEN:
        return ""
    if t.isdigit():
        return t
    if _IDENT_RE.fullmatch(t):
        return t
    return ""


def owner_scope_key(value) -> str:
    if value is None:
        return ""
    text = str(value).strip().lstrip("#").strip()
    if not text:
        return ""
    if text.lower().startswith(PSEUDO_IDENT_PREFIXES):
        return text
    return normalize_issue_ident(value)


def is_native_issue_ident(value) -> bool:
    return normalize_issue_ident(value) != ""


def native_issue_number(value):
    norm = normalize_issue_ident(value)
    if not norm:
        return "" if value is None else str(value)
    return int(norm) if norm.isdigit() else norm


def is_actionable_issue_number(value) -> bool:
    norm = normalize_issue_ident(value)
    if not norm:
        return False
    return norm != "0"


def deliverable_comment_ident(value, provider: str = "") -> str:
    norm = normalize_issue_ident(value)
    if not norm or norm == "0":
        return ""
    if norm.isdigit():
        return norm
    if (provider or "").strip().lower() in STRING_IDENT_PROVIDERS:
        return norm
    return ""


def normalize_card_ident(value) -> str:
    if value is None:
        return ""
    t = str(value).strip().lstrip("#").strip()
    if not t or len(t) > MAX_IDENT_LEN:
        return ""
    low = t.lower()
    if low.startswith(PSEUDO_IDENT_PREFIXES):
        return ""
    if t.isdigit():
        return t
    if not _CARD_IDENT_RE.fullmatch(t):
        return ""
    if low.startswith(SYNTHETIC_CARD_PREFIX) or _IDENT_RE.fullmatch(t):
        return t
    return ""


def card_ident_number(value):
    norm = normalize_card_ident(value)
    if not norm:
        return None
    return int(norm) if norm.isdigit() else norm


def is_valid_issue_number_input(value) -> bool:
    if value is None:
        return False
    s = str(value)
    if not s or s != s.strip() or "#" in s:
        return False
    if any(ch.isspace() for ch in s):
        return False
    return is_native_issue_ident(s)




def canonical_issue_ref(value) -> str:
    if value is None:
        return ""
    t = str(value).strip().lstrip("#").strip()
    if not t:
        return ""
    return f"#{t}"


def is_pr_subscription_ref(value) -> bool:
    return canonical_issue_ref(value).startswith(PR_SUBSCRIPTION_PREFIX)


def issue_id_candidates(value) -> list[str]:
    ref = canonical_issue_ref(value)
    if not ref:
        return []
    if is_pr_subscription_ref(ref):
        return [ref]
    return [ref, ref[1:]]


def issue_number_of(value) -> str:
    ref = canonical_issue_ref(value)
    if not ref or is_pr_subscription_ref(ref):
        return ""
    m = re.search(r"(\d+)", ref)
    if m:
        return m.group(1)
    return normalize_issue_ident(ref)
