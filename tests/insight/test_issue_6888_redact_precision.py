"""Issue #6888：脱敏只替换命中 key 的值，不改写分隔符、不吞后续文本。

seam：`src.domains.insight.observability.logs.redact`（入库前打码与用户面查询共用，
`sapi/git_repo_api._redact_upstream_snippet`、`redact_issue_body` 同源复用）。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability.logs import redact  # noqa: E402


def test_separator_is_preserved():
    """`key: value` 不得被改写成 `key=***`（评论正文被改写的形态之一）。"""
    assert redact("token: abc123") == "token: ***"
    assert redact("password = abc123") == "password = ***"


def test_following_text_is_not_swallowed():
    """命中值后的标点与文本原样保留。"""
    assert redact("api_key=abc123)") == "api_key=***)"
    assert redact("password=abc123]") == "password=***]"
    assert redact("token=abc，后续还有说明") == "token=***，后续还有说明"
    assert redact("secret=abc; then restart") == "secret=***; then restart"


def test_key_match_is_exact_identifier():
    """连字符/下划线前缀的普通词不是凭据 key，不能被改写。"""
    assert redact("no-token=1") == "no-token=1"
    assert redact("A=1 XXX_TOKEN=ok") == "A=1 XXX_TOKEN=ok"


def test_known_sensitive_keys_still_masked():
    """收紧匹配后，常见凭据 key 仍必须打码。"""
    assert redact("password=abc123") == "password=***"
    assert redact("access_token=s3cr3t") == "access_token=***"
    assert redact("client_secret=s3cr3t") == "client_secret=***"
    # 变量引用/占位符不是真实密钥，仍原样保留
    assert redact("api_key=${API_KEY}") == "api_key=${API_KEY}"


def test_hyphenated_credential_names_still_masked():
    """连字符命名的真实凭据名与 HTTP 头名（`X-Api-Key`）不得被当作普通连字符词放过。"""
    assert redact("X-Api-Key: abc123") == "X-Api-Key: ***"
    assert redact("X-Auth-Token: abc123") == "X-Auth-Token: ***"
    assert redact("client-secret=abc123") == "client-secret=***"
    assert redact("my-password=abc123") == "my-password=***"
    assert redact("access-token=abc123") == "access-token=***"
    assert redact("session-token=abc123") == "session-token=***"