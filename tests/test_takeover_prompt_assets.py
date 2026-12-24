"""接管 prompt 的资产点名（§8 ①② 缺口修复）：项目图谱要点名、沉淀知识要有/无都说清。"""
from __future__ import annotations

from src.domains.runtime.engine.takeover import render_takeover_prompt as R


def _render(project_files: list[str] | None = None,
            knowledge_files: list[str] | None = None,
            clone_command: str = "") -> str:
    return R(
        repo='a/b', issue_number='7', agent_type='coding', skill='implementation',
        cancel_ok=True, cancel_error='', task_id='t_x', workspace_created=False,
        cwd='/tmp/ws', skill_ok=True, has_references=True, messages=[], original_prompt='do it',
        project_files=project_files, knowledge_files=knowledge_files,
        clone_command=clone_command,
    )


def test_project_graph_named_when_present():
    p = _render(project_files=['project-graph.md', 'project-capabilities.md', '.metadata.json'])
    assert '4) 项目图谱已放在工作目录根部' in p
    assert 'project-graph.md' in p
    assert 'project-capabilities.md' in p
    assert '.metadata.json' in p
    assert '开工前先读前两个' in p


def test_project_graph_item_absent_when_empty():
    assert '4) 项目图谱' not in _render()


def test_knowledge_empty_is_stated():
    p = _render(project_files=['project-graph.md'])
    assert '## 项目知识（已沉淀）' in p
    assert 'assets.knowledge` 为空' in p
    assert '以上面的项目图谱为准' in p


def test_knowledge_empty_falls_back_without_graph():
    p = _render()
    assert 'assets.knowledge` 为空' in p
    assert '读 README / 目录结构' in p


def test_knowledge_files_listed_when_present():
    p = _render(project_files=['project-graph.md'],
                knowledge_files=['member/architecture.md', 'member/conventions.md'])
    sec = p[p.index('## 项目知识'):]
    assert '`member/architecture.md`' in sec
    assert '`member/conventions.md`' in sec
    assert 'assets.knowledge` 为空' not in p


def test_clone_uses_full_url_when_command_given():
    """接管引导的 clone 指令用平台卡派生的完整 URL，不留裸 owner/repo.git。"""
    cmd = 'grape git clone https://gitcode.com/a/b.git .'
    p = _render(clone_command=cmd)
    assert f'`{cmd}`' in p
    assert '`owner/repo.git`' not in p


def test_clone_absent_command_never_emits_bare_form():
    """派生失败时不下发裸 `owner/repo.git`（git 会当本地相对路径），转人工/只读提示。"""
    p = _render()
    assert 'grape git clone' not in p
    assert '完整 URL' in p
