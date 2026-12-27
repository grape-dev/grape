import os
from pathlib import Path

from src.domains.runtime.im import notify as N

ROOT = Path(__file__).resolve().parents[3]


def _fields(card):
    return dict((f[0], f[1]) for b in card.blocks if b.kind == "fields" for f in b.fields)


def test_build_card_resolves_legacy_aliases_and_role_names():
    for stage in ("vod", "aligner"):
        card = N.build_card("stalled", text="x", stage=stage)
        assert _fields(card)["🧭 阶段"] == "VOD Agent"
    assert _fields(N.build_card("stalled", text="x", stage="sre"))["🧭 阶段"] == "SRE Agent"


def test_build_card_keeps_custom_stage_display_name():
    card = N.build_card("stalled", text="x", stage="视频剪辑")
    assert _fields(card)["🧭 阶段"] == "视频剪辑"


def test_build_cards_from_payload_resolves_stage():
    payload = N._make_payload("stalled", "x", "gitcode:o/r", 1, "", 1, "", stage="qa")
    card, text_card = N.build_cards_from_payload(payload)
    for c in (card, text_card):
        assert _fields(c)["🧭 阶段"] == "QA Agent"


def test_im_sources_have_no_hardcoded_agent_names():
    pattern = __import__("re").compile(r"Chat Agent|VOD Agent|SRE Agent")
    hits = []
    im_dir = ROOT / "src" / "domains" / "runtime" / "im"
    for path in sorted(im_dir.rglob("*.py")):
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if pattern.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{no}")
    assert hits == []