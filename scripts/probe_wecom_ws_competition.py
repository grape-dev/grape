#!/usr/bin/env python3
"""企微长连接竞态探针 v2：打印 disconnected_event 原始结构 + 连续订阅计时。

用来判定：
  1) 事件体里有没有 reason/会话标识（区分平台踢 vs 别的客户端）；
  2) 每次订阅后多久被踢（固定节奏 = 对方固定周期重连；随机 = 人为/偶发）；
  3) 用错误 secret 订阅时是否同样被踢（排除「我们自己的会话管理」）。
"""
import asyncio
import json
import sqlite3
import sys

sys.path.insert(0, "/root/grape-oss")
import src.runtime  # noqa: F401,E402

from src.domains.runtime.im.adapters.wecom.inbound import (  # noqa: E402
    WECOM_WS_URL, build_subscribe_frame, frame_cmd, parse_frame,
)


def creds():
    c = sqlite3.connect("/root/grape-oss/data/sessions.db")
    cfg = json.loads(c.execute(
        "SELECT config FROM grape_t_channel_installation WHERE channel_type='wecom'").fetchone()[0])
    return str(cfg.get("bot_id") or cfg.get("app_id") or ""), str(cfg.get("app_secret") or "")


def _redact(body: dict) -> dict:
    out = json.loads(json.dumps(body, ensure_ascii=False, default=str))
    for k in ("secret", "app_secret"):
        if k in out:
            out[k] = "***"
    return out


async def one_round(bot_id: str, secret: str, tag: str, limit: float) -> float | None:
    import websockets
    async with websockets.connect(WECOM_WS_URL, ping_interval=None, ping_timeout=None) as ws:
        t0 = asyncio.get_running_loop().time()
        await ws.send(json.dumps(build_subscribe_frame(bot_id, secret, f"probe-{tag}"),
                                 ensure_ascii=False))
        while True:
            left = limit - (asyncio.get_running_loop().time() - t0)
            if left <= 0:
                print(f"[{tag}] {limit:.0f}s 内未被踢，主动退出")
                return None
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=left)
            except asyncio.TimeoutError:
                print(f"[{tag}] {limit:.0f}s 内未被踢")
                return None
            p = parse_frame(raw)
            body = (p or {}).get("body") or {}
            ev = body.get("event") if isinstance(body, dict) else {}
            et = ev.get("eventtype") if isinstance(ev, dict) else ""
            age = asyncio.get_running_loop().time() - t0
            if et == "disconnected_event":
                print(f"[{tag}] {age:5.1f}s 被踢 disconnected_event 原文="
                      f"{json.dumps(_redact(ev), ensure_ascii=False)[:400]}")
                return age
            if frame_cmd(p or {}) not in ("aibot_event_callback",):
                print(f"[{tag}] {age:5.1f}s cmd={frame_cmd(p or {})} body={json.dumps(_redact(body), ensure_ascii=False)[:200]}")


async def main():
    bot_id, secret = creds()
    print(f"[probe] bot={bot_id[:12]}… secret_len={len(secret)}")
    for i in range(1, 4):
        age = await one_round(bot_id, secret, f"good{i}", 60.0)
        if age is not None:
            print(f"[probe] 第 {i} 轮被踢间隔 {age:.1f}s")
        await asyncio.sleep(1)
    # 错误 secret：如果同样被踢，说明踢与凭据无关（平台会话管理）
    await one_round(bot_id, secret + "x", "bad", 45.0)


if __name__ == "__main__":
    asyncio.run(main())
