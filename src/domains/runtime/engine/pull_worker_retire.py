"""Pull worker 自退役（spec 09：机器已出池就不该继续重试）。

一台被移出安装池的主机，其机器凭据在控制台被删除后，pull worker 每次 whoami /
heartbeat 都是 401。unit 上 `Restart=always` 会让它永远重启，于是每一轮都在喂控制台
的按地址鉴权失败预算（#4347），直到整个来源地址被 ban——2026-12-07 实测：一个凭据已
删除的旧 worker 在 600s 内攒满 60 次失败，把 127.0.0.1 这个桶封掉，同 nginx 后面的
全部客户端（含刚签发的新凭据）一起 429；另一台内网机（文档示例 192.0.2.154）同样出现第二例。

所以 401 自杀判据命中时，worker 顺手把自己的 unit 退役：disable（开机不再拉起）+
stop（终止当前进程，Restart=always 不会从 stop 再拉）。运维重跑 bootstrap 时会重新
enable 同一个 unit，退役不是不可逆的单程票。

设计取舍：
- unit 名先取 /proc/self/cgroup（systemd 会把 `.../grape-pull-worker-<key>.service` 写
  进 cgroup 路径），取不到再用 env 里的 credential_uid[:8] 拼——那是 install-pull.sh
  写 unit 时用的同一个键（ruling 20 的 instance key）。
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


def _unit_from_cgroup(path: str = "/proc/self/cgroup") -> str:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    hits = _UNIT_RE.findall(text)
    return hits[-1] if hits else ""


def _unit_from_credential_uid() -> str:
    uid = (os.environ.get("PULL_WORKER_CREDENTIAL_UID") or "").strip()[:8]
    return f"grape-pull-worker-{uid}" if uid else ""


def resolve_unit_name() -> str:
    """本 worker 的 systemd unit 名（cgroup 优先，credential_uid 派生兜底）。"""
    return _unit_from_cgroup() or _unit_from_credential_uid()


def retire_unit(reason: str) -> bool:
    """disable + stop 自己的 unit。返回是否真的退役（False = 需人工停）。"""
    unit = resolve_unit_name()
    if not unit:
        log.error(f"[pull] retire requested ({reason}) but the unit name is unknown -- stop this worker manually")
        return False
    if not shutil.which("systemctl"):
        log.error(f"[pull] retire requested ({reason}) but systemctl is absent -- stop {unit} manually")
        return False
    log.error(f"[pull] retiring: disable+stop {unit} ({reason}) -- this install host is no longer "
              f"in the pool; re-run the bootstrap from the console to re-enable it")
    try:
        proc = subprocess.run(["systemctl", "disable", "--now", unit],
                              check=False, timeout=30,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001 - retiring is best-effort, the exit still happens
        log.error(f"[pull] self-retire failed ({type(e).__name__}: {e}); stop {unit} manually")
        return False
    if proc.returncode != 0:
        # CS3-06: a non-zero systemctl exit with no exception still means the
        # unit is NOT retired -- claiming success lets Restart=always relaunch
        # the worker, which keeps feeding the auth-failure budget until the
        # whole credential source is banned. Report False so the caller logs
        # the manual-stop need.
        log.error(f"[pull] self-retire incomplete: systemctl disable --now {unit} "
                  f"rc={proc.returncode}; stop {unit} manually (Restart=always may relaunch it)")
        return False
    return True