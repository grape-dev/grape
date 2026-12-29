# Spec: Worker 安装/升级时 bwrap 三态探测与零副作用保留

- Issue: #7814
- Baseline: `dev` @ `10ae4865cee28100965b381c69265237e8ebaab1`
- 优先级: P1

## 目标

修复 `scripts/install-worker.sh` 在 bwrap 已存在但隔离探测失败时误走系统包管理器安装路径的问题。将“程序不存在”“程序存在但当前环境受限”“程序可用”三态分开处理，保证已有 bwrap 不被隐式替换或改权限。

## 现状与根因

- 现有 `_bwrap_ok` 只返回单一布尔值（`scripts/install-worker.sh` L1260-1262，行号随换基漂移，复核以符号为准），无法区分“未安装”与“已安装但探测失败”。
- `install_bwrap` 在 `_bwrap_ok` 失败后直接进入包管理器路径，导致已有 bwrap 但受当前运行环境限制时仍执行 `apt-get`/`yum` 安装与 setuid 修改。
- 自动升级 `src/domains/runtime/engine/agent.py::_perform_upgrade` 下载并重新执行同一安装器脚本，因此会继承该缺陷，存在隐式替换宿主机共享 bwrap 版本的风险。

## 需求

1. bwrap 探测返回三态：`missing` / `present-but-limited` / `usable`。
2. `command -v bwrap` 判定程序是否存在；存在时执行隔离探测并捕获 stderr 作为诊断。
3. `present-but-limited`：不调用包管理器、不修改文件、版本或权限，输出失败原因与处理方式。
4. `missing`：按既有安装授权处理；root 模式支持 apt-get/dnf/yum 分支，安装后保留 setuid 处理。
5. 非管理员（`ROOT_MODE=0`）与远端沙箱（`CRED_TYPE=sandbox`）不发起系统安装或属性修改。
6. 核对 `agent.py` 自动升级调用路径，确保其沿用同一套三态语义，不新增隐式替换共享 bwrap 的行为。

## 验收标准

- 已有可用：跳过安装与属性修改。
- 已有受限：包管理器调用数 0、属性修改调用数 0，保留 bwrap 文件与权限，输出诊断。
- 缺失：root 模式按原授权调用包管理器；yum 与 dnf 分支均覆盖。
- 非管理员、远端沙箱：不调用包管理器和属性修改命令。
- 首次安装与重复升级两种执行路径均被回归用例覆盖。
- 安装脚本新增用户可见输出保持英文并通过英文输出静态守卫。

## 边界

- 仅修改安装脚本及对应回归测试，不扩展与 Issue 无关的升级流程。
- 不修改 Windows 安装脚本（无 bwrap 逻辑）。
