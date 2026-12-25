
import logging

from .asset_paths import REPO_DIR as _REPO_DIR

log = logging.getLogger(__name__)


class CloudSandboxSink:

    def __init__(self, sandbox):
        self._sandbox = sandbox

    @property
    def skill_dir(self) -> str:
        return getattr(self._sandbox, 'skill_dir', '') or ''

    @property
    def repo_dir(self) -> str:
        """repo 根目录（缺省取 asset_paths 单一事实源，Issue #5452 复审 F5）。"""
        return getattr(self._sandbox, 'repo_dir', '') or _REPO_DIR

    @property
    def asset_dir(self) -> str:
        """平台资产根目录（repo 外，Issue #5452）。沙箱未暴露时返回空串。"""
        return getattr(self._sandbox, 'asset_dir', '') or ''

    @property
    def project_info_dir(self) -> str:
        """项目知识物化目录。沙箱未暴露时返回空串（由 Materializer 回退 repo 根）。"""
        return getattr(self._sandbox, 'project_info_dir', '') or ''

    @property
    def knowledge_dir(self) -> str:
        """沉淀知识物化目录。沙箱未暴露时返回空串（由 Materializer 回退 repo 根）。"""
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
