"""ReposView 的个人空间标题必须走可解析的 zh/en 词条，不再用中文兜底。"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VIEW = ROOT / "src" / "api" / "frontend" / "app" / "src" / "views" / "ReposView.vue"
LOCALES = ROOT / "src" / "api" / "frontend" / "shell" / "locales"
KEY = "organizations.detail.personal_space"


def test_personal_space_label_uses_a_resolvable_key():
    src = VIEW.read_text(encoding="utf-8")
    assert f"t('{KEY}')" in src, "ReposView 未使用 personal_space 的真实词条路径"
    assert "tOr('organizations.personal_space'" not in src, (
        "ReposView 又用了不存在的根级 key（会静默回退中文兜底）")
    for lang in ("zh", "en"):
        tree = json.loads(
            (LOCALES / lang / "organizations.json").read_text(encoding="utf-8"))
        value = tree["detail"]["personal_space"]
        assert isinstance(value, str) and value.strip(), f"{lang}: {KEY} 为空"