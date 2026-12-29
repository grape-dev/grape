"""RepoPicker「个人空间」筛选哨兵契约（Issue #6713 审查 R1 整改）。

回归背景：个人空间分组的 project_id 是空串，项目下拉里它与「全部项目」的
option value 同为空串——选「个人空间」等同不过滤（visibleRepos 以 if (pid && …)
判空跳过筛选）。本仓无组件测试基建，本守卫直接锁 RepoPicker.vue 的哨兵机制：
下拉值映射、筛选分支、「全部项目」空串入口。任何一环被删或回退成空
project_id（bug 复发形态），本文件即红。
"""
import re
from pathlib import Path

PICKER = (Path(__file__).resolve().parents[2] / "src" / "api" / "frontend"
          / "app" / "src" / "components" / "RepoPicker.vue")


def test_personal_group_maps_to_sentinel_option_value():
    src = PICKER.read_text(encoding="utf-8")
    assert "const PERSONAL = '__personal__'" in src, (
        "个人空间哨兵常量缺失：project_id 为空的分组会与「全部项目」撞 option value")
    assert re.search(
        r"function optionValue\(p\)\s*\{\s*"
        r"return p\.is_personal \|\| !p\.project_id \? PERSONAL : p\.project_id",
        src), ("个人空间分组必须映射哨兵 __personal__（is_personal 或空 project_id"
               "双保险），不得直接用空串 project_id 作下拉值")
    assert ':value="optionValue(p)"' in src, (
        "项目下拉 option 的 value 必须走哨兵映射，否则个人空间回落空串")


def test_personal_sentinel_filters_repos_without_project():
    src = PICKER.read_text(encoding="utf-8")
    block = re.search(r"const visibleRepos = computed\(\(\)\s*=>\s*\{(.*?)\n\s*\}\)", src, re.S)
    assert block, "visibleRepos 计算属性缺失"
    body = block.group(1)
    assert "pid === PERSONAL" in body, "筛选必须识别个人空间哨兵"
    assert re.search(r"if \(pid === PERSONAL\)\s*\{(?:\s*//[^\n]*\n)?\s*if \(r\._project_id\)\s*return false",
                     body), ("选个人空间时必须排除 _project_id 非空的仓库"
                             "（否则「个人空间」等同「全部项目」不过滤）")


def test_all_projects_option_keeps_empty_value():
    src = PICKER.read_text(encoding="utf-8")
    assert '<option value="">' in src, (
        "「全部项目」option 的空串 value 是不过滤的入口，不得改动")
