#!/usr/bin/env python3
import argparse
import getpass
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.domains.mgmt.admin import db as admin_db
from src.domains.mgmt.auth import audit as auth_audit
from src.domains.mgmt.auth import grape_account_db
from src.domains.mgmt.auth import password as auth_password
from src.domains.mgmt.auth.identity_email import ProviderEmailPolicy


class RecoveryError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _audit(event_type: str, user_id: str, detail: dict) -> None:
    payload = dict(detail)
    payload["channel"] = "local_recovery"
    auth_audit.log_audit(
        event_type,
        user_id=user_id,
        operator_id="local_recovery",
        operator_type="local_recovery",
        detail=payload,
    )


def _invalidate_user_cache(user_id: str) -> None:
    from src.api.deps import invalidate_user_cache

    invalidate_user_cache(user_id)


def reset_admin_password(username: str, new_password: str, *, confirm: bool = False) -> dict:
    if not confirm:
        raise RecoveryError("CONFIRM_REQUIRED", "需要 --yes 显式确认本地恢复操作")
    admin = admin_db.get_admin_by_username(username)
    if not admin:
        raise RecoveryError("ACCOUNT_NOT_FOUND", "管理员账号不存在")
    err = auth_password.check_password_strength(new_password, username=admin["username"])
    if err:
        raise RecoveryError("PASSWORD_WEAK", err)
    if not admin_db.update_admin_password(admin["id"], new_password):
        raise RecoveryError("PASSWORD_UPDATE_FAILED", "管理员密码更新失败")
    admin_db.increment_admin_token_version(admin["id"])
    _audit("admin_password_reset", str(admin["id"]), {"target": admin["username"]})
    return {"admin_id": admin["id"], "username": admin["username"]}


def reset_user_password(identifier: str, new_password: str, *, confirm: bool = False) -> dict:
    if not confirm:
        raise RecoveryError("CONFIRM_REQUIRED", "需要 --yes 显式确认本地恢复操作")
    account = grape_account_db.get_grape_account_by_identifier(identifier)
    if not account:
        raise RecoveryError("ACCOUNT_NOT_FOUND", "账号不存在")
    err = auth_password.check_password_strength(
        new_password, username=account["username"], email=account.get("email") or ""
    )
    if err:
        raise RecoveryError("PASSWORD_WEAK", err)
    if not grape_account_db.update_password(account["id"], new_password):
        raise RecoveryError("PASSWORD_UPDATE_FAILED", "密码更新失败")
    grape_account_db.increment_token_version(account["id"])
    _invalidate_user_cache(account["id"])
    _audit("password_reset", str(account["id"]), {"target": account["username"]})
    return {"user_id": account["id"], "username": account["username"]}


def bind_user_email(identifier: str, new_email: str, *, confirm: bool = False) -> dict:
    if not confirm:
        raise RecoveryError("CONFIRM_REQUIRED", "需要 --yes 显式确认本地恢复操作")
    email = (new_email or "").strip().lower()
    if not ProviderEmailPolicy.is_deliverable(email):
        raise RecoveryError("EMAIL_UNDELIVERABLE", "邮箱不可接收邮件或属于第三方隐私地址")
    account = grape_account_db.get_grape_account_by_identifier(identifier)
    if not account:
        raise RecoveryError("ACCOUNT_NOT_FOUND", "账号不存在")
    old_email = (account.get("email") or "").strip().lower()
    if old_email == email:
        raise RecoveryError("EMAIL_SAME", "新邮箱与当前邮箱相同")
    if grape_account_db.is_email_registered(email):
        raise RecoveryError("EMAIL_TAKEN", "该邮箱已被占用")
    result = grape_account_db.update_email(account["id"], email)
    if result == "conflict":
        raise RecoveryError("EMAIL_TAKEN", "该邮箱已被占用")
    if not result:
        raise RecoveryError("EMAIL_UPDATE_FAILED", "邮箱绑定失败")
    grape_account_db.increment_token_version(account["id"])
    _invalidate_user_cache(account["id"])
    _audit("email_change", str(account["id"]), {
        "old_email": auth_audit.mask_email(old_email),
        "new_email": auth_audit.mask_email(email),
    })
    return {
        "user_id": account["id"],
        "username": account["username"],
        "email": auth_audit.mask_email(email),
    }


def diagnose_account(identifier: str) -> dict:
    account = grape_account_db.get_grape_account_by_identifier(identifier)
    if not account:
        raise RecoveryError("ACCOUNT_NOT_FOUND", "账号不存在")
    deliverable = ProviderEmailPolicy.is_deliverable(account.get("email"))
    has_pwd = bool(account.get("password_hash"))
    hint = "正常：可用邮箱找回密码"
    if not deliverable and has_pwd:
        hint = "高风险：无有效邮箱且已设密码，忘记密码时无法自助恢复，可用本脚本 bind-email / reset-password"
    elif not deliverable and not has_pwd:
        hint = "无有效邮箱且无密码：仅可通过已绑定第三方登录，建议先 bind-email 再设置密码"
    return {
        "username": account["username"],
        "email_deliverable": deliverable,
        "has_password": has_pwd,
        "hint": hint,
    }


def _read_password(args) -> str:
    if args.password is not None:
        return args.password
    if args.password_stdin:
        return sys.stdin.read().rstrip("\r\n")
    if sys.stdin.isatty():
        return getpass.getpass("New password: ")
    raise RecoveryError("PASSWORD_REQUIRED", "请通过 --password 或 --password-stdin 提供新密码")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grape_account_recovery",
        description="Local-only account recovery for self-hosted deployments",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    rp = sub.add_parser("reset-password", help="Reset admin or user password locally")
    target = rp.add_mutually_exclusive_group(required=True)
    target.add_argument("--admin", help="Admin username")
    target.add_argument("--user", help="User username or email")
    pwd = rp.add_mutually_exclusive_group()
    pwd.add_argument("--password", help="New password (prefer --password-stdin)")
    pwd.add_argument("--password-stdin", action="store_true", help="Read new password from stdin")
    rp.add_argument("--yes", action="store_true", help="Confirm the operation")

    be = sub.add_parser("bind-email", help="Bind a deliverable email locally")
    be.add_argument("--user", required=True, help="User username or email")
    be.add_argument("--email", required=True, help="New deliverable email")
    be.add_argument("--yes", action="store_true", help="Confirm the operation")

    dg = sub.add_parser("diagnose", help="Inspect recovery readiness of an account")
    dg.add_argument("--user", required=True, help="User username or email")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "reset-password":
            new_password = _read_password(args)
            result = (reset_admin_password(args.admin, new_password, confirm=args.yes)
                      if args.admin else reset_user_password(args.user, new_password, confirm=args.yes))
        elif args.command == "bind-email":
            result = bind_user_email(args.user, args.email, confirm=args.yes)
        else:
            result = diagnose_account(args.user)
    except RecoveryError as exc:
        print(f"ERROR [{exc.code}] {exc.message}", file=sys.stderr)
        return 2 if exc.code == "CONFIRM_REQUIRED" else 1
    print(result.get("hint") or result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
