
import logging

from .asset_paths import REPO_DIR as _REPO_DIR
from .skill_dir_guard import sandbox_probe

log = logging.getLogger(__name__)


class CloudSandboxSink:

    def __init__(self, sandbox):
        self._sandbox = sandbox

    @property
    def skill_dir(self) -> str:
        """沙箱内原始物化落盘目录。

        落盘裁决（Issue #7035）不在此属性内做：裁决要跑只读 git 子进程，统一由
        `SkillMaterializer._skill_target_dir` 在线程池执行并经 `git_probe` 走沙箱内
        git；属性保持纯读取，避免事件循环内同步调用 `run_cmd`。
        """
        return getattr(self._sandbox, 'skill_dir', '') or ''

    @property
    def git_probe(self):
        """沙箱内 git 探测通道（裁决与物化后自检共用）；无 ``run_cmd`` 时为空。"""
        if not getattr(self._sandbox, 'run_cmd', None):
            return None
        return sandbox_probe(self._sandbox)

    @property
    def repo_dir(self) -> str:
        return getattr(self._sandbox, 'repo_dir', '') or _REPO_DIR

    @property
    def asset_dir(self) -> str:
        return getattr(self._sandbox, 'asset_dir', '') or ''

    @property
    def project_info_dir(self) -> str:
        return getattr(self._sandbox, 'project_info_dir', '') or ''

    @property
    def knowledge_dir(self) -> str:
        return getattr(self._sandbox, 'knowledge_dir', '') or ''

    def write_file(self, dest_dir: str, rel: str, content: str) -> None:
        _write = getattr(self._sandbox, 'write_file', None)
        if not _write:
            log.warning("[CloudSandboxSink] sandbox has no write_file, skip")
            return
        dest = f"{dest_dir}/{rel}"
        _write(dest, content)

    def upload_skill(self, obs_url: str) -> None:
        _upload = getattr(self._sandbox, 'upload_skill', None)
        if not _upload:
            raise RuntimeError("sandbox has no upload_skill method")
        _upload(obs_url)

    def read_file(self, path: str):
        _read = getattr(self._sandbox, 'read_file', None)
        if not _read:
            return None
        return _read(path)
