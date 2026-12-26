from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys

LEGACY_MODULE_ALIASES = {
    "src.config": "src.kernel.config",
    "src.featured_order": "src.kernel.featured_order",
    "src.help_docs_sync": "src.kernel.help_docs_sync",
    "src.help_page_gen": "src.kernel.help_page_gen",
    "src.localfs": "src.kernel.localfs",
    "src.lock": "src.kernel.lock",
    "src.mysql_compat": "src.kernel.mysql_compat",
    "src.outbound_ledger": "src.kernel.outbound_ledger",
    "src.prompt_builder": "src.kernel.prompt_builder",
    "src.repo": "src.kernel.repo",
    "src.repo_cleanup": "src.kernel.repo_cleanup",
    "src.repo_key": "src.kernel.repo_key",
    "src.repo_migrate": "src.kernel.repo_migrate",
    "src.scene_custom_env": "src.kernel.scene_custom_env",
    "src.service_diagnostics": "src.kernel.service_diagnostics",
    "src.id_gen": "src.kernel.id_gen",
    "src.session_manager": "src.kernel.session_manager",
    "src.token_resolver": "src.kernel.token_resolver",
    "src.token_service": "src.kernel.token_service",
    "src.worker_package": "src.kernel.worker_package",
}


class _LegacyAliasLoader(importlib.abc.Loader):

    def __init__(self, target: str) -> None:
        self._target = target

    def create_module(self, spec):
        return None

    def exec_module(self, module) -> None:
        target = importlib.import_module(self._target)
        sys.modules[module.__name__] = target


class _LegacyAliasFinder(importlib.abc.MetaPathFinder):

    def find_spec(self, fullname, path=None, target=None):
        alias = LEGACY_MODULE_ALIASES.get(fullname)
        if alias is None:
            return None
        return importlib.util.spec_from_loader(fullname, _LegacyAliasLoader(alias))


def _install_legacy_aliases() -> None:
    if any(isinstance(finder, _LegacyAliasFinder) for finder in sys.meta_path):
        return
    sys.meta_path.append(_LegacyAliasFinder())


_install_legacy_aliases()
