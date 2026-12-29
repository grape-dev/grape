import pytest
from src.kernel.time_utils import normalize_event_time


@pytest.fixture(autouse=True)
def _sqlite_backend(monkeypatch):
    monkeypatch.setattr("src.kernel.time_utils._db_backend", lambda: "sqlite")
    yield


class TestNormalizeEventTime:
    def test_mysql_cst_naive_to_utc(self, monkeypatch):
        monkeypatch.setattr("src.kernel.time_utils._db_backend", lambda: "mysql")
        assert normalize_event_time("2026-08-17 20:46:19") == "2026-08-17T12:46:19+00:00"

    def test_sqlite_utc_naive_kept(self):
        assert normalize_event_time("2026-08-17 12:46:19") == "2026-08-17T12:46:19+00:00"

    def test_iso_with_offset_passthrough(self):
        assert normalize_event_time("2026-08-17T12:46:19.163342+00:00") == "2026-08-17T12:46:19.163342+00:00"

    def test_iso_positive_offset_converted(self):
        assert normalize_event_time("2026-08-17T20:46:19+08:00") == "2026-08-17T12:46:19+00:00"

    def test_iso_negative_offset_converted(self):
        assert normalize_event_time("2026-08-17T07:46:19-05:00") == "2026-08-17T12:46:19+00:00"

    def test_z_suffix(self):
        assert normalize_event_time("2026-08-17T12:46:19Z") == "2026-08-17T12:46:19+00:00"

    def test_mysql_naive_with_microseconds(self, monkeypatch):
        monkeypatch.setattr("src.kernel.time_utils._db_backend", lambda: "mysql")
        assert normalize_event_time("2026-08-17 20:46:19.500000") == "2026-08-17T12:46:19.500000+00:00"

    def test_empty_and_none(self):
        assert normalize_event_time("") == ""
        assert normalize_event_time(None) is None

    def test_bad_value_passthrough(self):
        assert normalize_event_time("not-a-time") == "not-a-time"
        assert normalize_event_time("2026-13-99 99:99:99") == "2026-13-99 99:99:99"

    def test_idempotent(self):
        once = normalize_event_time("2026-08-17 20:46:19")
        twice = normalize_event_time(once)
        assert once == twice == "2026-08-17T20:46:19+00:00"

    def test_epoch_seconds_to_utc_iso(self):
        assert normalize_event_time("1798169949") == "2026-12-25T03:39:09+00:00"

    def test_epoch_milliseconds_to_utc_iso(self):
        assert normalize_event_time("1798169949000") == "2026-12-25T03:39:09+00:00"

    def test_epoch_zero_or_negative_passthrough(self):
        assert normalize_event_time("0") == "0"
        assert normalize_event_time("-1") == "-1"
        assert normalize_event_time(0) == 0
