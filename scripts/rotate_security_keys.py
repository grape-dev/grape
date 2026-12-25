"""安全密钥轮换 CLI（Grape 内置 security_rotation 组件的命令行入口）。

用法：
    python scripts/rotate_security_keys.py --status [--json]
    python scripts/rotate_security_keys.py --rotate [DOMAIN] [--dry-run]
    python scripts/rotate_security_keys.py --prune [DOMAIN] [--dry-run]
    python scripts/rotate_security_keys.py --run-due [--dry-run]
    python scripts/rotate_security_keys.py --import-db [--config <security.json>] [--dry-run] [--force]
python scripts/rotate_security_keys.py --preflight [--config <security.json>] [--json]
    可选：--now <ISO UTC 或 epoch 秒>、--config <security.json 路径>

DOMAIN ∈ jwt / admin_jwt / llm_broker；`--rotate` / `--prune` 省略 DOMAIN 时作用于
全部域（未配置轮换池的域跳过）。退出码：0 成功（含 no-op / fail-safe 跳过 / dry-run）；
1 轮换/配置/写入错误；2 参数错误。输出永不包含 secret 值（只显示 kid / 时间 / 状态）。

mode 行为：`--run-due` 在 enabled=true 但 mode 未声明/非法时报错退出 1；`--rotate` /
`--prune` 在 mode 非法时报错，未声明时按单机原子，shared 时先抢 DB leader 锁并走
两阶段（leader 忙/DB 异常 fail-safe 跳过并退出 0）。独立 CLI 进程所有动作（含只读
status/preflight/dry-run 与 `--import-db`）先经 `src.api.contracts_wiring.ensure_bound()`
绑定 kernel ports——密钥环存储统一走 MgmtService 契约，需要端口装配；绑定失败明确报错
退出 1。`--status` / `--dry-run` / 无待办 prune 仍不加锁、不写、不等待。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.kernel import security_rotation as rot  # noqa: E402


class _UsageError(Exception):
    pass


class _PortBindError(rot.RotationError):
    pass


def _ensure_kernel_ports() -> None:
    """独立 CLI 进程补齐 kernel port 装配。

    密钥环存储经 MgmtService 契约读取，依赖 kernel 端口；因此所有 CLI 动作
    （含只读 status/preflight/dry-run 与 --import-db）在读写前都必须先绑定。
    参考 branch_guard：不在模块 import 期绑定，由每次 CLI 调用显式执行（幂等）。
    """
    from src.api import contracts_wiring
    contracts_wiring.ensure_bound()


def _ensure_ports_required() -> None:
    """所有 CLI 动作执行前绑定 kernel ports；失败明确报错（由 main 转非 0）。"""
    try:
        _ensure_kernel_ports()
    except Exception as e:  # noqa: BLE001 - 绑定失败必须转成明确 CLI 错误
        raise _PortBindError(
            f"密钥环读写需要 kernel ports，但端口装配失败：{type(e).__name__}: {e}；"
            "请确认可加载 src.api.contracts_wiring 且端口/DB 可用（ensure_bound 需成功）"
        ) from e


def _needs_local_admin(args) -> bool:
    """仅写/DDL 命令进入本地运维权限上下文；status/preflight/dry-run 只读不提升权限。"""
    if getattr(args, "dry_run", False):
        return False
    if getattr(args, "status", False) or getattr(args, "preflight", False):
        return False
    return bool(getattr(args, "import_db", False)
                or args.rotate is not None or args.prune is not None
                or args.run_due)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rotate_security_keys.py",
        description="Grape security.json 密钥轮换（jwt / admin_jwt / llm_broker）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true",
                       help="查看各域轮换状态（不写配置、不泄露 secret）")
    group.add_argument("--rotate", nargs="?", const="*", metavar="DOMAIN",
                       help="立即轮换指定域；省略 DOMAIN 时轮换所有已配置池的域")
    group.add_argument("--prune", nargs="?", const="*", metavar="DOMAIN",
                       help="清理 retire_after 已到期且非 current 的 key；省略 DOMAIN 时全部域")
    group.add_argument("--run-due", action="store_true",
                       help="执行到期自动轮换 + prune（受 key_rotation.enabled/域开关约束）")
    group.add_argument("--import-db", action="store_true", dest="import_db",
                       help="首次部署：把 --config/security.json 加密导入 grape_t_security_keyring（之后以 DB 为真源）")
    group.add_argument("--preflight", action="store_true",
                       help="只读配置检查报告（凭据/JWT/admin/llm_broker/轮换/DB 存储），不写配置不输出密钥")
    parser.add_argument("--now", default=None,
                        help="固定当前时间（ISO UTC 如 2026-01-01T00:00:00Z 或 epoch 秒），用于演练")
    parser.add_argument("--dry-run", action="store_true",
                        help="只计算并输出将发生的变更，不写配置/不写备份")
    parser.add_argument("--config", default=None,
                        help="security.json 路径（默认 security_config.get_security_config_path()）")
    parser.add_argument("--force", action="store_true",
                        help="配合 --import-db：DB 已有不同内容时显式覆盖（默认拒绝，防旧文件回滚新密钥）")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="以 JSON 输出")
    return parser


def _domains_for(spec: str) -> list[str]:
    if spec == "*":
        return list(rot.DOMAINS)
    if spec not in rot.DOMAINS:
        raise _UsageError(
            f"未知域：{spec!r}（支持 {' / '.join(rot.DOMAINS)}）")
    return [spec]


def _run(args) -> dict:
    if not (args.status or args.run_due or args.rotate is not None
            or args.prune is not None or getattr(args, "import_db", False)
            or getattr(args, "preflight", False)):
        raise _UsageError(
            "需要指定动作：--status / --rotate [DOMAIN] / --prune [DOMAIN] / --run-due / --import-db / --preflight")
    # C3：CLI 轮换/prune/run-due 写操作通过审计桥落 audit_logs（trigger=cli）。
    try:
        from src.kernel.security_audit import register_writer as _register_audit
        from src.domains.mgmt.auth.audit import log_audit as _log_audit
        _register_audit(_log_audit)
    except Exception:
        pass
    try:
        now_dt = rot._coerce_now(args.now)
    except rot.RotationError as e:
        raise _UsageError(str(e)) from e

    # CS5-16：所有动作都可能经 MgmtService 契约读/写密钥环（含只读 status/preflight/dry-run
    # 与 --import-db），先统一绑定 kernel ports；失败明确退出 1，不再静默回退文件版配置。
    _ensure_ports_required()

    if getattr(args, "preflight", False):
        from src.kernel import security_config as sc
        if args.config:
            sc._SECURITY_CONFIG_PATH = args.config
            sc.reload()
        return _preflight_report()

    if getattr(args, "import_db", False):
        from src.kernel import security_keyring_store as store
        out = store.bootstrap_from_file(
            args.config, dry_run=bool(args.dry_run), force=bool(args.force))
        if not args.dry_run:
            try:
                from src.domains.mgmt.auth.audit import log_audit
                log_audit("security_keyring_import", detail={
                    "applied": bool(out.get("applied")),
                    "already_present": bool(out.get("already_present")),
                    "force": bool(args.force),
                    "table": store.TABLE_NAME,
                })
            except Exception:
                pass
            try:
                from src.kernel import security_rotation_metrics as _m
                _m.record_keyring_write("import_db")
            except Exception:
                pass
        return out

    if args.status:
        return rot.rotation_status(now=now_dt, config_path=args.config)

    if args.run_due:
        return rot.run_due_rotations(
            now=now_dt, dry_run=args.dry_run, config_path=args.config,
            trigger="cli")

    if args.rotate is not None:
        domains = _domains_for(args.rotate)
        if args.rotate == "*":
            st = rot.rotation_status(now=now_dt, config_path=args.config)
            if not st.get("mode_valid"):
                raise rot.RotationError(st.get("mode_error") or "key_rotation.mode 非法")
            if not st.get("config_exists"):
                raise rot.RotationError(
                    f"security 配置不存在：{st.get('config_path')}")
            for domain in domains:
                err = (st["domains"].get(domain) or {}).get("error")
                if err:
                    raise rot.RotationError(f"{domain} 配置错误：{err}")
            configured = [
                d for d in domains if (st["domains"].get(d) or {}).get("configured")]
            if not configured:
                raise rot.RotationError(
                    "没有任何域配置了 config 轮换池（secret_keys）；--rotate 未执行")
            results = {}
            for domain in domains:
                if domain not in configured:
                    results[domain] = {
                        "ok": True, "domain": domain, "action": "skipped",
                        "skipped_reason": "pool_not_configured",
                        "changed": False, "applied": False,
                        "dry_run": bool(args.dry_run),
                        "now": rot._iso(now_dt),
                    }
                    continue
                results[domain] = rot.rotate_domain(
                    domain, now=now_dt, dry_run=args.dry_run, config_path=args.config,
                    trigger="cli")
            return {"ok": True, "action": "rotate", "now": rot._iso(now_dt),
                    "dry_run": bool(args.dry_run), "domains": results}
        return rot.rotate_domain(
            domains[0], now=now_dt, dry_run=args.dry_run, config_path=args.config,
            trigger="cli")

    domains = _domains_for(args.prune)
    if args.prune == "*":
        results = {
            domain: rot.prune_domain(
                domain, now=now_dt, dry_run=args.dry_run, config_path=args.config,
                trigger="cli")
            for domain in domains
        }
        return {"ok": True, "action": "prune", "now": rot._iso(now_dt),
                "dry_run": bool(args.dry_run), "domains": results}
    return rot.prune_domain(
        domains[0], now=now_dt, dry_run=args.dry_run, config_path=args.config,
        trigger="cli")


# ─────────────────────────── 人类可读输出（无 secret） ───────────────────────────

def _print_status(payload: dict) -> None:
    print(f"config: {payload['config_path']} (exists={payload['config_exists']} "
          f"storage={payload.get('storage', 'file')})")
    print(f"rotation: enabled={payload['enabled']} mode={payload.get('mode')!r} "
          f"armed={payload.get('armed')} "
          f"propagation_seconds={payload.get('propagation_seconds')} "
          f"check_interval_minutes={payload['check_interval_minutes']} now={payload['now']}")
    if payload.get("mode_error"):
        print(f"mode_error: {payload['mode_error']}")
    for warning in payload.get("warnings") or []:
        print(f"warning: {warning}")
    if payload.get("shared_backend_warning"):
        print(f"WARNING: {payload['shared_backend_warning']}")
    if payload.get("leader_lock"):
        print(f"leader_lock: key={payload['leader_lock'].get('key')} "
              f"ttl={payload['leader_lock'].get('ttl')}")
    for domain in rot.DOMAINS:
        s = payload["domains"][domain]
        parts = [
            f"state={s.get('state')}",
            f"enabled={s.get('enabled')}",
            f"armed={s.get('armed')}",
            f"configured={s.get('configured')}",
            f"current={s.get('kid_current') or '-'}",
            f"last={s.get('last_rotated_at') or '-'}",
            f"next={s.get('next_rotation_at') or '-'}",
            f"due={s.get('due')}",
        ]
        if s.get("env_fallback"):
            parts.append("env_fallback=true")
        if s.get("pending"):
            parts.append(
                f"pending_kid={s.get('pending_kid') or '-'} "
                f"pending_since={s.get('pending_since') or '-'}")
        if s.get("retirable"):
            parts.append("retirable=" + ",".join(s["retirable"]))
        if s.get("retire_after"):
            parts.append("retire_after=" + json.dumps(s["retire_after"], ensure_ascii=False))
        if s.get("pending_error"):
            parts.append("pending_error=" + str(s["pending_error"]))
        if s.get("grace_ttl_error"):
            parts.append("grace_ttl_error=" + str(s["grace_ttl_error"]))
        if s.get("error"):
            parts.append("error=" + str(s["error"]))
        print(f"- {domain}: " + " ".join(parts))


def _leader_line(leader: dict | None) -> str:
    if not leader:
        return ""
    if leader.get("required"):
        return (f"leader={'acquired' if leader.get('acquired') else 'unavailable'}"
                f" ttl={leader.get('ttl')}")
    return "leader=none"


def _print_rotate_one(domain: str, r: dict) -> None:
    if r.get("action") == "skipped":
        print(f"- {domain}: skipped ({r.get('skipped_reason')}) "
              f"{_leader_line(r.get('leader'))}".rstrip())
        return
    prefix = "[dry-run] " if r.get("dry_run") else ""
    if r.get("action") == "pending":
        print(f"- {domain}: {prefix}pending kid={r.get('pending_kid')} "
              f"since={r.get('pending_since')} current={r.get('kid_current')} "
              f"waiting propagation {_leader_line(r.get('leader'))}".rstrip())
        return
    phase = ""
    if r.get("mode") == "shared":
        phase = ("staged+finalized " if r.get("staged") and r.get("finalized")
                 else "finalized " if r.get("finalized") else "")
    print(f"- {domain}: {prefix}{phase}rotated {r.get('old_kid')} -> {r.get('new_kid')} "
          f"current={r.get('kid_current')} last={r.get('last_rotated_at')} "
          f"next={r.get('next_rotation_at')} backup={r.get('backup_path') or '-'} "
          f"{_leader_line(r.get('leader'))}".rstrip())
    if r.get("retire_after"):
        print(f"  retire_after={json.dumps(r['retire_after'], ensure_ascii=False)}")
    if r.get("reload_error"):
        print(f"  warning: reload failed: {r['reload_error']}")


def _print_rotate(payload: dict) -> None:
    if "domains" in payload:
        print(f"rotate (dry_run={payload['dry_run']} now={payload['now']}):")
        for domain, r in payload["domains"].items():
            _print_rotate_one(domain, r)
    else:
        _print_rotate_one(payload["domain"], payload)


def _print_prune_one(domain: str, r: dict) -> None:
    prefix = "[dry-run] " if r.get("dry_run") else ""
    if r.get("action") == "skipped":
        print(f"- {domain}: skipped ({r.get('skipped_reason')}) "
              f"{_leader_line(r.get('leader'))}".rstrip())
        return
    if not r.get("changed"):
        print(f"- {domain}: nothing to prune current={r.get('kid_current') or '-'} "
              f"{_leader_line(r.get('leader'))}".rstrip())
        return
    print(f"- {domain}: {prefix}pruned {','.join(r.get('pruned') or [])} "
          f"kept={','.join(r.get('kept') or [])} current={r.get('kid_current') or '-'} "
          f"backup={r.get('backup_path') or '-'} "
          f"{_leader_line(r.get('leader'))}".rstrip())
    if r.get("retire_after"):
        print(f"  retire_after={json.dumps(r['retire_after'], ensure_ascii=False)}")
    if r.get("reload_error"):
        print(f"  warning: reload failed: {r['reload_error']}")


def _print_prune(payload: dict) -> None:
    if "domains" in payload:
        print(f"prune (dry_run={payload['dry_run']} now={payload['now']}):")
        for domain, r in payload["domains"].items():
            _print_prune_one(domain, r)
    else:
        _print_prune_one(payload["domain"], payload)


def _print_run_due(payload: dict) -> None:
    print(f"run-due (mode={payload.get('mode')!r} dry_run={payload['dry_run']} "
          f"now={payload['now']} changed={payload['changed']} "
          f"applied={payload['applied']} {_leader_line(payload.get('leader'))}):")
    for domain in rot.DOMAINS:
        r = payload["domains"].get(domain, {})
        if r.get("action") == "skipped":
            print(f"- {domain}: skipped ({r.get('skipped_reason')})")
            continue
        bits = [f"action={r.get('action')}", f"changed={r.get('changed')}",
                f"current={r.get('kid_current') or '-'}"]
        if r.get("rotated"):
            bits.append(f"{r.get('old_kid')} -> {r.get('new_kid')}")
        if r.get("staged"):
            bits.append("staged=true")
        if r.get("finalized"):
            bits.append("finalized=true")
        if r.get("pending"):
            bits.append(f"pending={r.get('pending_kid')}@{r.get('pending_since')}")
        if r.get("pruned"):
            bits.append("pruned=" + ",".join(r["pruned"]))
        if r.get("last_rotated_at"):
            bits.append("last=" + r["last_rotated_at"])
        if r.get("next_rotation_at"):
            bits.append("next=" + r["next_rotation_at"])
        print(f"- {domain}: " + " ".join(bits))
    if payload.get("backup_path"):
        print(f"backup: {payload['backup_path']}")
    if payload.get("reload_error"):
        print(f"warning: reload failed: {payload['reload_error']}")


def _preflight_report() -> dict:
    """只读迁移/部署前配置检查；只输出状态/错误文本，绝不输出任何 secret。"""
    import os
    from src.kernel import security_config as sc
    from src.kernel.auth_sdk import jwt_utils as ju

    errors: list[str] = []
    warnings: list[str] = []
    checks: dict[str, str] = {}

    def _run(name, fn):
        try:
            err = fn()
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
        checks[name] = "ok" if not err else "error"
        if err:
            errors.append(f"{name}: {err}")

    _run("credential_keys", sc.credential_keys_startup_error)
    _run("admin_jwt", sc.admin_jwt_startup_error)
    _run("user_jwt_pool", ju.user_pool_config_error)
    if checks.get("user_jwt_pool") == "ok" and not ju.validate_jwt_secret():
        checks["user_jwt_pool"] = "error"
        errors.append("user_jwt_pool: 生产环境缺少有效用户 JWT 密钥（需配置 jwt 池或强 JWT_SECRET）")

    # llm_broker 不在 mgmt 启动门禁内：按首次签发/验签配置检查（仅报错/缺省，不打印值）
    try:
        from src.domains.runtime.agents.sandbox import token as _tok
        _tok._config_pool()
        pool_raw = sc.get_llm_broker_secret_keys()
        env_secret = (os.environ.get("GRAPE_LLM_TOKEN_SECRET") or "").strip()
        if not pool_raw and not env_secret:
            checks["llm_broker"] = "warning"
            warnings.append("llm_broker: 未配置 llm_broker.secret_keys，也未设置 "
                            "GRAPE_LLM_TOKEN_SECRET（启用 LLM broker 时首次签发/验签会失败）")
        else:
            checks["llm_broker"] = "ok"
    except Exception as e:  # noqa: BLE001
        checks["llm_broker"] = "error"
        errors.append(f"llm_broker: {type(e).__name__}: {e}")

    # 凭据密钥环历史家族只报 kid（不是 secret）
    try:
        ck_raw = str(sc._load().get("credential_keys") or "")
        ck_kids = [e.split(":", 1)[0].strip() for e in ck_raw.split(",") if ":" in e]
        legacy_kids = [k for k in ck_kids
                       if k == "dev" or k == "derived" or k.startswith(("derived-", "hkdf2-"))]
        checks["credential_keys_legacy_kids"] = "warning" if legacy_kids else "ok"
        if legacy_kids:
            warnings.append("credential_keys 环仍含历史派生/dev kid（需 011 清零+回滚窗口后再摘）: "
                            + ",".join(legacy_kids))
    except Exception as e:  # noqa: BLE001
        warnings.append(f"credential_keys_legacy_kids: 检查失败 {type(e).__name__}: {e}")

    checks["jwt_secret_env"] = "ok" if (os.environ.get("JWT_SECRET") or "").strip() else "warning"
    if checks["jwt_secret_env"] != "ok":
        warnings.append("jwt_secret_env: 未设置 JWT_SECRET（历史无 kid token/011 解历史派生信封会失败）")

    # 轮换/存储状态（rotation_status 本身不含 secret）
    try:
        st = rot.rotation_status()
        checks["storage"] = str(st.get("storage") or "file")
        if st.get("mode_error"):
            errors.append(f"key_rotation: {st['mode_error']}")
            checks["key_rotation"] = "error"
        else:
            checks["key_rotation"] = "ok"
        if st.get("shared_backend_warning"):
            warnings.append(f"key_rotation: {st['shared_backend_warning']}")
        for domain, ds in (st.get("domains") or {}).items():
            if ds.get("grace_ttl_error"):
                errors.append(f"key_rotation.{domain}: {ds['grace_ttl_error']}")
                checks["key_rotation"] = "error"
            if ds.get("pending"):
                warnings.append(f"key_rotation.{domain}: pending kid={ds.get('pending_kid')} "
                                f"since={ds.get('pending_since')}（先完成 finalize 或按文档回滚）")
    except Exception as e:  # noqa: BLE001
        warnings.append(f"key_rotation: 状态检查失败 {type(e).__name__}: {e}")
        checks.setdefault("key_rotation", "warning")

    return {
        "ok": not errors,
        "action": "preflight",
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
    }


def _print_payload(args, payload: dict) -> None:
    if getattr(args, "preflight", False):
        print(f"preflight: ok={payload.get('ok')}")
        for name, state in (payload.get("checks") or {}).items():
            print(f"  {name}: {state}")
        for err in payload.get("errors") or []:
            print(f"  ERROR: {err}")
        for warn in payload.get("warnings") or []:
            print(f"  WARN: {warn}")
        return
    if getattr(args, "import_db", False):
        print(f"import-db: applied={payload.get('applied')} "
              f"already_present={payload.get('already_present')} "
              f"source={payload.get('source_path')} "
              f"meta_key={payload.get('meta_key') or 'security_keyring'} "
              f"env={payload.get('env')} keys={','.join(payload.get('keys') or [])}")
        print(f"credential_kids={','.join(payload.get('credential_key_kids') or []) or '-'} "
              f"jwt_kid={(payload.get('jwt') or {}).get('kid_current') or '-'} "
              f"admin_kid={(payload.get('admin_jwt') or {}).get('kid_current') or '-'} "
              f"llm_kid={(payload.get('llm_broker') or {}).get('kid_current') or '-'}")
        return
    if args.status:
        _print_status(payload)
    elif args.rotate is not None:
        _print_rotate(payload)
    elif args.prune is not None:
        _print_prune(payload)
    else:
        _print_run_due(payload)


def _fail(message: str, args, code: int) -> int:
    if getattr(args, "as_json", False):
        print(json.dumps({"ok": False, "error": message, "exit_code": code},
                         ensure_ascii=False))
    else:
        print(f"error: {message}", file=sys.stderr)
    return code


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    # 显式本地运维入口：仅写/DDL 命令在本次调用期间进入能力上下文；
    # 只读 status/preflight/dry-run 不提升权限（避免权限面大于实际需要）。
    from src.kernel.security_audit import local_admin_context
    ctx = local_admin_context() if _needs_local_admin(args) else contextlib.nullcontext()
    try:
        with ctx:
            payload = _run(args)
    except _UsageError as e:
        return _fail(str(e), args, 2)
    except _PortBindError as e:
        return _fail(str(e), args, 1)
    except rot.RotationError as e:
        return _fail(str(e), args, 1)
    except Exception as e:  # noqa: BLE001 - CLI 把意外错误收敛为可读失败
        return _fail(f"{type(e).__name__}: {e}", args, 1)
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_payload(args, payload)
    if getattr(args, "preflight", False) and not payload.get("ok"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
