
from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol

from src.domains.mgmt.auth import verification as verification_service
from src.domains.mgmt.auth import grape_account_db
from src.domains.mgmt.auth.identity_email import ProviderEmailPolicy

log = logging.getLogger(__name__)



class EmailFactor(str, Enum):

    PASSWORD = "password"
    OLD_EMAIL_CODE = "old_email_code"
    NONE = "none"


@dataclass(frozen=True)
class LimitPolicy:

    scene: str = "change_email"
    confirm_scene: str = "change_email_confirm"
    hourly_cap: int = 5
    hourly_window_seconds: int = 3600

    def key(self, user_id: str) -> str:
        return f"user:{user_id}"


@dataclass(frozen=True)
class EmailChangeRequest:
    user_id: str
    new_email: str
    ip: str = ""


@dataclass(frozen=True)
class EmailChangeCommand:
    user_id: str
    new_email: str
    code: str
    ip: str = ""
    password: str = ""
    old_email_code: str = ""


@dataclass(frozen=True)
class EmailChangeResult:
    message: str
    require_factor: EmailFactor = EmailFactor.NONE
    old_email: str = ""


class EmailChangeError(Exception):

    def __init__(self, status: int, error_code: str, message: str,
                 require_factor: EmailFactor | None = None, retry_after: int = 0) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.message = message
        self.require_factor = require_factor
        self.retry_after = int(retry_after or 0)



class AccountPort(Protocol):

    def get(self, user_id: str) -> dict | None: ...

    def update_email(self, user_id: str, new_email: str) -> bool | str: ...

    def is_email_registered(self, email: str) -> bool: ...


class VerificationPort(Protocol):

    def send_code(self, email: str, scene: str, ip: str = "",
                  rate_limit_key: str = "", target: str = "") -> dict: ...

    def verify_code(self, key: str, scene: str, code: str, target: str = "",
                    consume: bool = True) -> dict: ...

    def count_sends(self, key: str, scene: str, window_seconds: int = 600) -> int: ...

    def check_rate_limit(self, rl_key: str, scene: str, ip: str = "") -> dict: ...


class NotificationPort(Protocol):

    def send(self, to: str, subject: str, body: str) -> bool: ...

    def notify_user(self, user_id: str, subject: str, body: str) -> bool: ...


class _GrapeAccountAdapter:

    def get(self, user_id: str) -> dict | None:
        return grape_account_db.get_grape_account_by_id(user_id)

    def update_email(self, user_id: str, new_email: str) -> bool | str:
        return grape_account_db.update_email(user_id, new_email)

    def is_email_registered(self, email: str) -> bool:
        return grape_account_db.is_email_registered(email)


class _VerificationAdapter:

    def send_code(self, email: str, scene: str, ip: str = "",
                  rate_limit_key: str = "", target: str = "") -> dict:
        return verification_service.send_code(email, scene, ip,
                                              rate_limit_key=rate_limit_key,
                                              target=target)

    def verify_code(self, key: str, scene: str, code: str, target: str = "",
                    consume: bool = True) -> dict:
        return verification_service.verify_code(key, scene, code, target=target,
                                                consume=consume)

    def count_sends(self, key: str, scene: str, window_seconds: int = 600) -> int:
        return verification_service.count_sends(key, scene, window_seconds)

    def check_rate_limit(self, rl_key: str, scene: str, ip: str = "") -> dict:
        return verification_service.check_rate_limit(rl_key, scene, ip)


class _EmailNotificationAdapter:

    def send(self, to: str, subject: str, body: str) -> bool:
        try:
            from src.domains.mgmt.auth.email_service import get_email_service

            return bool(get_email_service().send_notification(to, subject, body))
        except Exception as exc:
            log.warning(f"email_change notification failed (to={_mask(to)}): {exc}")
            return False

    def notify_user(self, user_id: str, subject: str, body: str) -> bool:
        try:
            from src.domains.runtime import public as runtime_public

            ok = runtime_public.schedule_notify(str(user_id or ""), "email_change",
                                                f"{subject}：{body}")
            if not ok:
                log.warning(f"email_change in-app notify enqueued nothing (user={user_id})")
            return bool(ok)
        except Exception as exc:
            log.warning(f"email_change in-app notify failed (user={user_id}): {exc}")
            return False



class EmailChangePolicy:

    @staticmethod
    def is_deliverable(account: dict | None) -> bool:
        return ProviderEmailPolicy.is_deliverable((account or {}).get("email"))

    @classmethod
    def required_factor(cls, account: dict | None) -> EmailFactor:
        if (account or {}).get("password_hash"):
            return EmailFactor.PASSWORD
        if cls.is_deliverable(account):
            return EmailFactor.OLD_EMAIL_CODE
        return EmailFactor.NONE



class EmailChangeService:

    def __init__(self, accounts: AccountPort | None = None,
                 verification: VerificationPort | None = None,
                 notifier: NotificationPort | None = None,
                 policy: LimitPolicy | None = None) -> None:
        self._accounts = accounts or _GrapeAccountAdapter()
        self._verification = verification or _VerificationAdapter()
        self._notifier = notifier or _EmailNotificationAdapter()
        self._policy = policy or LimitPolicy()

    def request_code(self, req: EmailChangeRequest) -> EmailChangeResult:
        new_email = (req.new_email or "").strip().lower()
        if not ProviderEmailPolicy.is_valid(new_email):
            raise EmailChangeError(400, "EMAIL_FORMAT", "邮箱格式不正确")
        if not ProviderEmailPolicy.is_deliverable(new_email):
            raise EmailChangeError(400, "EMAIL_UNDELIVERABLE", "该邮箱不可接收邮件，请使用常用邮箱")

        account = self._accounts.get(req.user_id)
        old_email = ((account or {}).get("email") or "").strip().lower()
        if old_email and new_email == old_email:
            raise EmailChangeError(400, "EMAIL_SAME", "新邮箱与当前邮箱相同")
        if self._accounts.is_email_registered(new_email):
            raise EmailChangeError(400, "EMAIL_TAKEN", "该邮箱已被占用")

        key = self._policy.key(req.user_id)
        if self._verification.count_sends(key, self._policy.scene,
                                          self._policy.hourly_window_seconds) >= self._policy.hourly_cap:
            raise EmailChangeError(429, "CHANGE_EMAIL_TOO_OFTEN",
                                   f"换绑过于频繁，请 {self._policy.hourly_window_seconds // 60} 分钟后再试")

        target_rl = self._verification.check_rate_limit(new_email, self._policy.scene, req.ip)
        if not target_rl.get("ok"):
            raise EmailChangeError(429, target_rl.get("error_code") or "CHANGE_EMAIL_TARGET_LIMITED",
                                   target_rl.get("message") or "该邮箱请求过于频繁，请稍后再试",
                                   retry_after=target_rl.get("retry_after") or 0)

        factor = EmailChangePolicy.required_factor(account)

        sent = self._verification.send_code(new_email, self._policy.scene, req.ip,
                                            rate_limit_key=key, target=new_email)
        if not sent.get("ok"):
            _status = verification_service.send_failure_status(sent)
            log.warning("email_change send-code failed: scene=%s reason=%s error_code=%s",
                        self._policy.scene, verification_service.send_failure_reason(sent),
                        sent.get("error_code") or "CODE_SEND_FAILED")
            raise EmailChangeError(_status, sent.get("error_code") or "CODE_SEND_FAILED",
                                   sent.get("message") or "验证码发送失败",
                                   retry_after=verification_service.send_failure_retry_after(sent))

        if factor is EmailFactor.OLD_EMAIL_CODE:
            confirm = self._verification.send_code(old_email, self._policy.confirm_scene, req.ip,
                                                   rate_limit_key=key, target=old_email)
            if not confirm.get("ok"):
                _status = verification_service.send_failure_status(confirm)
                log.warning("email_change old-email send-code failed: scene=%s reason=%s error_code=%s",
                            self._policy.confirm_scene,
                            verification_service.send_failure_reason(confirm),
                            confirm.get("error_code") or "CODE_SEND_FAILED")
                raise EmailChangeError(_status, confirm.get("error_code") or "CODE_SEND_FAILED",
                                       "原邮箱确认码发送失败，请稍后重试",
                                       retry_after=verification_service.send_failure_retry_after(confirm))
        return EmailChangeResult("验证码已发送", factor)

    def commit(self, cmd: EmailChangeCommand) -> EmailChangeResult:
        new_email = (cmd.new_email or "").strip().lower()
        if not ProviderEmailPolicy.is_valid(new_email):
            raise EmailChangeError(400, "EMAIL_FORMAT", "邮箱格式不正确")
        if not ProviderEmailPolicy.is_deliverable(new_email):
            raise EmailChangeError(400, "EMAIL_UNDELIVERABLE", "该邮箱不可接收邮件，请使用常用邮箱")

        account = self._accounts.get(cmd.user_id)
        if not account:
            raise EmailChangeError(404, "ACCOUNT_NOT_FOUND", "账号不存在")
        old_email = (account.get("email") or "").strip().lower()
        if old_email and new_email == old_email:
            raise EmailChangeError(400, "EMAIL_SAME", "新邮箱与当前邮箱相同")

        key = self._policy.key(cmd.user_id)

        probe = self._verification.verify_code(key, self._policy.scene, cmd.code,
                                               target=new_email, consume=False)
        if not probe.get("ok"):
            raise EmailChangeError(400, probe.get("error_code") or "CODE_INVALID",
                                   probe.get("message") or "验证码无效或已过期")

        factor = EmailChangePolicy.required_factor(account)
        self._require_second_factor(cmd, account, factor, key, old_email)

        verified = self._verification.verify_code(key, self._policy.scene, cmd.code,
                                                  target=new_email, consume=True)
        if not verified.get("ok"):
            raise EmailChangeError(400, verified.get("error_code") or "CODE_INVALID",
                                   verified.get("message") or "验证码无效或已过期")

        result = self._accounts.update_email(cmd.user_id, new_email)
        if result == "conflict":
            self._notify_failure(cmd.user_id, old_email, new_email)
            raise EmailChangeError(409, "EMAIL_TAKEN", "该邮箱已被占用")
        if not result:
            self._notify_failure(cmd.user_id, old_email, new_email)
            raise EmailChangeError(500, "EMAIL_UPDATE_FAILED", "邮箱更新失败")

        self._notify_success(cmd.user_id, old_email, new_email, factor)
        return EmailChangeResult("邮箱变更成功", factor, old_email=old_email)

    def _require_second_factor(self, cmd: EmailChangeCommand, account: dict,
                               factor: EmailFactor, key: str, old_email: str) -> None:
        if factor is EmailFactor.PASSWORD:
            if not cmd.password:
                raise EmailChangeError(400, "NEED_SECOND_FACTOR", "请输入当前密码",
                                       require_factor=factor)
            from src.domains.mgmt.auth import password as auth_password
            from src.domains.mgmt.auth import login_throttle

            throttle_key = f"change_email_pwd:{cmd.user_id}"
            gate = login_throttle.check_throttle(throttle_key, cmd.ip or "")
            if not gate.get("allowed", True):
                raise EmailChangeError(429, gate.get("error_code") or "TOO_MANY_ATTEMPTS",
                                       gate.get("message") or "尝试过于频繁，请稍后再试")
            if not auth_password.verify_password(cmd.password, str(account.get("password_hash") or "")):
                login_throttle.record_failure(throttle_key, cmd.ip or "")
                raise EmailChangeError(400, "PASSWORD_INVALID", "当前密码不正确")
            login_throttle.clear_failures(throttle_key, cmd.ip or "")
        elif factor is EmailFactor.OLD_EMAIL_CODE:
            if not cmd.old_email_code:
                raise EmailChangeError(400, "NEED_SECOND_FACTOR", "请输入原邮箱验证码",
                                       require_factor=factor)
            confirm = self._verification.verify_code(key, self._policy.confirm_scene,
                                                     cmd.old_email_code, target=old_email)
            if not confirm.get("ok"):
                raise EmailChangeError(400, confirm.get("error_code") or "CODE_INVALID",
                                       "原邮箱验证码无效或已过期")
        else:
            try:
                from src.domains.mgmt.auth import audit as _audit

                _audit.log_audit("email_change_no_secondary_factor", user_id=cmd.user_id,
                                 ip=cmd.ip or "",
                                 detail={"account_id": cmd.user_id,
                                         "old_email": _audit.mask_email(old_email or ""),
                                         "new_email": _audit.mask_email(str(cmd.new_email or ""))})
            except Exception as _e:
                log.warning(f"email_change_no_secondary_factor audit failed: {_e}")

    def _notify_success(self, user_id: str, old_email: str, new_email: str,
                        factor: EmailFactor) -> None:
        if old_email and ProviderEmailPolicy.is_deliverable(old_email):
            self._notifier.send(old_email, "邮箱已变更",
                                "您的 Grape 账号邮箱已被更换。若非本人操作，请联系管理员。")
        else:
            self._notifier.notify_user(user_id, "邮箱已变更",
                                       "您的账号邮箱已被更换。若非本人操作，请立即联系管理员。")
        self._notifier.send(new_email, "邮箱绑定成功",
                            "该地址已绑定为您的 Grape 账号邮箱，后续验证码将发送到此地址。")

    def _notify_failure(self, user_id: str, old_email: str, new_email: str) -> None:
        if old_email and ProviderEmailPolicy.is_deliverable(old_email):
            self._notifier.send(old_email, "邮箱变更失败",
                                "有人尝试变更您的 Grape 账号邮箱但未成功。若非本人操作，建议立即修改密码。")
        else:
            self._notifier.notify_user(user_id, "邮箱变更失败",
                                       "有人尝试变更您的账号邮箱但未成功。若非本人操作，请立即修改密码。")


def _mask(email: str) -> str:
    try:
        local, _, domain = (email or "").partition("@")
        return f"{local[:1]}***@{domain}"
    except Exception:
        return "***"