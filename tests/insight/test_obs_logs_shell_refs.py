"""Issue #6379：源码/日志展示层脱敏呈现——保留 shell 变量引用（`logs.redact`）。

seam：`src.domains.insight.observability.logs.redact`（入库前与用户面查询两次调用）。
- `$VAR` / `${VAR}` / `$(...)` / 反引号 / 占位符不是真实密钥，展示时原样保留，
  不替换为 `***`（修复 `Authorization: Bearer $TOKEN` 被显示成 `Bearer ***`）；
- 真实密钥字面量（口令、token 前缀、URL user:pass、Bearer 字面串）仍脱敏；
- 字面量与变量混合、无法判定的值保留原文并在行尾加 `<redacted?>`；
- 幂等：对已脱敏文本再执行结果不变。
"""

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
    # 密码哈希以 `$` 开头但与 shell 引用相似，必须继续整体脱敏
    assert lg.redact("password=$2b$12$abcdefghijklmnopqrstuv") == "password=***"


def test_redact_marks_mixed_uncertain_value():
    out = lg.redact("password=prefix-$TOKEN")
    assert "$TOKEN" in out and "***" not in out.replace("<redacted?>", "")
    assert out.endswith("<redacted?>")
    # 标记只加一次（幂等）
    assert lg.redact(out) == out


def test_redact_idempotent_on_references_and_masks():
    for text in ("Authorization: Bearer $TOKEN",
                 "password=***",
                 "password=prefix-$TOKEN"):
        once = lg.redact(text)
        assert lg.redact(once) == once