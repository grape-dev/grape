
from __future__ import annotations
from typing import Protocol


class FileSink(Protocol):

    @property
    def skill_dir(self) -> str:
        ...

    @property
    def repo_dir(self) -> str:
        ...

    @property
    def asset_dir(self) -> str:
        ...

    @property
    def project_info_dir(self) -> str:
        ...

    @property
    def knowledge_dir(self) -> str:
        ...

    def write_file(self, dest_dir: str, rel: str, content: str) -> None:
        ...

    def upload_skill(self, obs_url: str) -> None:
        ...

    def read_file(self, path: str):
        """读回落盘文件正文，用于物化后复验入口文档非空；无法读取时返回 None（按不可验证失败）。"""
        ...


class FileMaterializer(Protocol):

    async def materialize(self, task: dict, prompt: str) -> str:
        ...
