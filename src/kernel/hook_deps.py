"""pre-push 分支守卫运行期依赖清单——kernel 单源。

``HOOK_DEP_MODULES`` 同时供两处消费：``branch_guard`` 钩子进程内自检、worker
发行包构建期覆盖校验与 import 冒烟。常量放在 kernel 是因为条目本身全是
``src.kernel.*`` 模块，且 kernel 不得 import domains（check-arch R1）。
"""

HOOK_DEP_MODULES = ("src.kernel.lock", "src.kernel.session_manager")
