"""Issue #7360 R1：六渠道 outbound 不再各自持有同名重复实现。"""

from pathlib import Path

from src.domains.runtime.im.adapters.common.outbound import (
    redact_payload,
    retry_after_seconds,
)

_ADAPTERS = Path(__file__).resolve().parents[3] / "src/domains/runtime/im/adapters"
_CHANNELS = ("feishu", "dingtalk", "slack", "telegram", "wechat", "wecom")


def test_no_channel_outbound_defines_shared_duplicates():
    for channel in _CHANNELS:
        source = (_ADAPTERS / channel / "outbound.py").read_text(encoding="utf-8")
        assert "def _redacted_payload" not in source, channel
        assert "def _retry_after_seconds" not in source, channel


def test_redact_payload_keeps_channel_key_sets():
    payload = {"token": "t", "app_token": "a", "bot_token": "b", "text": "keep"}
    assert redact_payload(payload, keys=("token", "app_token", "bot_token")) == {
        "token": "***", "app_token": "***", "bot_token": "***", "text": "keep"}
    assert redact_payload(payload) == {
        "token": "***", "app_token": "a", "bot_token": "***", "text": "keep"}
    assert redact_payload(None) == {}


def test_retry_after_seconds_preserves_channel_shapes():
    # Slack：响应头优先，其次 body.retry_after
    assert retry_after_seconds({"Retry-After": "3"}, {"retry_after": 10}) == 3.0
    assert retry_after_seconds({}, {"retry_after": 10}) == 10.0
    # Telegram：body.parameters.retry_after 优先，其次响应头
    assert retry_after_seconds(
        {"Retry-After": "3"}, {"parameters": {"retry_after": 10}}, body_params=True) == 10.0
    assert retry_after_seconds({"Retry-After": "3"}, {}, body_params=True) == 3.0
    # 缺省 / 非法 / 越界夹取
    assert retry_after_seconds({}, {}) == 1.0
    assert retry_after_seconds({}, {"retry_after": "bad"}) == 1.0
    assert retry_after_seconds({}, {"retry_after": 120}) == 60.0
    assert retry_after_seconds({}, {"retry_after": -1}) == 0.0