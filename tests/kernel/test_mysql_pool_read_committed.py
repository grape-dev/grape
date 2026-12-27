

def test_pool_init_command_sets_read_committed():
    from pathlib import Path
    src = Path("src/kernel/mysql_compat.py").read_text(encoding="utf-8")
    assert "SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED" in src, (
        "池参数缺 init_command=READ COMMITTED → 冻结快照会让池化连接读不到"
        "其他线程已提交的行（OAuth state 校验失明）")
    import re
    m = re.search(r"self\._pool = PooledDB\((.*?)\)\n", src, re.DOTALL)
    assert m and "READ COMMITTED" in m.group(1), (
        "READ COMMITTED 必须作为池 init_command 对每条池化连接生效")
