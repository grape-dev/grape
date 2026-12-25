from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

SOON_DAYS = 14

STATE_NONE = "none"
STATE_OK = "ok"
STATE_SOON = "soon"
STATE_EXPIRED = "expired"
STATE_DENIED = "denied"
STATE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class CredentialExpiry:

    at: str = ""
    days_left: int | None = None
    state: str = STATE_NONE

    @classmethod
    def parse(cls, at: str, today: date | None = None) -> "CredentialExpiry":
        raw = str(at or "").strip()
        if not raw:
            return cls()
        try:
            due = datetime.strptime(raw[:10], "%Y-%m-%d").date()
        except Exception:
            return cls(at=raw, state=STATE_UNKNOWN)
        today = today or date.today()
        left = (due - today).days
        if left < 0:
            state = STATE_EXPIRED
        elif left <= SOON_DAYS:
            state = STATE_SOON
        else:
            state = STATE_OK
        return cls(at=raw, days_left=left, state=state)

    @property
    def is_alert(self) -> bool:
        return self.state in (STATE_SOON, STATE_EXPIRED)

    def as_payload(self) -> dict:
        out: dict = {"expires_at": self.at, "expires_state": self.state}
        if self.days_left is not None:
            out["expires_in_days"] = self.days_left
        return out


def repo_credential_health(expires_at: str = "", *, marked_expired: bool = False,
                           marked_denied: bool = False,
                           has_credential: bool = False) -> dict:
    out: dict = {"has_credential": bool(has_credential)}
    snap = CredentialExpiry.parse(expires_at)
    if marked_expired:
        out["state"] = STATE_EXPIRED
    elif marked_denied:
        out["state"] = STATE_DENIED
    else:
        out["state"] = snap.state
    if snap.at:
        out["expires_at"] = snap.at
    if snap.days_left is not None:
        out["expires_in_days"] = snap.days_left
    return out
