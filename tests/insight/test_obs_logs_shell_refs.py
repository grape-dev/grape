
from src.domains.insight.observability import logs as lg


def test_redact_keeps_shell_variable_references():
    assert lg.redact("Authorization: Bearer $TOKEN") == "Authorization: Bearer $TOKEN"
    assert lg.redact("Authorization: Bearer ${TOKEN}") == "Authorization: Bearer ${TOKEN}"
    assert lg.redact("Authorization: Bearer $(cat /run/secrets/tok)") == (
        "Authorization: Bearer $(cat /run/secrets/tok)")
    assert lg.redact("Authorization: Bearer `cat /run/secrets/tok`") == (
        "Authorization: Bearer `cat /run/secrets/tok`")
    assert lg.redact("api_key=${API_KEY}") == "api_key=${API_KEY}"
    assert lg.redact("api_key=<your-token>") == "api_key=<your-token>"


def test_redact_masks_real_secrets():
    assert lg.redact("password=abc123") == "password=***"
    assert "grape_ABCdef123456" not in lg.redact("token=grape_ABCdef123456")
    assert lg.redact("Authorization: Bearer abc.def.ghi") == "Authorization: Bearer ***"
    assert "://user:***@" in lg.redact("mysql://user:pass@10.0.0.1:3306/db")
    assert lg.redact("password=$2b$12$abcdefghijklmnopqrstuv") == "password=***"


def test_redact_marks_mixed_uncertain_value():
    out = lg.redact("password=prefix-$TOKEN")
    assert "$TOKEN" in out and "***" not in out.replace("<redacted?>", "")
    assert out.endswith("<redacted?>")
    assert lg.redact(out) == out


def test_redact_idempotent_on_references_and_masks():
    for text in ("Authorization: Bearer $TOKEN",
                 "password=***",
                 "password=prefix-$TOKEN"):
        once = lg.redact(text)
        assert lg.redact(once) == once
