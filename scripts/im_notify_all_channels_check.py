#!/usr/bin/env python3
"""全渠道通知自检：一条通知打到**所有已连接渠道**，逐渠道看是否送达 + 总耗时。

用法（在 /root/grape-oss 下）：
    .venv/bin/python scripts/im_notify_all_channels_check.py            # 只做前置检查
    .venv/bin/python scripts/im_notify_all_channels_check.py --fire     # 真发一条并验收

前置检查会列出：每个安装的 channel_type / status / p2p 绑定（没有 p2p 的渠道必然
skipped_no_binding —— 先私聊该机器人一次，再跑本脚本）。
"""
import argparse
import asyncio
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import src.runtime  # noqa: F401,E402  先入 runtime 破环形导入

REPO = os.environ.get("IM_CHECK_REPO", "gitcode:XOcto/hello-blog-10")
ISSUE = int(os.environ.get("IM_CHECK_ISSUE", "0") or 0)
UID = int(os.environ.get("IM_CHECK_USER", "1") or 1)


def _db() -> sqlite3.Connection:
    from src.domains.runtime.im.engine_wiring import default_db_path
    return sqlite3.connect(default_db_path())


def preflight() -> list[dict]:
    from src.domains.runtime.im.notify import active_targets, p2p_chat_id
    rows = []
    for t in active_targets(UID):
        p2p = p2p_chat_id(t["installation_id"]) or ""
        rows.append({**t, "p2p": p2p, "ready": bool(p2p)})
    print(f"{'渠道':<10}{'安装':<38}{'p2p 会话':<34}就绪")
    for r in rows:
        print(f"{r['channel_type']:<10}{r['installation_id']:<38}{(r['p2p'] or '(无)')[:32]:<34}"
              f"{'✓' if r['ready'] else '✗ 需先私聊机器人一次'}")
    missing = [r["channel_type"] for r in rows if not r["ready"]]
    if missing:
        print(f"\n⚠️ 未就绪渠道: {missing} —— 这些渠道的通知会被记 skipped_no_binding，不会发出。")
    return rows


async def fire(text: str) -> None:
    from src.domains.runtime.im.notify import notify_user
    t0 = time.time()
    res = await notify_user(UID, "pending_review", text, repo_key=REPO,
                            issue_number=ISSUE, dedupe=False)
    print(f"\nnotify_user 返回（{time.time() - t0:.2f}s）：sent={res.get('sent')} "
          f"failed={res.get('failed')} skipped={res.get('skipped')}")

    deadline = time.time() + 25
    seen: dict[str, dict] = {}
    while time.time() < deadline:
        with _db() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT channel_type, status, last_error, created_at, updated_at "
                "FROM grape_t_channel_outbound_card ORDER BY rowid DESC LIMIT 12").fetchall()
        for r in rows:
            # 每轮覆盖：只 setdefault 会永远停在第一次看到的 pending 快照
            seen[r["channel_type"]] = dict(r)
        if all(v["status"] in ("sent", "failed", "expired") for v in seen.values()) and len(seen) >= 2:
            break
        await asyncio.sleep(1)

    print(f"\n{'渠道':<10}{'状态':<10}{'耗时(入队→终态)':<20}错误")
    ok = 0
    for ct, r in seen.items():
        try:
            import datetime
            a = datetime.datetime.strptime(r["created_at"], "%Y-%m-%d %H:%M:%S")
            b = datetime.datetime.strptime(r["updated_at"], "%Y-%m-%d %H:%M:%S")
            dur = f"{(b - a).total_seconds():.0f}s"
        except Exception:
            dur = "-"
        print(f"{ct:<10}{r['status']:<10}{dur:<20}{r['last_error'] or ''}")
        ok += int(r["status"] == "sent")
    print(f"\n结论: {ok}/{len(seen)} 渠道 sent；总墙钟 {time.time() - t0:.1f}s"
          f"（并发投递，≈单渠耗时而非 N 倍即正常）")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fire", action="store_true", help="真发一条 pending_review 通知")
    ap.add_argument("--text", default="【全渠道自检】请确认这条通知是否收到；多渠道应同时到达。")
    args = ap.parse_args()
    preflight()
    if args.fire:
        asyncio.run(fire(args.text))


if __name__ == "__main__":
    main()
