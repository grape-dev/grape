# -*- coding: utf-8 -*-
import argparse
import asyncio
import json
import os
import statistics
import sys
import time

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

RK = "gitcode:perf/loop-scenes"
REPO_PARAM = "perf/loop-scenes"
USERNAME = "perf_scene_user"
SCENE_COUNT = 2000
OWNER_ROWS = 250
NODES = [
    {"type": "skill", "skill": "code-review", "skill_id": 0},
]
ALL_URL = f"/api/scenes/with-pipeline?repo={REPO_PARAM}&page=1&page_size=20"
MINE_URL = ALL_URL + f"&created_by={USERNAME}"


def percentile(values, ratio):
    ordered = sorted(values)
    return ordered[min(int(ratio * len(ordered)), len(ordered) - 1)]


def summarize(mode, name, latencies, errors, elapsed, extra=None):
    result = {"mode": mode, "name": name}
    if extra:
        result.update(extra)
    result.update({
        "n": len(latencies),
        "errors": errors,
        "tps": round(len(latencies) / elapsed, 1) if elapsed else 0.0,
        "mean_ms": round(statistics.mean(latencies) * 1000, 2),
        "p50_ms": round(percentile(latencies, 0.50) * 1000, 2),
        "p95_ms": round(percentile(latencies, 0.95) * 1000, 2),
        "p99_ms": round(percentile(latencies, 0.99) * 1000, 2),
        "max_ms": round(max(latencies) * 1000, 2),
    })
    return result


async def probe(client, headers):
    probe_all = await client.get(ALL_URL, headers=headers)
    probe_mine = await client.get(MINE_URL, headers=headers)
    all_body = probe_all.json()
    mine_body = probe_mine.json()
    return {
        "all_status": probe_all.status_code,
        "mine_status": probe_mine.status_code,
        "all_total": all_body.get("total"),
        "mine_total_in_all_scope": all_body.get("mine_total"),
        "all_total_in_mine_scope": mine_body.get("all_total"),
        "mine_total": mine_body.get("total"),
        "page_size": len(all_body.get("scenes") or []),
    }


async def serial_stage(client, headers, name, url, n):
    latencies = []
    errors = 0
    start = time.perf_counter()
    for _ in range(n):
        t0 = time.perf_counter()
        resp = await client.get(url, headers=headers)
        latencies.append(time.perf_counter() - t0)
        if resp.status_code != 200:
            errors += 1
    elapsed = time.perf_counter() - start
    return summarize("serial", name, latencies, errors, elapsed)


async def load_worker(client, url, headers, semaphore, target, latencies, errors):
    delay = target - time.perf_counter()
    if delay > 0:
        await asyncio.sleep(delay)
    async with semaphore:
        resp = await client.get(url, headers=headers)
    latencies.append(time.perf_counter() - target)
    if resp.status_code != 200:
        errors[0] += 1


async def load_stage(client, headers, name, url, tps, seconds):
    total = int(tps * seconds)
    interval = 1.0 / tps
    latencies = []
    errors = [0]
    semaphore = asyncio.Semaphore(max(16, int(tps * 2)))
    start = time.perf_counter()
    tasks = [
        asyncio.create_task(
            load_worker(client, url, headers, semaphore, start + i * interval, latencies, errors)
        )
        for i in range(total)
    ]
    await asyncio.gather(*tasks)
    elapsed = time.perf_counter() - start
    return summarize(
        "load", name, latencies, errors[0], elapsed,
        {"offered_tps": tps, "seconds": seconds},
    )


def setup():
    from src.api.db_setup import init_database
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.auth import grape_account_db
    from src.domains.mgmt.user import db as user_db

    init_database()
    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM devops_pipeline_scene WHERE repo_key=?",
            "DELETE FROM managed_repos WHERE repo_key=?",
            "DELETE FROM user_repos WHERE repo_key=?",
            "DELETE FROM grape_accounts WHERE username=?",
        ):
            param = USERNAME if "username" in sql else RK
            try:
                c.execute(sql, (param,))
            except Exception:
                pass
        db.commit()
    uid = grape_account_db.create_grape_account(USERNAME, email=None, password="pw123456")
    if not uid:
        uid = grape_account_db.get_grape_account_by_username(USERNAME)
    user_db.mark_user_repo_join(uid["id"], RK, True, True)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)",
            (RK, "perf", "loop-scenes", REPO_PARAM),
        )
        nodes_json = json.dumps(NODES, ensure_ascii=False)
        rows = []
        for i in range(SCENE_COUNT):
            created_by = USERNAME if i % 8 == 0 else f"perf_owner_{i % 8}"
            rows.append((
                f"perf-scene-{i:04d}",
                f"perf scene {i:04d}",
                f"perf benchmark scene {i:04d}",
                f"压测场景 {i:04d}",
                RK,
                nodes_json,
                "repo-onboarding",
                created_by,
            ))
        c.executemany(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, description, display_name, repo_key, nodes_json, onboarding, "
            "is_active, created_by, scene_type, is_pinned) "
            "VALUES (?,?,?,?,?,?,?,1,?,'standard',0)",
            rows,
        )
        db.commit()
    return uid


def cleanup():
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM devops_pipeline_scene WHERE repo_key=?",
            "DELETE FROM managed_repos WHERE repo_key=?",
            "DELETE FROM user_repos WHERE repo_key=?",
            "DELETE FROM grape_accounts WHERE username=?",
        ):
            param = USERNAME if "username" in sql else RK
            try:
                c.execute(sql, (param,))
            except Exception:
                pass
        db.commit()


async def run_stages(headers, args):
    import httpx
    from src.api.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=30.0) as client:
        checks = await probe(client, headers)
        results = []
        if not args.skip_serial:
            results.append(await serial_stage(client, headers, "all scope", ALL_URL, args.n))
            results.append(await serial_stage(client, headers, "created_by=mine", MINE_URL, args.n))
        if not args.skip_load:
            results.append(await load_stage(client, headers, "all scope", ALL_URL, args.tps, args.seconds))
            results.append(await load_stage(client, headers, "created_by=mine", MINE_URL, args.tps, args.seconds))
    return checks, results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=200)
    parser.add_argument("--tps", type=float, default=50)
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--skip-serial", action="store_true")
    parser.add_argument("--skip-load", action="store_true")
    args = parser.parse_args()

    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version

    checks, results = {}, []
    try:
        uid = setup()
        headers = {
            "Authorization": "Bearer " + create_access_token(
                uid["id"], USERNAME, get_token_version(uid["id"])
            )
        }
        checks, results = asyncio.run(run_stages(headers, args))
    finally:
        cleanup()

    print(json.dumps({
        "dataset": {
            "repo": RK,
            "scenes": SCENE_COUNT,
            "owned_by_user": OWNER_ROWS,
            "nodes_per_scene": len(NODES),
            "page_size": 20,
        },
        "checks": checks,
        "results": results,
    }, ensure_ascii=False, indent=2))
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()