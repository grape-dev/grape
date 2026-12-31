import os
import re
import subprocess

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPT_PATH = os.path.join(ROOT, "scripts", "install-worker.sh")

INSTANCE_BLOCK_START = "# ===== 0. 实例身份"
INSTANCE_BLOCK_END = "# 目标机架构"


def script_text():
    with open(SCRIPT_PATH, encoding="utf-8") as f:
        return f.read()


def extract_function(name, text=None):
    text = text if text is not None else script_text()
    marker = f"{name}() {{"
    found = text.find(f"\n{marker}")
    if found != -1:
        start = found + 1
    elif text.startswith(marker):
        start = 0
    else:
        raise AssertionError(f"install-worker.sh 应包含 {name}()")
    depth = 0
    for i in range(start + len(marker) - 1, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError(f"未能定位 {name} 的闭合大括号")


def extract_inline_python(function_name, text=None):
    """抽取 `function_name()` 里 heredoc 的 Python 源码原文。

    内联 Python 只有脚本里的一份：用例直接执行它（而不是复制一份推导逻辑），
    候选过滤与 macOS 布局推导才能被真实覆盖。
    """
    fn = extract_function(function_name, text)
    match = re.search(r"<<'([A-Za-z0-9_]+)'\n", fn)
    assert match, f"{function_name}() 应包含 <<'PY' 风格内联 Python 段"
    tag = match.group(1)
    start = match.end()
    end = fn.find(f"\n{tag}\n", start)
    assert end != -1, f"{function_name}() 的内联 Python 段缺少行首 {tag} 终止符"
    return fn[start:end]


def instance_block(text=None):
    text = text if text is not None else script_text()
    start = text.find(INSTANCE_BLOCK_START)
    end = text.find(INSTANCE_BLOCK_END, start)
    assert start != -1 and end != -1, "install-worker.sh 应包含实例身份代码段"
    return text[start:end]


def build_harness(body, *, install_dir, venv=None, start_script=None, module=None,
                  service_name_arg="", root_mode=0, registry_dir=None,
                  registry_lock=None, extra_functions=(), calls_log=None,
                  stub_sleep=True, cred_type="worker", cred_key=""):
    venv = venv or os.path.join(install_dir, ".venv")
    start_script = start_script or os.path.join(install_dir, "start-worker.sh")
    calls_log = calls_log or os.path.join(install_dir, "_calls.log")
    prelude = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f"INSTALL_DIR={install_dir!r}",
        f"VENV={venv!r}",
        f"START_SCRIPT={start_script!r}",
        f"_upgrade_backup_dir={os.path.join(install_dir, '.upgrade-backup')!r}",
        f"ROOT_MODE={root_mode}",
        f"SERVICE_NAME_ARG={service_name_arg!r}",
        f"CRED_TYPE={cred_type!r}",
        f"CRED_KEY={cred_key!r}",
    ]
    if module:
        import shlex as _shlex
        prelude.append(f"WORKER_MODULE={module!r}")
        esc = module.replace(".", "\\.")
        prelude.append(f"WORKER_MODULE_ESC={_shlex.quote(esc)}")
        prelude.append(f"WORKER_MODULE_PAT={_shlex.quote(esc + '( |$)')}")
    if registry_dir:
        prelude.append(f"GRAPE_WORKER_REGISTRY_DIR={registry_dir!r}")
    if registry_lock:
        prelude.append(f"GRAPE_WORKER_REGISTRY_LOCK={registry_lock!r}")
    prelude += [
        f"CALLS={calls_log!r}",
        'log() { echo "$*" >> "$CALLS"; }',
        'fail() { echo "ERROR: $*" >&2; exit 1; }',
    ]
    if stub_sleep:
        prelude.append('sleep() { :; }')
    extras = [extract_function(fn) for fn in extra_functions]
    return "\n".join(prelude) + "\n" + instance_block() + "\n" + "\n".join(extras) + "\n" + body


def run(harness, env=None, timeout=90):
    merged = dict(os.environ)
    merged.update(env or {})
    return subprocess.run(["bash", "-c", harness], capture_output=True, text=True,
                          timeout=timeout, env=merged)