from src.domains.runtime.engine import engine_exit_evidence as eee


def test_classify_engine_exit_and_stdout_tail_cap():
    assert eee.classify_engine_exit(-9) == eee.EXIT_KIND_KILLED
    assert eee.classify_engine_exit(-15) == eee.EXIT_KIND_KILLED
    assert eee.classify_engine_exit(1) == eee.EXIT_KIND_CRASH
    assert eee.classify_engine_exit(0) is None
    lines = ["x" * 100 for _ in range(eee.STDOUT_TAIL_LINES + 10)]
    capped = eee.cap_stdout_tail(lines)
    assert len(capped) == eee.STDOUT_TAIL_LINES
    assert sum(len(x) for x in capped) <= eee.STDOUT_TAIL_MAX_BYTES
