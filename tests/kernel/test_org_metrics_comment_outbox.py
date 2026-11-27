"""A13：组织下派 outbox / 末尾 SRE 跳过指标接线单测。"""
from src.kernel import org_metrics


class _FakeCounter:
    def __init__(self):
        self.values = []
        self.observed = []

    def labels(self, **kwargs):
        self.values.append(kwargs)
        parent = self

        class _Child:
            def inc(self):
                return None

            def observe(self, value):
                parent.observed.append((kwargs, value))
        return _Child()


class _FakeGauge:
    def __init__(self):
        self.value = None

    def set(self, value):
        self.value = value


def test_observe_comment_outbox_and_backlog(monkeypatch):
    counter = _FakeCounter()
    gauge = _FakeGauge()
    histogram = _FakeCounter()
    monkeypatch.setattr(org_metrics, "_OUTBOX_TOTAL", counter)
    monkeypatch.setattr(org_metrics, "_OUTBOX_ATTEMPTS", histogram)
    monkeypatch.setattr(org_metrics, "_OUTBOX_BACKLOG", gauge)

    org_metrics.observe_comment_outbox("sent", 2)
    org_metrics.set_comment_outbox_backlog(7)

    assert counter.values == [{"result": "sent"}]
    assert histogram.values == [{"result": "sent"}]
    assert gauge.value == 7


def test_observe_sre_skip(monkeypatch):
    counter = _FakeCounter()
    monkeypatch.setattr(org_metrics, "_SRE_SKIP_TOTAL", counter)

    org_metrics.observe_sre_skip("dispatch", "skipped")

    assert counter.values == [{"stage": "dispatch", "result": "skipped"}]
