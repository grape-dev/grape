#!/usr/bin/env python3
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import src.kernel.help_docs_sync as help_docs_sync

DEFAULT_BASELINE = os.path.join("help", "api", "openapi-baseline.json")


def _baseline_errors(path: str, require: bool) -> list:
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                f.read(1)
        except OSError as e:
            return [f"docs face baseline unreadable: {path}: {e}"]
        return []
    if require:
        return [
            f"docs face baseline missing: {path} — help/api must keep the "
            "checked-in contract snapshot (same file as check-openapi-endpoints.py;"
            " pass the correct --baseline path or commit the snapshot)"]
    return []


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="CI docs face gate: deprecation doc annotation + baseline "
                    "guard (Issue #2837; shares src.kernel.help_docs_sync.py "
                    "with the pytest gate)")
    parser.add_argument(
        "--baseline", default=DEFAULT_BASELINE,
        help="checked-in contract baseline snapshot the docs face must ship with")
    parser.add_argument(
        "--require-baseline", action="store_true",
        help="fail when the baseline file is missing/unreadable (CI must set this "
             "so the shared checked-in baseline can never be silently dropped; "
             "version-diff itself runs in check-openapi-endpoints.py)")
    args = parser.parse_args(argv)

    errors = _baseline_errors(args.baseline, args.require_baseline)

    from src.domains.contracts.deprecation import deprecated_doc_annotation_errors
    errors += deprecated_doc_annotation_errors()

    missing, extra = help_docs_sync.compare()
    drift = ([f"契约有、文档缺: {m.upper()} {p} ({op_id})"
              for m, p, op_id in missing]
             + [f"文档有、契约无（疑似已下线）: {m.upper()} {p}" for m, p in extra])

    if errors:
        print("FAIL: docs face deprecation/baseline check failed:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        print(
            "  fix: 挂牌端点须在 help/api 与 docs/openapi 两处同步标注 "
            "Deprecated + 替代端点（contracts/deprecated_endpoints.json 的 "
            "replacement 路径须出现在块内）；基线快照须随仓携带。", file=sys.stderr)
        return 1

    if drift:
        print(f"WARN: #2420 docs<->contract sync drift (not gating on arch line "
              f"until #2420 converges; owned by tests/api/test_api_docs_sync.py): "
              f"missing={len(missing)}, extra={len(extra)}", file=sys.stderr)
    print("OK: docs face deprecation/baseline check passed "
          f"(baseline={args.baseline}, deprecated=0)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
