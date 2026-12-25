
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


class FileMaterializer(Protocol):

    async def materialize(self, task: dict, prompt: str) -> str:
        ...
