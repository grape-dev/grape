"""Worker 自退役（pull / cloud 两型共用）：凭据吊销后不再占着开机自启。

一台被移出安装池的主机，其机器凭据在控制台被删除后，worker 每次 whoami /
heartbeat 都是 401。unit 上 `Restart=always` 会让它永远重启，于是每一轮都在喂控制台
的按地址鉴权失败预算（#4347），直到整个来源地址被 ban——2026-12-07 实测：一个凭据已
删除的旧 worker 在 600s 内攒满 60 次失败，把 127.0.0.1 这个桶封掉，同 nginx 后面的
全部客户端（含刚签发的新凭据）一起 429；另一台内网机（文档示例 192.0.2.154）同样出现第二例。

所以 401 自杀判据命中时，worker 顺手把自己的 unit 退役：disable（开机不再拉起）+
stop（终止当前进程，Restart=always 不会从 stop 再拉）。运维重跑 bootstrap 时会重新
enable 同一个 unit，退役不是不可逆的单程票。

设计取舍：
- unit 名先取 /proc/self/cgroup（systemd 会把 `.../<unit>.service` 写进 cgroup 路径），
  取不到再用 env 里的 credential_uid[:8] 拼前缀——那是两型 install 脚本写 unit 时用的
  同一对值：cloud worker 是 `sandbox-worker-<uid8>` 配 CLOUD_WORKER_CREDENTIAL_UID，
  pull worker 是 `grape-pull-worker-<uid8>` 配 PULL_WORKER_CREDENTIAL_UID。
- 只 disable 不够、只 stop 也不够：`Restart=always` 会把 stop 后的进程再拉起，而
  unit 仍带开机自启的 wants 软链；两件一起做才算退役。
- `systemctl disable --now` 先 disable 再 stop：即使 stop 把本进程 TERM 掉，disable
  已经落盘，重启也不会复活。
- 非 systemd 环境（手工跑 / 容器）只留明确日志，不做任何隐式动作。
"""
import os
import re
import shutil
import subprocess

from src.kernel.config import log

_UNIT_RE = re.compile(r"([A-Za-z0-9@_.\\-]+\.service)")
#: 只认 worker unit；SSH 会话 cgroup 里的 sshd.service 不得被退役。
_WORKER_UNIT_PREFIXES = ("sandbox-worker-", "grape-pull-worker-")


def _unit_from_cgroup(path: str = "/proc/self/cgroup") -> str:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    hits = [u for u in _UNIT_RE.findall(text)
            if u.startswith(_WORKER_UNIT_PREFIXES)]
    return hits[-1] if hits else ""


#: (unit 前缀, 凭据 uid 的 env 键)——两型 install 脚本建 unit 时用的同一对值。
_UNIT_BY_ENV = (
    ("sandbox-worker", "CLOUD_WORKER_CREDENTIAL_UID"),
    ("grape-pull-worker", "PULL_WORKER_CREDENTIAL_UID"),
)


def _unit_from_credential_uid() -> str:
    for _prefix, _env_key in _UNIT_BY_ENV:
        _uid = (os.environ.get(_env_key) or "").strip()[:8]
        if _uid:
            return f"{_prefix}-{_uid}"
    return ""


def resolve_unit_name() -> str:
    return _unit_from_cgroup() or _unit_from_credential_uid()


#: systemctl disable --now 子进程超时（秒）。
_SYSTEMCTL_TIMEOUT = float(os.getenv("GRAPE_WORKER_RETIRE_SYSTEMCTL_TIMEOUT", "30"))


def retire_unit(reason: str) -> bool:
    unit = resolve_unit_name()
    if unit and not unit.startswith(_WORKER_UNIT_PREFIXES):
        log.error(f"[retire] refusing to retire non-worker unit {unit} ({reason})")
        return False
    if not unit:
        log.error(f"[retire] retire requested ({reason}) but the unit name is unknown -- stop this worker manually")
        return False
    if not shutil.which("systemctl"):
        log.error(f"[retire] retire requested ({reason}) but systemctl is absent -- stop {unit} manually")
        return False
    log.error(f"[retire] retiring: disable+stop {unit} ({reason}) -- this install host is no longer "
              f"in the pool; re-run the bootstrap from the console to re-enable it")
    # <undecided: 本机 systemctl disable --now 空载往返 <1s，但带 ExecStop 的
    # 真实单元最坏耗时未实测；占位 30s，可经 GRAPE_WORKER_RETIRE_SYSTEMCTL_TIMEOUT
    # 覆盖（docs/issue-4347/pending-values.md 登记）。超时上限只须大于该单元
    # TimeoutStopSec（默认 90s）之说不成立——超时本身即判失败走手动停路径。>
    try:
        proc = subprocess.run(["systemctl", "disable", "--now", unit],
                              check=False,
                              timeout=_SYSTEMCTL_TIMEOUT,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001 - retiring is best-effort, the exit still happens
        log.error(f"[retire] self-retire failed ({type(e).__name__}: {e}); stop {unit} manually")
        return False
    if proc.returncode != 0:
        # CS3-06: a non-zero systemctl exit with no exception still means the
        # unit is NOT retired -- claiming success lets Restart=always relaunch
        # the worker, which keeps feeding the auth-failure budget until the
        # whole credential source is banned. Report False so the caller logs
        # the manual-stop need.
        log.error(f"[retire] self-retire incomplete: systemctl disable --now {unit} "
                  f"rc={proc.returncode}; stop {unit} manually (Restart=always may relaunch it)")
        return False
    return True
