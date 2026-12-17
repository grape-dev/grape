"""ReposView 的个人空间标题必须是 zh/en 都能解析的词条，不能回退中文兜底。"""
import json
from pathlib import Path

SHELL = Path(__file__).resolve().parents[2] / "src" / "api" / "frontend" / "shell"


def test_personal_space_resolves_in_both_locales():
    # organizations.json 的内容整体挂在 organizations.* 下，文件内路径从 detail 起。
    key = "detail.personal_space"
    for lang in ("zh", "en"):
        tree = json.loads(
            (SHELL / "locales" / lang / "organizations.json").read_text(encoding="utf-8"))
        node = tree
        for part in key.split("."):
            node = node[part]
        assert isinstance(node, str) and node.strip(), f"{lang}: {key} 为空"
        assert node != key, f"{lang}: {key} 未解析"
