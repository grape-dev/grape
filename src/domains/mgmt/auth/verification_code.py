
import calendar
import hashlib
import hmac
import secrets
import time

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

CODE_LENGTH = 6



class UtcTimestamp:

    __slots__ = ("epoch",)

    def __init__(self, epoch: float):
        self.epoch = float(epoch)

    @classmethod
    def now(cls, offset_seconds: float = 0.0) -> "UtcTimestamp":
        return cls(time.time() + offset_seconds)

    @classmethod
    def parse(cls, text: str) -> "UtcTimestamp":
        return cls(calendar.timegm(time.strptime(text, TIME_FORMAT)))

    def format(self) -> str:
        return time.strftime(TIME_FORMAT, time.gmtime(self.epoch))

    def is_after(self, other: "UtcTimestamp") -> bool:
        return self.epoch > other.epoch

    def is_past(self) -> bool:
        return time.time() > self.epoch

    def __float__(self) -> float:
        return self.epoch

    def __repr__(self) -> str:
        return f"UtcTimestamp({self.format()!r})"


def utc_str(epoch: float) -> str:
    return UtcTimestamp(epoch).format()


def parse_utc(text: str) -> float:
    return UtcTimestamp.parse(text).epoch


def now_str() -> str:
    return UtcTimestamp.now().format()


def expires_str(ttl_seconds: float) -> str:
    return UtcTimestamp.now(ttl_seconds).format()



def signing_secret():
    from src.kernel.auth_sdk.jwt_utils import _get_signing_secret
    return _get_signing_secret()


def verify_secret(kid: str):
    if not kid:
        return None
    from src.kernel.auth_sdk.jwt_utils import _get_verify_secret
    return _get_verify_secret(kid)



def generate() -> str:
    return f"{secrets.randbelow(1000000):06d}"


class VerificationCode:

    __slots__ = ("code", "target")

    def __init__(self, code: str, target: str = ""):
        self.code = code
        self.target = (target or "").strip().lower()

    @classmethod
    def generate(cls, target: str = "") -> "VerificationCode":
        return cls(generate(), target)

    def hmac_input(self) -> str:
        return f"{self.target}\x00{self.code}" if self.target else self.code

    def digest(self, secret: str) -> str:
        return hmac.new(
            secret.encode("utf-8"), self.hmac_input().encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def digest_with_signing_secret(self) -> str:
        return self.digest(signing_secret()[0])

    @property
    def stored_hash(self) -> str:
        secret, kid = signing_secret()
        digest = self.digest(secret)
        return f"{kid}:{digest}" if kid else digest

    @classmethod
    def matches(cls, stored: str, code: str, target: str = "") -> bool:
        if not stored:
            return False
        if ":" in stored:
            kid, _, digest = stored.partition(":")
        else:
            kid, digest = "", stored
        secret = verify_secret(kid)
        if not secret:
            secret = signing_secret()[0]
        return hmac.compare_digest(cls(code, target).digest(secret), digest)
