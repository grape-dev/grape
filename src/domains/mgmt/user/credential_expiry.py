"""凭据有效期值对象（PAT 到期语义的唯一判定处）。

为什么独立成域对象：到期状态（ok / soon / expired / unknown）**同时**被三处消费——
凭据绑定（落库 expires_at）、设置页状态投影（红字提示）、以及将来任务前置检查
（过期就别派发）。三处各写一份 `(date - today).days` 必然漂移（阈值不一致、时区不一致、
解析失败处理不一致），所以在这里定义一次。

不变式：
- 空 expires_at → state="none"（平台没给信息，不猜测、不显示）；
- 解析失败 → state="unknown"（有值但读不懂，界面不显示天数）；
- days_left < 0 → expired；0..SOON_DAYS → soon；其余 ok。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

#: PAT「即将过期」提前量（天）。来源=业务口径，不是一个测量值：
#: 迭代节奏为两周一次，14 天 = 正好覆盖一个轮换窗口，用户看到提醒后能在
#: 下一次迭代开始前完成令牌轮换而不中断流水线；对 90 天有效期的 PAT，
#: 提醒落在剩余 ~15.6% 处（噪声与提前量的折中）。口径登记见
#: docs/issue-3580/measurements.md「常量来源 · PAT 提醒提前量」。
SOON_DAYS = 14

STATE_NONE = "none"
STATE_OK = "ok"
STATE_SOON = "soon"
STATE_EXPIRED = "expired"
STATE_DENIED = "denied"
STATE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class CredentialExpiry:
    """一个凭据的到期快照。构造请走 `parse()`，保证三个字段自洽。"""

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
        except Exception:  # noqa: BLE001 - 平台可能给 ISO 时间戳/异常值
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
        """界面是否需要用醒目样式（过期 / 即将过期）。"""
        return self.state in (STATE_SOON, STATE_EXPIRED)

    def as_payload(self) -> dict:
        """设置页投影（前端直接吃这三个键，不再自己算天数）。"""
        out: dict = {"expires_at": self.at, "expires_state": self.state}
        if self.days_left is not None:
            out["expires_in_days"] = self.days_left
        return out


def repo_credential_health(expires_at: str = "", *, marked_expired: bool = False,
                           marked_denied: bool = False,
                           has_credential: bool = False) -> dict:
    """仓库维度凭据健康状态（Issue #4411；到期判定的唯一处仍是本模块）。

    为什么在值对象旁而不是路由里：控制台仓库设置页、将来的任务前置检查都要读
    「这个仓库的凭据还行吗」——各写一份 `state` 推导必然与 `CredentialExpiry`
    漂移。这里只做**投影**，判定继续用 `CredentialExpiry.parse()`。

    状态口径（与设置页 `<p>_pat` 同词汇，前端零学习成本）：
    - `marked_expired=True`（仓库行 `bot_token_status='expired'`，上游确实拒绝过）
      → `expired`，优先级最高（这是实证失效，不是推算）；
    - 有到期时间 → `ok / soon / expired / unknown`（`CredentialExpiry` 语义）；
    - 有凭据但平台不给到期信息（GitHub PAT 即如此）→ `none`：**不猜测 ok**；
    - 没有仓库凭据 → `none` + `has_credential=False`（调用方据此区分「没配」与「无到期信息」）。
    """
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
