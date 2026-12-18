"""重生成 OpenAPI 契约（帮助 | api-docs-standardization-design.md P0 R1）。

把当前代码的对外安全路由契约落盘两份：
- help/api/openapi.json      （规范副本）
- src/api/frontend/shell/openapi.json（固定下载 URL /static/openapi.json）

用法：
    python scripts/regenerate_openapi.py [--help-path PATH] [--static-path PATH]
    python scripts/regenerate_openapi.py --release-snapshot
                                          # 发布时冻结 contracts/released/{version}.json
                                          # （弃用期观察期判定基准，release_index 单调）
    python scripts/regenerate_openapi.py --update-baseline --reason "契约变更说明"
                                          # 有意增删端点后重写契约基线（reason 必填留痕；
                                          # 写基线前先过弃用期观察期门禁，reason 不能绕过）

不启动服务、不跑 lifespan，仅复用 custom_openapi 渲染，DB 走临时 sqlite 测试库。
"""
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
        # Issue #2837：发布冻结——渲染当前契约并冻结为下一发布快照
        # （release_index 单调递增；观察期删侧判定以这些不可变快照为基准）
        schema = custom_openapi(app)
        snapshot = contract_gate.write_released_snapshot(schema)
        print(f"OpenAPI: released snapshot frozen -> contracts/released/{snapshot['version']}.json")
        print(f"  release_index={snapshot['release_index']} "
              f"version={snapshot['version']} paths={len(snapshot['paths'])}")
        return 0

    if args.update_baseline:
        # 基线重生成：变更说明必填——缺省拒绝，防门禁静默重定基
        reason = " ".join((args.reason or "").split())
        if not reason:
            print("OpenAPI: --update-baseline requires --reason <contract change note>",
                  file=sys.stderr)
            print("  describe what intentionally changed (endpoints) so the "
                  "baseline stays auditable", file=sys.stderr)
            return 2
        # Issue #4362（基线重定基自锁修复）：update-baseline 是「有意变更后重新定基」的
        # 唯一通道，此处不得再做 baseline 校验（否则新增端点 → gate 拒 → 永远定不了基，
        # 门禁自锁；删侧观察期门禁在下方 check_deprecation_gate 仍然全量执行，纪律不失）。
        schema = custom_openapi(app, check_baseline=False)
        # 组级完整性基线（contracts/openapi_baseline.json）的判定对象是四进程合并契约
        # （enforce_contract_integrity 作用在 compose_contract 之后），不是 legacy 全量
        # 渲染：legacy 还含只挂单进程的端点（/api/tasks/commit-binding 网关落 worker，
        # 合并契约不含它）。按 legacy 口径写基线，生产门禁恒差这些端点。
        from src.api import openapi_merge
        from src.api.grape_server import app as mgmt_app
        production = openapi_merge.compose_contract(mgmt_app)
        # compose 在 peer 渲染失败时 fail-open 少并进程（只 WARNING）——此时写基线等于
        # 把门禁判定基准降小。组集合由 legacy 全量渲染给出，少组即拒绝。
        legacy_groups = contract_command_groups(schema)
        prod_groups = contract_command_groups(production)
        if prod_groups != legacy_groups:
            print("OpenAPI: merged contract groups differ from legacy render "
                  f"(missing={sorted(legacy_groups - prod_groups)}, "
                  f"extra={sorted(prod_groups - legacy_groups)}) — refusing to "
                  "re-baseline: a peer process failed to render or the process "
                  "role is not the management entry", file=sys.stderr)
            return 2
        # Issue #2837：写基线前先过删侧观察期门禁——与 scripts/check-openapi-
        # endpoints.py --update-baseline 走同一个 check_deprecation_gate，
        # --reason 自由文本说明不得成为绕过观察期的第二条放行口
        # （基准 = release_index 最大的已发布冻结快照）。
        try:
            released = contract_gate.latest_released_snapshot()
        except RuntimeError as e:
            print(f"OpenAPI: released snapshot unreadable — refusing to re-baseline: {e}",
                  file=sys.stderr)
            return 2
        if released is not None:
            # 两份基线各自按自身端点集判删侧（legacy 全量 / 生产合并），
            # 任一份出现未挂牌删除都拒绝，写哪份都不能绕过观察期。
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
        # 组级完整性基线（contracts/openapi_baseline.json）同一通道重定基：
        # contract_integrity() 的判定基准，端点有意增删必须同步，否则门禁恒红（QA G-5）。
        # 取生产合并契约而非 legacy 渲染——见上方口径说明。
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