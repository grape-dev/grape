import hashlib

import pytest


UUID_UID = "2ec8bad0-8ea1-4f71-9416-e508dc36f97e"


def test_out_track_id_accepts_uuid_account_id():
    from src.domains.runtime.im.outbox import out_track_id

    tid = out_track_id(UUID_UID, "email_change", "", 0, "feishu", "inst-1")
    assert isinstance(tid, str) and len(tid) == 40

    other = out_track_id("11111111-2222-3333-4444-555555555555", "email_change",
                         "", 0, "feishu", "inst-1")
    assert tid != other

    assert tid == out_track_id(UUID_UID, "email_change", "", 0, "feishu", "inst-1")


def test_out_track_id_numeric_identity_unchanged():
    from src.domains.runtime.im.outbox import out_track_id

    expected = hashlib.sha1(b"24|email_change||0|feishu|inst-1").hexdigest()[:40]
    assert out_track_id(24, "email_change", "", 0, "feishu", "inst-1") == expected
    assert out_track_id("24", "email_change", "", 0, "feishu", "inst-1") == expected


def test_norm_uid_keeps_uuid_and_coerces_digits():
    from src.kernel.user_ids import norm_uid

    assert norm_uid(UUID_UID) == UUID_UID
    assert norm_uid(" 24 ") == 24
    assert norm_uid(24) == 24
    assert norm_uid(None) == ""
    with pytest.raises(ValueError):
        int(UUID_UID)


def test_schedule_notify_enqueues_for_uuid_account(monkeypatch):
    from src.domains.runtime.im import notify as im_notify
    from src.domains.runtime.im import outbox as OB

    monkeypatch.setattr(im_notify, "active_targets",
                        lambda uid: [{"installation_id": "inst-1", "channel_type": "feishu"}],
                        raising=False)
    monkeypatch.setattr(im_notify, "p2p_chat_id", lambda inst: "chat-1", raising=False)
    monkeypatch.setattr(OB, "new_expiry", lambda: "2099-01-01 00:00:00", raising=False)

    queued = []

    def _fake_enqueue(**kw):
        queued.append(kw)
        return True

    monkeypatch.setattr(OB, "enqueue", _fake_enqueue, raising=False)

    assert im_notify.schedule_notify(UUID_UID, "email_change", "改绑提醒") is True
    assert len(queued) == 1, "UUID 账号必须真的入队（原实现这里因 int() 失败被吞）"
    row = queued[0]
    assert row["installation_id"] == "inst-1"
    assert isinstance(row["payload"]["user_id"], str)
    assert row["payload"]["user_id"] == UUID_UID
    assert len(row["out_track_id"]) == 40 and row["status"] if "status" in row else True


def test_enqueue_identity_uses_uuid_not_zero(monkeypatch):
    from src.domains.runtime.im.outbox import out_track_id

    a = out_track_id(UUID_UID, "email_change", "", 0, "feishu", "inst-1")
    b = out_track_id("ffffffff-0000-1111-2222-333333333333", "email_change",
                     "", 0, "feishu", "inst-1")
    zero = out_track_id(0, "email_change", "", 0, "feishu", "inst-1")
    assert a != zero and b != zero
