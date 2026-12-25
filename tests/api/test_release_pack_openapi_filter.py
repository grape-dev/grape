import importlib.util
import os
import sys
import tarfile
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))

_SCRIPT = os.path.join(str(_REPO_ROOT), "scripts", "release_pack.py")
_spec = importlib.util.spec_from_file_location("release_pack", _SCRIPT)
rp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rp)

SHELL_OPENAPI = "src/api/frontend/shell/openapi.json"


def test_tar_filter_excludes_generated_help_openapi_json():
    assert rp._tar_filter(tarfile.TarInfo("help/api/openapi.json")) is None


def test_tar_filter_keeps_checked_in_shell_openapi_json():
    ti = rp._tar_filter(tarfile.TarInfo(SHELL_OPENAPI))
    assert ti is not None and ti.name == SHELL_OPENAPI


def test_tar_filter_keeps_normal_files():
    for name in ("src/api/frontend/shell/js/app.js", "src/api/main.py",
                 "src/kernel/help_page_gen.py", "help/api/usage.md"):
        ti = rp._tar_filter(tarfile.TarInfo(name))
        assert ti is not None and ti.name == name


def test_packed_tar_filters_generated_but_keeps_checked_in_copy(tmp_path):
    src_dir = tmp_path / "tree"
    (src_dir / "src/api/frontend/shell").mkdir(parents=True)
    (src_dir / "help/api").mkdir(parents=True)
    (src_dir / "help/api/openapi.json").write_text("{}", encoding="utf-8")
    (src_dir / SHELL_OPENAPI).write_text("{}", encoding="utf-8")
    (src_dir / "src/api/frontend/shell/js").mkdir(parents=True)
    (src_dir / "src/api/frontend/shell/js/app.js").write_text("// js", encoding="utf-8")
    (src_dir / "help/api/usage.md").write_text("# md", encoding="utf-8")

    out = tmp_path / "pkg.tar.gz"
    rp.make_subtar_gz(str(src_dir), str(out))
    with tarfile.open(out, "r:gz") as tar:
        names = tar.getnames()
    assert "help/api/openapi.json" not in names, f"生成物不该入包: {names}"
    assert SHELL_OPENAPI in names, f"入库契约副本必须入包: {names}"
    assert "src/api/frontend/shell/js/app.js" in names


def test_backend_file_items_include_contracts_dir():
    items = rp._backend_file_items()
    arcnames = {arc for _src, arc in items}
    assert "contracts" in arcnames, f"后端包未纳入 contracts/: {sorted(arcnames)}"


def test_assert_contracts_ready_passes_on_repo():
    rp.assert_contracts_ready(_REPO_ROOT)


def test_contracts_required_files_share_single_source():
    from src.domains.contracts.registry_files import CONTRACTS_REQUIRED_FILES

    assert rp.CONTRACTS_REQUIRED_FILES == CONTRACTS_REQUIRED_FILES
    assert "contracts/openapi_baseline.json" in CONTRACTS_REQUIRED_FILES
    assert "contracts/required_operations.json" in CONTRACTS_REQUIRED_FILES


def test_assert_contracts_ready_fatal_when_registry_missing(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        rp.assert_contracts_ready(tmp_path)
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "[FATAL]" in out
    assert "deprecated_endpoints.json" in out


def test_assert_contracts_ready_fatal_when_released_empty(tmp_path, capsys):
    import pytest

    contracts = tmp_path / "contracts"
    (contracts / "released").mkdir(parents=True)
    for name in ("deprecated_endpoints.json", "deprecated_exemptions.json",
                 "openapi_baseline.json", "required_operations.json"):
        (contracts / name).write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        rp.assert_contracts_ready(tmp_path)
    assert exc.value.code == 1
    assert "[FATAL]" in capsys.readouterr().out
