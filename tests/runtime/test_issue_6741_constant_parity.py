"""Issue #6741：网关私有键清单与 session_id 掩码常量的跨文件静态一致性门禁。

沙箱 PTY wrapper 是零 src 依赖的独立脚本，只能手抄 ``transient_retry`` 的私有键
清单与 ``failure_info`` 的掩码常量；两份副本的等价性此前只由行为用例间接覆盖（两
侧都跑各自的等价断言），单独改一侧的数值、占位符或清单元素同样不会变红。本用例
直接解析三处模块级赋值后求值比对，任一侧改动未同步即失败。

常量只允许由字面量、同文件常量名与算术组合而成（当前实现即如此）；引用到文件外
符号或出现循环引用时按未解析失败，不静默跳过。
"""
import ast
import os

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

FAILURE_INFO = os.path.join(REPO_ROOT, "src", "domains", "runtime", "agents", "failure_info.py")
TRANSIENT_RETRY = os.path.join(REPO_ROOT, "src", "domains", "runtime", "engine", "transient_retry.py")
SANDBOX_WRAPPER = os.path.join(
    REPO_ROOT, "src", "domains", "runtime", "agents", "sandbox", "wrappers", "acp_wrapper.py",
)

SESSION_MASK_CONSTANTS = (
    "_SESSION_ID_MASK_UNDECIDED",
    "_SESSION_ID_MASK_HEAD",
    "_SESSION_ID_MASK_TAIL",
    "_SESSION_ID_MASK_PLACEHOLDER",
)


def _module_assignments(path):
    """返回 {常量名: 赋值右侧 AST 节点}，只收模块级 ``NAME = <expr>``。"""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=path)
    nodes = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                nodes[target.id] = node.value
    return nodes


def _evaluate(node, nodes, stack, path):
    """对模块级常量表达式求值：字面量 / 同文件常量名 / 一元负号 / 加与乘 / 元组与列表。"""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.Tuple, ast.List)):
        items = [_evaluate(item, nodes, stack, path) for item in node.elts]
        return tuple(items) if isinstance(node, ast.Tuple) else items
    if isinstance(node, ast.Name):
        if node.id not in nodes:
            raise AssertionError(f"{path}: 常量 {node.id} 引用了文件外未定义符号")
        if node.id in stack:
            raise AssertionError(f"{path}: 常量 {node.id} 出现循环引用 {' -> '.join(stack + (node.id,))}")
        return _evaluate(nodes[node.id], nodes, stack + (node.id,), path)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return 0 - _evaluate(node.operand, nodes, stack, path)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mult)):
        left = _evaluate(node.left, nodes, stack, path)
        right = _evaluate(node.right, nodes, stack, path)
        return left + right if isinstance(node.op, ast.Add) else left * right
    raise AssertionError(f"{path}: 常量表达式不受支持（{type(node).__name__}），无法比对")


def _resolve(name, nodes, path):
    if name not in nodes:
        raise AssertionError(f"{path}: 缺少常量 {name}")
    return _evaluate(nodes[name], nodes, (name,), path)


def test_session_id_mask_constants_equal_across_failure_info_and_wrapper():
    failure_info = _module_assignments(FAILURE_INFO)
    wrapper = _module_assignments(SANDBOX_WRAPPER)

    mismatched = []
    for name in SESSION_MASK_CONSTANTS:
        expected = _resolve(name, failure_info, FAILURE_INFO)
        actual = _resolve(name, wrapper, SANDBOX_WRAPPER)
        if expected != actual:
            mismatched.append(f"{name}: failure_info={expected!r} wrapper={actual!r}")

    assert not mismatched, (
        "session_id 掩码常量在 failure_info 与沙箱 wrapper 内联副本间不一致，"
        "需同步两侧：\n" + "\n".join(mismatched)
    )


def test_gateway_private_data_keys_equal_across_engine_and_wrapper():
    engine = _module_assignments(TRANSIENT_RETRY)
    wrapper = _module_assignments(SANDBOX_WRAPPER)

    expected = _resolve("GATEWAY_PRIVATE_DATA_KEYS", engine, TRANSIENT_RETRY)
    actual = _resolve("_GATEWAY_PRIVATE_DATA_KEYS", wrapper, SANDBOX_WRAPPER)

    assert isinstance(expected, tuple) and expected, (
        f"{TRANSIENT_RETRY}: GATEWAY_PRIVATE_DATA_KEYS 必须是非空元组，实际为 {expected!r}"
    )
    assert isinstance(actual, tuple), (
        f"{SANDBOX_WRAPPER}: _GATEWAY_PRIVATE_DATA_KEYS 必须是元组，实际为 {actual!r}"
    )
    assert actual == expected, (
        "网关私有键清单在 transient_retry 与沙箱 wrapper 内联副本间不一致，需同步两侧："
        f"transient_retry={expected!r} wrapper={actual!r}"
    )