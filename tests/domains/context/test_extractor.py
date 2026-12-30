from __future__ import annotations

import json

from src.domains.context.adapters.extractor import LLMExtractor


def test_issue_extraction_sends_validation_error_back_for_correction(monkeypatch):
    calls: list[list[dict] | None] = []
    invalid = json.dumps({"summary": "s", "overview": "o", "claims": [{"id": "c1"}]})
    valid = json.dumps({
        "summary": "s",
        "overview": "o",
        "claims": [{"id": "c1", "statement": "the issue states this"}],
    })

    def fake_complete(self, system_prompt, snapshot_tag, markdown, response_format, history=None):
        calls.append(history)
        return valid if history else invalid

    monkeypatch.setattr(LLMExtractor, "_complete", fake_complete)
    result = LLMExtractor().extract("issue", {"markdown": "# Issue\n"})
    assert result["claims"] == [{"id": "c1", "statement": "the issue states this"}]
    assert len(calls) == 2
    history = calls[1] or []
    assert history[0] == {"role": "assistant", "content": invalid}
    assert "claims[0].statement must be a non-empty string" in history[1]["content"]
