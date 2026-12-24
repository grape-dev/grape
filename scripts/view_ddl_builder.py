import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.kernel.domain_views import (
    IDENT_RE,
    ViewDDLError,
    build_view_ddl,
    check_ident,
)

__all__ = ["IDENT_RE", "ViewDDLError", "build_view_ddl", "check_ident"]
