
import hashlib

from src.kernel.a2a_context import a2a_context_key, a2a_event_context_key


def _sha(text: str) -> str:
    return "ctx:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def test_dict_context_does_not_raise_and_is_stable():
    obj = {"pr": 11, "note": "T3 补测"}
    key1 = a2a_context_key("", obj)
    key2 = a2a_context_key("", {"note": "T3 补测", "pr": 11})
    assert key1.startswith("ctx:")
    assert key1 == key2


def test_list_context_does_not_raise():
    assert a2a_context_key("", ["a", {"b": 1}]).startswith("ctx:")


def test_string_context_key_matches_legacy_formula():
    assert a2a_context_key("", "  T3 补测  ") == _sha("T3 补测")
    assert a2a_context_key("", "") == ""
    assert a2a_context_key("", None) == ""


def test_idempotency_key_wins_over_context():
    assert a2a_context_key("task-42:qa", {"x": 1}) == "idem:task-42:qa"


def test_event_context_key_matches_creation_for_object_context():
    obj = {"pr": 11, "note": "补测"}
    created = a2a_context_key("", obj)
    raw = '{"context": {"pr": 11, "note": "补测"}}'
    assert a2a_event_context_key("", raw) == created


def test_event_context_key_matches_creation_for_string_context():
    created = a2a_context_key("", "同一段上下文")
    assert a2a_event_context_key("", '{"context": "同一段上下文"}') == created


def test_non_serializable_object_degrades_instead_of_raising():
    class Weird:
        def __str__(self):
            return "weird-value"

    assert a2a_context_key("", Weird()) == _sha("weird-value")
