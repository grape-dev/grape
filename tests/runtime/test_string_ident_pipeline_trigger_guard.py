import re


def test_no_int_cast_on_issue_num_in_pipeline_trigger():
    src = open("src/domains/runtime/issues_center.py", encoding="utf-8").read()
    assert not re.search(r'int\(issue_num\)', src), \
        "issues_center.py 出现 int(issue_num) 强转——字符串 ident 平台建单后同步触发会炸"


def test_no_bare_order_by_issue_number():
    import os
    hits = []
    for root, dirs, files in os.walk("src"):
        if "__pycache__" in root:
            continue
        for fn in files:
            if not fn.endswith(".py"):
                continue
            path = os.path.join(root, fn)
            for i, line in enumerate(open(path, encoding="utf-8"), 1):
                if re.search(r'ORDER BY\s+issue_number\b', line) and "LENGTH" not in line:
                    hits.append(f"{path}:{i}")
    assert not hits, f"裸 ORDER BY issue_number 回潮: {hits}"
