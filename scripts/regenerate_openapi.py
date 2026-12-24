import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault(
    "DEVOPS_DB_PATH",
    os.path.join(tempfile.gettempdir(), "grape_openapi_regen.db"),
)
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.api.openapi import (
    contract_command_groups,
    custom_openapi,
    write_contract_integrity_baseline,
)
from src.domains.contracts import deprecation as contract_gate
from src.kernel.help_page_gen import write_contract_baseline, write_openapi_contract
from src.api.main import app


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Regenerate OpenAPI contract artifacts")
    parser.add_argument("--help-path", default=None, help="overwrite help/api/openapi.json path")
    parser.add_argument("--static-path", default=None, help="overwrite static/openapi.json path")
    parser.add_argument(
        "--update-baseline", action="store_true",
        help="rewrite help/api/openapi-baseline.json from the current contract "
             "(after intentional endpoint changes); requires --reason; "
             "no contract artifacts written in this mode")
    parser.add_argument(
        "--reason", default="",
        help="contract change note recorded into help/api/openapi-baseline.json "
             "(required with --update-baseline)")
    parser.add_argument(
        "--release-snapshot", action="store_true",
        help="freeze the current rendered contract as the next released snapshot "
             "contracts/released/{version}.json (release_index = max existing + 1; "
             "release-time action, snapshots are frozen and must never be "
             "rewritten; Issue #2837 deprecation observation window basis)")
    args = parser.parse_args(argv)

    if args.release_snapshot:
        schema = custom_openapi(app)
        snapshot = contract_gate.write_released_snapshot(schema)
        print(f"OpenAPI: released snapshot frozen -> contracts/released/{snapshot['version']}.json")
        print(f"  release_index={snapshot['release_index']} "
              f"version={snapshot['version']} paths={len(snapshot['paths'])}")
        return 0

    if args.update_baseline:
        reason = " ".join((args.reason or "").split())
        if not reason:
            print("OpenAPI: --update-baseline requires --reason <contract change note>",
                  file=sys.stderr)
            print("  describe what intentionally changed (endpoints) so the "
                  "baseline stays auditable", file=sys.stderr)
            return 2
        schema = custom_openapi(app, check_baseline=False)
        from src.api import openapi_merge
        from src.api.grape_server import app as mgmt_app
        production = openapi_merge.compose_contract(mgmt_app)
        legacy_groups = contract_command_groups(schema)
        prod_groups = contract_command_groups(production)
        if prod_groups != legacy_groups:
            print("OpenAPI: merged contract groups differ from legacy render "
                  f"(missing={sorted(legacy_groups - prod_groups)}, "
                  f"extra={sorted(prod_groups - legacy_groups)}) — refusing to "
                  "re-baseline: a peer process failed to render or the process "
                  "role is not the management entry", file=sys.stderr)
            return 2
        try:
            released = contract_gate.latest_released_snapshot()
        except RuntimeError as e:
            print(f"OpenAPI: released snapshot unreadable — refusing to re-baseline: {e}",
                  file=sys.stderr)
            return 2
        if released is not None:
            gate_errors = []
            for _schema in (schema, production):
                gate_errors.extend(contract_gate.check_deprecation_gate(
                    _schema.get("paths") or {}, released["paths"],
                    contract_gate.current_release_index()))
            gate_errors = list(dict.fromkeys(gate_errors))
            if gate_errors:
                print("OpenAPI: deprecation observation window gate FAILED — "
                      "refusing to re-baseline (Issue #2837挂牌→观察→删除纪律; "
                      "--reason cannot bypass it):", file=sys.stderr)
                for e in gate_errors:
                    print(f"  - {e}", file=sys.stderr)
                return 2
        data = write_contract_baseline(schema, change_reason=reason)
        print("OpenAPI: baseline updated -> help/api/openapi-baseline.json")
        print(f"  endpoint_count={data['endpoint_count']} "
              f"change_reason={data['change_reason']}")
        integrity = write_contract_integrity_baseline(production, change_reason=reason)
        print("OpenAPI: integrity baseline updated -> contracts/openapi_baseline.json")
        print(f"  endpoint_count={integrity['endpoint_count']} "
              f"groups={len(integrity['groups'])} change_reason={integrity['change_reason']}")
        return 0

    schema = custom_openapi(app)
    n = write_openapi_contract(schema, help_path=args.help_path, static_path=args.static_path)
    print(f"OpenAPI: contract dumped ({n} paths)")
    from src.kernel.help_page_gen import OPENAPI_HELP_PATH, OPENAPI_STATIC_PATH
    print(f"  -> {args.help_path or OPENAPI_HELP_PATH}")
    print(f"  -> {args.static_path or OPENAPI_STATIC_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
