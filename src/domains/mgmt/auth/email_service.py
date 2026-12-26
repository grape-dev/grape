import json
import os
import smtplib
import ssl as ssl_module
from email.mime.text import MIMEText
from email.utils import formatdate

from src.kernel.config import log, CONFIG_DIR


def is_production_env() -> bool:
    from src.kernel.security_config import is_production
    return is_production()



_EMAIL_CONFIG_PATH = os.path.join(CONFIG_DIR, "email.json")
_email_config_cache = None
_email_config_mtime = 0.0


def _load_email_config() -> dict:
    global _email_config_cache, _email_config_mtime
    try:
        current_mtime = os.path.getmtime(_EMAIL_CONFIG_PATH) if os.path.exists(_EMAIL_CONFIG_PATH) else 0
    except Exception:
        current_mtime = 0
    if _email_config_cache is not None and current_mtime == _email_config_mtime:
        return _email_config_cache
    try:
        if os.path.exists(_EMAIL_CONFIG_PATH):
            with open(_EMAIL_CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f)
            _email_config_cache = data if isinstance(data, dict) else {}
        else:
            _email_config_cache = {}
    except Exception:
        _email_config_cache = {}
    _email_config_mtime = current_mtime
    return _email_config_cache


def _cfg(key: str, default: str = "") -> str:
    cfg = _load_email_config()
    val = cfg.get(key, "")
    if val:
        return str(val).strip()
    return os.environ.get(key.upper(), default).strip()


def _cfg_nested(section: str, key: str, default: str = "") -> str:
    cfg = _load_email_config()
    section_data = cfg.get(section, {})
    if isinstance(section_data, dict):
        val = section_data.get(key, "")
        if val:
            return str(val).strip()
    env_key = f"{section.upper()}_{key.upper()}"
    return os.environ.get(env_key, default).strip()


def _smtp_host() -> str:
    return _cfg_nested("smtp", "host")


def _smtp_port() -> int:
    val = _cfg_nested("smtp", "port", "25")
    try:
        return int(val)
    except ValueError:
        return 25


def _smtp_username() -> str:
    return _cfg_nested("smtp", "username")


def _smtp_password() -> str:
    return _cfg_nested("smtp", "password")


def _smtp_use_tls() -> bool:
    return _cfg_nested("smtp", "use_tls", "true").lower() in ("1", "true", "yes")


def _resend_api_key() -> str:
    return _cfg_nested("resend", "api_key") or _cfg("resend_api_key")


def _from_email() -> str:
    return _cfg("from_email", "noreply@grape.dev")


def _dev_verification_code() -> str:
    return _cfg("dev_verification_code") or os.environ.get("GRAPE_DEV_VERIFICATION_CODE", "").strip()


def is_email_configured() -> bool:
    return bool(_smtp_host() or _resend_api_key())



class EmailService:

    def send_verification_code(self, to: str, code: str, scene: str) -> bool:
        if not is_production_env():
            dev_code = _dev_verification_code()
            if dev_code and dev_code.isdigit() and len(dev_code) == 6:
                log.info(f"[DEV] Fixed verification code configured, skipping email to {to} (scene={scene})")
                return SendOutcome(True, provider="dev_fixed_code")

        body = self._build_verification_email(code)

        if _smtp_host():
            return self._send_smtp(to, "您的 Grape 验证码", body)

        if _resend_api_key():
            return self._send_resend(to, "您的 Grape 验证码", body)

        if not is_production_env():
            log.info(f"[DEV] Verification code for {to} (scene={scene}): {code[:2]}****")
            return SendOutcome(True, provider="log_only")

        raise RuntimeError(
            "邮件服务未配置：生产环境必须配置 SMTP_HOST 或 RESEND_API_KEY"
        )

    def send_notification(self, to: str, subject: str, body: str) -> bool:
        if _smtp_host():
            return self._send_smtp(to, subject, body)

        if _resend_api_key():
            return self._send_resend(to, subject, body)

        if not is_production_env():
            log.info(f"[DEV] Notification to {to}: {subject}")
            return SendOutcome(True, provider="log_only")

        raise RuntimeError("邮件服务未配置")


    def _build_verification_email(self, code: str) -> str:
        return (
            f'<div style="font-family:sans-serif;max-width:400px;margin:0 auto;">'
            f'<h2>您的验证码</h2>'
            f'<p style="font-size:32px;font-weight:bold;letter-spacing:8px;'
            f'margin:24px 0;">{code}</p>'
            f'<p>此验证码 10 分钟内有效。</p>'
            f'<p style="color:#666;font-size:14px;">'
            f'如果您没有请求此验证码，请忽略此邮件。</p>'
            f'</div>'
        )

    def _send_smtp(self, to: str, subject: str, html_body: str) -> bool:
        to = to.replace("\r", "").replace("\n", "")
        subject = subject.replace("\r", "").replace("\n", "")
        host = _smtp_host()
        port = _smtp_port()
        username = _smtp_username()
        password = _smtp_password()
        use_tls = _smtp_use_tls()
        from_addr = _from_email()

        try:
            msg = MIMEText(html_body, "html", "utf-8")
            msg["Subject"] = subject
            msg["From"] = from_addr
            msg["To"] = to
            msg["Date"] = formatdate(localtime=True)

            if port == 465:
                context = ssl_module.create_default_context()
                with smtplib.SMTP_SSL(host, port, context=context, timeout=30) as srv:
                    if username:
                        srv.login(username, password)
                    srv.sendmail(from_addr, [to], msg.as_string())
            else:
                with smtplib.SMTP(host, port, timeout=30) as srv:
                    srv.ehlo()
                    if use_tls:
                        context = ssl_module.create_default_context()
                        srv.starttls(context=context)
                        srv.ehlo()
                    if username:
                        srv.login(username, password)
                    srv.sendmail(from_addr, [to], msg.as_string())

            log.info(f"SMTP email sent to {to} (subject={subject})")
            return SendOutcome(True, provider="smtp")

        except Exception as e:
            # smtp_code 只有 SMTPResponseException 子类带（如 550 配额/认证拒绝）；
            # 连接拒绝/超时只有异常类名，按 0 落 downstream_status。
            log.warning(f"SMTP send failed to {to}: {e}")
            return SendOutcome(False, provider="smtp",
                               downstream_status=int(getattr(e, "smtp_code", 0) or 0),
                               error_type=type(e).__name__)

    def _send_resend(self, to: str, subject: str, html_body: str) -> bool:
        try:
            import requests as _req
            from_addr = _from_email()
            resp = _req.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {_resend_api_key()}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": from_addr,
                    "to": [to],
                    "subject": subject,
                    "html": html_body,
                },
                timeout=15,
            )
            if resp.status_code in (200, 201):
                log.info(f"Resend email sent to {to} (subject={subject})")
                return SendOutcome(True, provider="resend",
                                   downstream_status=resp.status_code)
            # 只留状态码：响应原文可能夹带凭据/配额细节，不进日志
            log.warning(f"Resend API error: status={resp.status_code}")
            return SendOutcome(False, provider="resend",
                               downstream_status=resp.status_code)
        except Exception as e:
            log.warning(f"Resend send failed to {to}: {e}")
            return SendOutcome(False, provider="resend", error_type=type(e).__name__)



_email_service: EmailService | None = None


def get_email_service() -> EmailService:
    global _email_service
    if _email_service is None:
        _email_service = EmailService()
    return _email_service



def get_dev_verification_code() -> str:
    if is_production_env():
        return ""
    return _dev_verification_code()


def is_dev_verification_code(code: str) -> bool:
    dev_code = get_dev_verification_code()
    if not dev_code or len(dev_code) != 6 or not dev_code.isdigit():
        return False
    import hmac
    return hmac.compare_digest(code, dev_code)
