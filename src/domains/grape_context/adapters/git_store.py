from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

from src.domains.grape_context.core.canonical import content_hash
from src.domains.grape_context.core.manifest import manifest_hash, validate_manifest
from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.core.paths import safe_path
from src.domains.grape_context.domain.errors import ConflictError, TransientError, ValidationError
from src.domains.grape_context.domain.models import FileSet, Manifest, PublishChange, PublishedState
from src.domains.grape_context.kinds.registry import KindRegistry

ROLLING_BRANCH = "grape-context"
CONTEXT_ROOT = "grape-context"
MANIFEST_REL = "manifest.json"
# Numeric rationale: bounded read-after-merge confirmation; provisional bounds.
# <undecided: VCS default-branch visibility lag after merge>
_CONFIRM_ATTEMPTS = 5
_CONFIRM_INTERVAL_SECONDS = 1.0


class GitStoreAdapter:
    def __init__(self, kinds: KindRegistry, config=None):
        self.kinds = kinds
        self.config = config

    def _target_parts(self, target_key: str):
        from src.kernel.repo_key import parse_repo_key

        provider, owner, repo = parse_repo_key(target_key)
        if not provider or not owner or not repo:
            raise ValidationError(f"invalid target key: {target_key!r}")
        return provider, owner, repo

    def _token(self, target_key: str) -> str:
        try:
            from src.domains.mgmt.public import repo_token_with_refresh

            return repo_token_with_refresh(target_key) or ""
        except Exception:
            return ""

    def _client(self, target_key: str):
        from src.domains.runtime.vcs.api_client import VcsApiClient

        provider, owner, repo = self._target_parts(target_key)
        return VcsApiClient(provider=provider, token=self._token(target_key),
                            owner=owner, repo=repo)

    def _base_branch(self, target_key: str, client) -> str:
        configured = ""
        if self.config is not None:
            target = self.config.load(target_key)
            if target is not None:
                configured = str(getattr(target, "base_branch", "") or "").strip()
        if configured:
            return configured
        branch = client.get_default_branch()
        return str(branch or "main")

    @staticmethod
    def _rolling_branch(base_branch: str) -> str:
        return f"{ROLLING_BRANCH}/{base_branch}"

    def _get_file(self, client, path: str, ref: str) -> str | None:
        response = client.get_file(path, ref)
        if not isinstance(response, dict):
            raise TransientError(f"get_file returned invalid response for {path}")
        error = response.get("error")
        if error:
            code = response.get("status_code")
            try:
                code = int(code) if code is not None else 0
            except (TypeError, ValueError):
                code = 0
            if code in (404, 410):
                return None
            raise TransientError(
                f"get_file failed for {path}: {sanitize_error(error)}")
        if not response.get("endpoint"):
            return None
        content = response.get("content")
        return content if isinstance(content, str) else None

    def _parse_manifest(self, content: str | None) -> Manifest | None:
        if content is None or not content.strip():
            return None
        try:
            raw = json.loads(content)
        except Exception as exc:
            raise ValidationError(f"manifest is not valid JSON: {exc}") from exc
        return validate_manifest(raw, kind_versions=self.kinds.kind_versions())

    def _settings(self) -> dict:
        return (self.config.settings() if self.config is not None else {}) or {}

    def load_manifest(self, target_key: str) -> Manifest | None:
        client = self._client(target_key)
        base = self._base_branch(target_key, client)
        content = self._get_file(client, f"{CONTEXT_ROOT}/{MANIFEST_REL}", base)
        return self._parse_manifest(content)

    def load_published(self, target_key: str) -> PublishedState | None:
        client = self._client(target_key)
        base = self._base_branch(target_key, client)
        content = self._get_file(client, f"{CONTEXT_ROOT}/{MANIFEST_REL}", base)
        manifest = self._parse_manifest(content)
        if manifest is None:
            return None
        paths: set[str] = set()
        for entry in manifest.entries.values():
            paths.update(entry.files.keys())
        for agg in manifest.aggregates.values():
            paths.update(agg.files.keys())
        files = FileSet()
        ordered = sorted(paths)
        def fetch(path: str):
            return path, self._get_file(client, f"{CONTEXT_ROOT}/{path}", base)

        if len(ordered) <= 1:
            fetched = [fetch(path) for path in ordered]
        else:
            concurrency = int(self._settings().get("published_fetch_concurrency", 4) or 4)
            with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(ordered)))) as pool:
                fetched = list(pool.map(fetch, ordered))
        for path, content in fetched:
            if content is not None:
                files.files[path] = content
        return PublishedState(manifest=manifest, files=files)

    def _git(self, args: list[str], repo_key: str, token: str):
        from src.domains.runtime.engine.repogit import _run_git

        timeout = int(self._settings().get("git_timeout_seconds", 300) or 300)
        result = _run_git(args, token=token, repo_key=repo_key, timeout=timeout)
        if result is None:
            raise TransientError("git execution failed")
        if result.returncode != 0:
            err = str(result.stderr or result.stdout or "").strip()
            low = err.lower()
            if "rejected" in low or "lease" in low or "non-fast-forward" in low:
                raise ConflictError(err[:500])
            raise TransientError(err[:500] or f"git failed: {args[:3]}")
        return result

    def _try_git(self, args: list[str], repo_key: str, token: str):
        from src.domains.runtime.engine.repogit import _run_git

        timeout = int(self._settings().get("git_timeout_seconds", 300) or 300)
        return _run_git(args, token=token, repo_key=repo_key, timeout=timeout)

    def _remote_branch_sha(self, workdir: str, branch: str, repo_key: str, token: str) -> str:
        result = self._try_git(
            ["-C", workdir, "ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
            repo_key, token)
        if result is None or result.returncode != 0:
            return ""
        for line in str(result.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == f"refs/heads/{branch}":
                return parts[0]
        return ""

    @staticmethod
    def _pr_base_ref(pr: dict) -> str:
        base = pr.get("base")
        base_ref = base.get("ref") if isinstance(base, dict) else ""
        return str(base_ref or pr.get("target_branch") or pr.get("base_branch") or "")

    def _find_open_pr(self, client, branch: str, base: str):
        # <undecided: open PR page distribution; bound avoids unbounded upstream reads>
        prs = client.list_prs(state="open", head=branch, max_pages=2)
        if isinstance(prs, dict):
            if prs.get("error"):
                raise TransientError(f"list_prs failed: {prs.get('error')}")
            return None
        for pr in prs or []:
            if not isinstance(pr, dict):
                continue
            head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
            head_ref = head.get("ref") or pr.get("source_branch") or pr.get("head_branch") or ""
            if head_ref and head_ref != branch:
                continue
            base_ref = self._pr_base_ref(pr)
            if not base_ref:
                number = pr.get("number") or pr.get("iid")
                if number is None:
                    continue
                detail = client.get_pr(int(number))
                if not isinstance(detail, dict):
                    raise TransientError("get_pr returned invalid response")
                if detail.get("error"):
                    raise TransientError(f"get_pr failed: {detail.get('error')}")
                base_ref = self._pr_base_ref(detail)
            if base_ref == base:
                return pr
        return None

    def _require_base_branch(self, workdir: str, base_branch: str,
                             repo_key: str, token: str) -> None:
        expected_ref = f"refs/heads/{base_branch}"
        result = self._try_git(
            ["-C", workdir, "ls-remote", "--heads", "origin", expected_ref],
            repo_key, token)
        if result is None:
            raise TransientError("base branch check failed")
        if result.returncode != 0:
            err = str(result.stderr or result.stdout or "").strip()
            raise TransientError(f"base branch check failed: {sanitize_error(err[:500])}")
        for line in str(result.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == expected_ref:
                return
        raise ValidationError(f"base branch does not exist: {base_branch}")

    def _confirm_default_manifest(self, client, base_branch: str,
                                  manifest: Manifest) -> None:
        expected = manifest_hash(manifest)
        last_error: Exception | None = None
        for attempt in range(_CONFIRM_ATTEMPTS):
            try:
                content = self._get_file(client, f"{CONTEXT_ROOT}/{MANIFEST_REL}",
                                         base_branch)
                last_error = None
            except Exception as exc:
                content = None
                last_error = exc
            if content:
                try:
                    parsed = validate_manifest(
                        json.loads(content), kind_versions=self.kinds.kind_versions())
                    if parsed is not None and manifest_hash(parsed) == expected:
                        return
                except Exception:
                    pass
            if attempt < _CONFIRM_ATTEMPTS - 1:
                time.sleep(_CONFIRM_INTERVAL_SECONDS)
        if last_error is not None:
            raise TransientError(
                f"base branch manifest confirmation failed: {sanitize_error(last_error)}")
        raise ConflictError("base branch manifest was not confirmed")

    @staticmethod
    def _assert_safe_context_tree(workdir: str) -> str:
        root = os.path.join(workdir, CONTEXT_ROOT)
        if os.path.islink(root):
            raise ValidationError("context root must not be a symlink")
        if os.path.exists(root) and not os.path.isdir(root):
            raise ValidationError("context root must be a directory")
        if not os.path.isdir(root):
            return root
        for base, dirs, names in os.walk(root, followlinks=False):
            for name in list(dirs) + list(names):
                full = os.path.join(base, name)
                if os.path.islink(full):
                    raise ValidationError("context tree must not contain symlinks")
        return root

    def _read_context_files(self, workdir: str) -> FileSet:
        root = self._assert_safe_context_tree(workdir)
        files = FileSet()
        if not os.path.isdir(root):
            return files
        for base, _dirs, names in os.walk(root):
            for name in names:
                full = os.path.join(base, name)
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                if rel == MANIFEST_REL:
                    continue
                try:
                    with open(full, encoding="utf-8") as handle:
                        files.files[rel] = handle.read()
                except Exception:
                    continue
        return files

    @staticmethod
    def _read_local_file(workdir: str, path: str) -> str | None:
        full = os.path.join(workdir, *safe_path(path).split("/"))
        if not os.path.isfile(full) or os.path.islink(full):
            return None
        try:
            with open(full, encoding="utf-8") as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    def _check_base_change(self, workdir: str, change: PublishChange) -> None:
        content = self._read_local_file(workdir, f"{CONTEXT_ROOT}/{MANIFEST_REL}")
        current = self._parse_manifest(content)
        current_hash = manifest_hash(current) if current is not None else ""
        base_hash = str(change.base_manifest_hash or "")
        if current_hash != base_hash:
            raise ConflictError("base manifest changed")
        if change.base_aggregate_input_hash:
            kind_name = change.aggregate_kind
            if not kind_name:
                raise ConflictError("aggregate kind missing")
            existing = current.aggregates.get(kind_name) if current is not None else None
            current_input = existing.input_hash if existing is not None else content_hash([])
            if current_input != change.base_aggregate_input_hash:
                raise ConflictError("aggregate input changed")

    def publish(self, target_key: str, change: PublishChange) -> PublishedState:
        from src.domains.runtime.engine.repogit import clone_url_for

        token = self._token(target_key)
        client = self._client(target_key)
        base = self._base_branch(target_key, client)
        rolling_branch = self._rolling_branch(base)
        try:
            clone_url = clone_url_for(target_key)
        except Exception as exc:
            raise TransientError(f"clone URL unavailable: {exc}") from exc
        workdir = tempfile.mkdtemp(prefix="grape-context-")
        try:
            self._git(["init", workdir], target_key, token)
            self._git(["-C", workdir, "remote", "add", "origin", clone_url], target_key, token)
            self._require_base_branch(workdir, base, target_key, token)
            self._git(["-C", workdir, "fetch", "--no-tags", "origin", base],
                      target_key, token)
            self._git(["-C", workdir, "checkout", "-B", "__grape_context_work", "FETCH_HEAD"],
                      target_key, token)
            self._assert_safe_context_tree(workdir)
            self._check_base_change(workdir, change)
            rolling_sha = self._remote_branch_sha(workdir, rolling_branch, target_key, token)
            open_pr = self._find_open_pr(client, rolling_branch, base)
            if rolling_sha and open_pr is not None:
                self._git(
                    ["-C", workdir, "fetch", "--no-tags", "origin",
                     f"{rolling_branch}:refs/remotes/origin/{rolling_branch}"],
                    target_key, token)
                shutil.rmtree(os.path.join(workdir, CONTEXT_ROOT), ignore_errors=True)
                self._try_git(
                    ["-C", workdir, "checkout", f"refs/remotes/origin/{rolling_branch}",
                     "--", CONTEXT_ROOT], target_key, token)
            self._assert_safe_context_tree(workdir)
            root = os.path.join(workdir, CONTEXT_ROOT)
            os.makedirs(root, exist_ok=True)
            for logical, content in change.files.files.items():
                rel = safe_path(logical)
                dest = os.path.join(root, *rel.split("/"))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(content)
            manifest_path = os.path.join(root, MANIFEST_REL)
            with open(manifest_path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(change.manifest.to_dict(), ensure_ascii=False,
                                        indent=2, sort_keys=True) + "\n")
            self._git(["-C", workdir, "add", "-A", CONTEXT_ROOT], target_key, token)
            self._git(["-c", "user.name=grape-context",
                       "-c", "user.email=grape-context@local",
                       "-C", workdir, "commit", "--allow-empty",
                       "-m", "chore(grape-context): publish context"], target_key, token)
            if rolling_sha:
                self._git(
                    ["-C", workdir, "push",
                     f"--force-with-lease=refs/heads/{rolling_branch}:{rolling_sha}",
                     "origin", f"HEAD:refs/heads/{rolling_branch}"], target_key, token)
            else:
                self._git(["-C", workdir, "push", "origin",
                           f"HEAD:refs/heads/{rolling_branch}"], target_key, token)
            if open_pr is None:
                resp = client.create_pr(
                    title="grape-context: publish context",
                    head=rolling_branch, base=base,
                    body="Update generated context files.")
                if isinstance(resp, dict) and resp.get("error"):
                    raise ConflictError(f"create_pr failed: {resp.get('error')}")
                pr_number = (resp or {}).get("number") or (resp or {}).get("iid")
            else:
                pr_number = open_pr.get("number") or open_pr.get("iid")
            if pr_number is None:
                raise ConflictError("pull request number unavailable")
            merge_resp = client.merge_pr(int(pr_number))
            if isinstance(merge_resp, dict) and merge_resp.get("error"):
                raise ConflictError(f"merge_pr failed: {merge_resp.get('error')}")
            self._confirm_default_manifest(client, base, change.manifest)
            files = self._read_context_files(workdir)
            return PublishedState(manifest=change.manifest, files=files)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
