
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from prometheus_client import Counter

from src.domains.insight import observability as obs


def _fresh_counter(name="test_aborted_total"):
    return Counter(name, "test counter", registry=None)


def _value(counter):
    return counter._value.get()


def test_same_absolute_value_is_counted_once():
    obs._COUNTER_LAST.clear()
    c = _fresh_counter()
    obs._inc_by_delta(c, "Aborted_connects", 12)
    assert _value(c) == 12
    for _ in range(9):
        obs._inc_by_delta(c, "Aborted_connects", 12)
    assert _value(c) == 12


def test_real_growth_counts_only_the_delta():
    obs._COUNTER_LAST.clear()
    c = _fresh_counter("test_aborted_delta_total")
    obs._inc_by_delta(c, "Aborted_connects", 12)
    obs._inc_by_delta(c, "Aborted_connects", 15)
    obs._inc_by_delta(c, "Aborted_connects", 15)
    assert _value(c) == 15


def test_server_restart_resets_baseline():
    obs._COUNTER_LAST.clear()
    c = _fresh_counter("test_aborted_restart_total")
    obs._inc_by_delta(c, "Aborted_connects", 100)
    obs._inc_by_delta(c, "Aborted_connects", 3)
    assert _value(c) == 103
    obs._inc_by_delta(c, "Aborted_connects", 5)
    assert _value(c) == 105
