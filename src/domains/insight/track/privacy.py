"""隐私标识口径（C1）：入库前不可逆化，库内不落明文标识。

规则 C1 要求新增隐私字段不可逆存储用 **PBKDF2**。本模块是唯一出口：

- 输入：宿主 `user_id` / `org_id`、客户端 `device_id`、客户端 IP
- 输出：PBKDF2-HMAC-SHA256 十六进制摘要，**确定性**（同值同摘要），因此去重、限流、
  按用户聚合仍然成立，只是键变成不可反推的伪名
- 密钥：`token.key_material("privacy")`（与设备令牌密钥域隔离）；未配置密钥时返回空串
  （fail-closed：宁可不记，也不写可逆值）
- 迭代：`PBKDF2_ITERATIONS = 120_000`。出处见 `docs/track-ingest-budget.md` §三：
  ④ 本机实测 21.9ms/次、单批 4 次 87.6ms；⑤ A4 要求新增接口 <200ms。
  OWASP 的 600,000 次面向低熵口令（离线爆破场景），埋点热路径按实测取值并登记复评条件。
- 性能：进程内 LRU（2048 键）。同一用户/GitHub 设备在同一进程内只算一次，冷启才是
  一次 22ms 量级的开销。
"""
import functools
import hashlib

from . import token

PBKDF2_ITERATIONS = 120_000
_DKLEN = 16  # 16 字节 → 32 hex，恰好覆盖 VARCHAR(32) 列宽
_CONTEXT = b"grape-track:privacy:v1:"


@functools.lru_cache(maxsize=2048)  # rationale: docs/track-ingest-budget.md「LRU 键数」（2048 键 ≈ 100KB）
def _digest(value: str) -> str:
    salt = _CONTEXT + token.key_material("privacy")
    return hashlib.pbkdf2_hmac(
        "sha256", value.encode("utf-8"), salt, PBKDF2_ITERATIONS, dklen=_DKLEN
    ).hex()


def _ref(value: str) -> str:
    value = str(value or "")
    if not value or not token.configured():
        return ""
    return _digest(value)


def user_ref(value: str) -> str:
    """宿主用户 ID → 32 hex 伪名（列宽 VARCHAR(32)）。"""
    return _ref(value)[:32]


def org_ref(value: str) -> str:
    """组织 ID → 32 hex 伪名（列宽 VARCHAR(32)）。"""
    return _ref(value)[:32]


def device_ref(value: str) -> str:
    """设备 ID → 32 hex 伪名（列宽 VARCHAR(40)）。"""
    return _ref(value)[:40]


def ip_ref(value: str) -> str:
    """客户端 IP → 16 hex 伪名（列宽 VARCHAR(16)，与历史列宽一致）。"""
    return _ref(value)[:16]