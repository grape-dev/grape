from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

__all__ = [
    "RepoRef",
    "RepoRefError",
    "RepoRefMapper",
    "FlatRepoRefMapper",
    "GitLabRepoRefMapper",
    "mapper_for",
    "normalize_repo_ref",
    "normalize_repo_payload",
]


class RepoRefError(ValueError):
    pass


@dataclass(frozen=True)
class RepoRef:

    provider: str
    owner: str
    name: str
    full_name: str
    default_branch: str = ""
    web_url: str = ""
    native_id: str = ""

    @property
    def repo_key(self) -> str:
        from src.kernel.repo_key import to_repo_key

        return to_repo_key(self.full_name, provider=self.provider) if self.full_name else ""

    @property
    def is_complete(self) -> bool:
        return bool(self.full_name and self.owner and self.name)


class RepoRefMapper:

    dialect = ""

    full_name_paths: tuple[tuple[str, ...], ...] = (("full_name",),)
    owner_paths: tuple[tuple[str, ...], ...] = (("owner",),)
    owner_object_keys: tuple[str, ...] = ("login", "username", "name")
    name_paths: tuple[tuple[str, ...], ...] = (("name",), ("path",))
    default_branch_paths: tuple[tuple[str, ...], ...] = (("default_branch",),)
    web_url_paths: tuple[tuple[str, ...], ...] = (("web_url",), ("html_url",))
    native_id_paths: tuple[tuple[str, ...], ...] = (("id",),)

    @staticmethod
    def _dig(raw: Mapping[str, Any], path: tuple[str, ...]) -> tuple[Any, bool]:
        cur: Any = raw
        for key in path:
            if not isinstance(cur, Mapping):
                return "", False
            cur = cur.get(key)
        return (cur if cur is not None else ""), cur is not None and cur != ""

    def _text(self, raw: Mapping[str, Any], paths: tuple[tuple[str, ...], ...]) -> str:
        for path in paths:
            value, ok = self._dig(raw, path)
            if ok and not isinstance(value, Mapping):
                return str(value)
        return ""

    def _owner(self, raw: Mapping[str, Any]) -> str:
        for path in self.owner_paths:
            value, ok = self._dig(raw, path)
            if not ok:
                continue
            if isinstance(value, Mapping):
                for key in self.owner_object_keys:
                    if value.get(key):
                        return str(value[key])
                continue
            return str(value)
        return ""

    def to_ref(self, provider: str, raw: Mapping[str, Any]) -> RepoRef:
        full_name = self._text(raw, self.full_name_paths)
        owner = self._owner(raw)
        name = self._text(raw, self.name_paths)
        if not name and full_name:
            name = full_name.rpartition("/")[2]
        if not owner and full_name:
            owner = full_name.rpartition("/")[0]
        if not full_name and owner and name:
            full_name = f"{owner}/{name}"
        return RepoRef(
            provider=provider,
            owner=owner,
            name=name,
            full_name=full_name,
            default_branch=self._text(raw, self.default_branch_paths),
            web_url=self._text(raw, self.web_url_paths),
            native_id=self._text(raw, self.native_id_paths),
        )


class FlatRepoRefMapper(RepoRefMapper):

    dialect = "github"


class GitLabRepoRefMapper(RepoRefMapper):

    dialect = "gitlab"
    full_name_paths = (("path_with_namespace",),)
    owner_paths = (("namespace", "full_path"), ("namespace", "path"))
    name_paths = (("path",), ("name",))
    owner_object_keys = ("full_path", "path")


_MAPPERS: dict[str, type[RepoRefMapper]] = {
    "github": FlatRepoRefMapper,
    "gitlab": GitLabRepoRefMapper,
    "": FlatRepoRefMapper,
}


def mapper_for(dialect: str) -> RepoRefMapper:
    return _MAPPERS.get((dialect or "").lower(), FlatRepoRefMapper)()


def normalize_repo_ref(provider: str, raw: Mapping[str, Any], dialect: str = "") -> RepoRef:
    if not isinstance(raw, Mapping):
        raise RepoRefError(f"{provider}: 建仓响应不是对象: {type(raw).__name__}")
    return mapper_for(dialect).to_ref(provider, raw)


def normalize_repo_payload(provider: str, raw: Mapping[str, Any], dialect: str = "") -> dict:
    ref = normalize_repo_ref(provider, raw, dialect)
    out = dict(raw)
    if ref.full_name:
        out.setdefault("full_name", ref.full_name)
        out["full_name"] = out["full_name"] or ref.full_name
    if ref.owner and not out.get("owner"):
        out["owner"] = ref.owner
    if ref.name and not out.get("name"):
        out["name"] = ref.name
    return out
