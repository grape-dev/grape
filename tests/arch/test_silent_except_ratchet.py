import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_ROOT = REPO_ROOT / "src"
BASELINE_PATH = Path(__file__).resolve().parents[1] / "silent_except_baseline.json"

DEV_BASELINE_SHA = "e260c6bee381d5d9fc922f93c5e440e3cf164e8f"
DEV_BASELINE_TOTAL = 1341

_SILENT_EXCEPT = re.compile(r"^\s*except\b.*:\s*(pass|continue)\s*$")
_EXCEPT_HEADER = re.compile(r"^\s*except\b.*:\s*$")


def _strip_inline_comment(line: str) -> str:
    in_s = in_d = False
    for i, ch in enumerate(line):
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d:
            return line[:i]
    return line


def count_silent_excepts(path: Path):
    hits = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for lineno, raw in enumerate(lines, 1):
        code = _strip_inline_comment(raw).rstrip()
        if not code or code.lstrip().startswith("#"):
            continue
        if _SILENT_EXCEPT.match(code):
            hits.append((lineno, code.strip()))
        elif _EXCEPT_HEADER.match(code):
            for nxt in lines[lineno:]:
                nxt_code = _strip_inline_comment(nxt).rstrip()
                if not nxt_code or nxt_code.lstrip().startswith("#"):
                    continue
                if re.match(r"^\s*(pass|continue)\s*(#.*)?$", nxt_code):
                    hits.append((lineno, code.strip()))
                break
    return len(hits), hits


EXEMPT_FILES: dict = {
    ('domains/runtime/im/outbox.py', 'except asyncio.CancelledError:'): 1,
    ('domains/runtime/agents/aishell_acp.py', 'except Exception:'): 1,
    ('domains/runtime/engine/usage_collect.py', 'except (TypeError, ValueError):'): 2,
    ('domains/runtime/engine/usage_collect.py', 'except ValueError:'): 1,
    ('kernel/otel.py', 'except Exception:'): 8,
    ('kernel/persistence/credential_usage_log.py', 'except (queue.Empty, queue.Full):'): 1,
    ('domains/runtime/im/engine/media.py', 'except (asyncio.CancelledError, Exception):'): 1,
    ('domains/mgmt/routes/im.py', 'except Exception:'): 2,
    ('kernel/repo_key.py', 'except Exception:'): 2,
    ('api/git_repo_api.py', 'except Exception:'): 3,
    ('domains/mgmt/auth/providers.py', 'except Exception:'): 1,
    ('domains/runtime/vcs/platform_card.py', 'except Exception:'): 2,
    ('domains/runtime/vcs/adapter.py', 'except Exception:'): 1,
    ('domains/runtime/storage/scene_sync.py', 'except Exception:'): 1,
    ('domains/runtime/engine/bot_token_health.py', 'except Exception:'): 1,
    ('kernel/token_resolver.py', 'except Exception:'): 2,
    ('domains/mgmt/routes/repos.py', 'except Exception:'): 2,

    ('api/issue_vcs_index.py', 'except (TypeError, ValueError):'): 1,
    ('domains/mgmt/user/db.py', 'except Exception:'): 7,
    ('api/db_setup.py', 'except Exception:'): 9,
    ('domains/mgmt/user/legacy_column_migrations.py', 'except Exception:'): 2,
    ('domains/mgmt/user/credentials_backfill_n1.py', 'except Exception:'): 1,
    ('domains/mgmt/auth/grape_account_db.py', 'except Exception:'): 5,

    ('domains/runtime/pipeline/event_pipeline.py', 'except Exception:'): 7,
    ('api/main.py', 'except Exception:'): 2,
    ('domains/runtime/issues_center.py', 'except Exception:'): 1,
    ('domains/mgmt/routes/settings.py', 'except Exception:'): 6,
    ('domains/runtime/engine/repogit.py', 'except Exception:'): 1,
    ('domains/runtime/vcs/api_client.py', 'except Exception:'): 2,
    ('domains/runtime/routes/chat.py', 'except RuntimeError:'): 1,

    ('domains/runtime/vcs/providers/__init__.py', 'except Exception:'): 1,

    ('domains/runtime/engine/agent.py', 'except Exception:'): 2,
    ('domains/runtime/routes/webhook.py', 'except Exception:'): 1,
    ('domains/runtime/engine/atomcode.py', 'except FileNotFoundError:'): 1,

    ('domains/runtime/agents/executor.py', 'except Exception:'): 8,
    ('domains/runtime/engine/acp_bootstrap.py', 'except Exception:'): 7,
    ('domains/runtime/engine/worktree_guard.py', 'except Exception:'): 2,


    ('api/session_store.py', 'except Exception:'): 1,

    ('domains/insight/routes/dashboard.py', 'except Exception:'): 1,

    ('domains/mgmt/routes/autopilot.py', 'except Exception:'): 1,

    ('domains/mgmt/routes/sandbox_admin.py', 'except Exception:'): 1,

    ('domains/mgmt/routes/scenes.py', 'except (TypeError, ValueError):'): 1,
    ('domains/mgmt/routes/scenes.py', 'except Exception:'): 1,


    ('domains/runtime/agents/hermes_acp.py', 'except Exception:'): 7,

    ('domains/runtime/agents/materializer/knowledge.py', 'except Exception:'): 2,

    ('domains/runtime/agents/materializer/skill.py', 'except Exception:'): 1,

    ('domains/runtime/agents/sandbox/alert.py', 'except (ValueError, TypeError):'): 1,
    ('domains/runtime/agents/sandbox/alert.py', 'except ValueError:'): 1,

    ('domains/runtime/agents/sandbox/audit.py', 'except Exception:'): 3,
    ('domains/runtime/agents/sandbox/audit.py', 'except json.JSONDecodeError:'): 1,

    ('domains/runtime/agents/sandbox/backends/bwrap.py', 'except Exception:'): 5,

    ('domains/runtime/agents/sandbox/backends/cloud_base.py', 'except Exception:'): 1,

    ('domains/runtime/agents/sandbox/backends/cubesandbox.py', 'except Exception:'): 9,
    ('domains/runtime/agents/sandbox/backends/cubesandbox.py', 'except FileNotFoundError:'): 1,
    ('domains/runtime/agents/sandbox/backends/cubesandbox.py', 'except ValueError:'): 1,

    ('domains/runtime/agents/sandbox/backends/devbox.py', 'except Exception:'): 2,

    ('domains/runtime/agents/sandbox/bootstrap.py', 'except (PermissionError, OSError):'): 1,

    ('domains/runtime/agents/sandbox/detect.py', 'except Exception:'): 1,

    ('domains/runtime/agents/sandbox/isolation/network.py', 'except Exception:'): 7,
    ('domains/runtime/agents/sandbox/isolation/network.py', 'except ValueError:'): 5,

    ('domains/runtime/agents/sandbox/isolation/policy.py', 'except Exception:'): 3,
    ('domains/runtime/agents/sandbox/isolation/policy.py', 'except ValueError:'): 1,

    ('domains/runtime/agents/sandbox/isolation/resource.py', 'except Exception:'): 4,

    ('domains/runtime/agents/sandbox/isolation/seccomp.py', 'except Exception:'): 2,
    ('domains/runtime/agents/sandbox/isolation/seccomp.py', 'except OSError:'): 1,

    ('domains/runtime/agents/sandbox/manager.py', 'except Exception:'): 1,

    ('domains/runtime/agents/sandbox/overlay.py', 'except Exception:'): 5,

    ('domains/runtime/agents/sandbox/repository.py', 'except Exception:'): 1,


    ('domains/runtime/agents/sandbox/stage2.py', 'except (OSError, ValueError):'): 1,
    ('domains/runtime/agents/sandbox/stage2.py', 'except OSError:'): 2,
    ('domains/runtime/agents/sandbox/stage2.py', 'except OSError: pass'): 7,

    ('domains/runtime/agents/sandbox/wrappers/_ndjson_common.py', 'except Exception:'): 2,
    ('domains/runtime/agents/sandbox/wrappers/_ndjson_common.py', 'except json.JSONDecodeError:'): 1,

    ('domains/runtime/agents/sandbox/wrappers/acp_wrapper.py', 'except (BlockingIOError, OSError):'): 1,
    ('domains/runtime/agents/sandbox/wrappers/acp_wrapper.py', 'except Exception:'): 3,

    ('domains/runtime/agents/sandbox/wrappers/bridge.py', 'except (OSError, BlockingIOError):'): 1,
    ('domains/runtime/agents/sandbox/wrappers/bridge.py', 'except:'): 1,

    ('domains/runtime/engine/agent_tags.py', 'except Exception:'): 1,

    ('domains/runtime/engine/client.py', 'except Exception:'): 1,

    ('domains/runtime/engine/cloud_worker.py', 'except (Exception, _aio.CancelledError):'): 2,
    ('domains/runtime/engine/cloud_worker.py', 'except (Exception, _aio.CancelledError, _aio.TimeoutError):'): 1,
    ('domains/runtime/engine/cloud_worker.py', 'except (Exception, asyncio.CancelledError):'): 2,
    ('domains/runtime/engine/cloud_worker.py', 'except Exception:'): 14,
    ('domains/runtime/engine/cloud_worker.py', 'except asyncio.CancelledError:'): 1,
    ('domains/runtime/engine/cloud_worker.py', 'except asyncio.TimeoutError:'): 1,

    ('domains/runtime/engine/service.py', 'except Exception:'): 7,

    ('domains/runtime/routes/runtime.py', 'except Exception:'): 9,

    ('kernel/bulk_read.py', 'except Exception:'): 3,
    ('kernel/bulk_read.py', 'except RuntimeError:'): 1,

    ('domains/runtime/engine/metrics_collect.py', 'except Exception:'): 12,

    ('domains/mgmt/migrations/repo_vcs_health_columns.py', 'except Exception:'): 1,
    ('kernel/cascade_converge_metrics.py', 'except Exception:'): 2,
    ('domains/runtime/engine/task_activity.py', 'except Exception:'): 1,
    ('domains/runtime/vcs/issue_poll_breaker.py', 'except Exception:'): 1,

    ('domains/mgmt/public/__init__.py', 'except ValueError:'): 1,
    ('domains/runtime/event_store.py', 'except Exception:'): 1,

    ('domains/runtime/engine/stale_uid.py', 'except (TypeError, ValueError):'): 1,
    ('domains/runtime/engine/stale_uid.py', 'except Exception:'): 2,
}


def _current_counts():
    counts, details = {}, {}
    exempt_pool = dict(EXEMPT_FILES)
    for p in sorted(SRC_ROOT.rglob("*.py")):
        rel = str(p.relative_to(SRC_ROOT))
        n, hits = count_silent_excepts(p)
        exempted = 0
        for lineno, content in hits:
            quota = exempt_pool.get((rel, content), 0)
            if quota > 0:
                exempt_pool[(rel, content)] = quota - 1
                exempted += 1
        counts[rel] = n - exempted
        details[rel] = hits
    return counts, details, exempt_pool


def _load_baseline():
    raw = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    data = {k: v for k, v in raw.items() if isinstance(v, int)}
    assert data, "基线无可计数条目"
    return data


def test_silent_except_ratchet():
    baseline = _load_baseline()
    counts, details, exempt_pool = _current_counts()

    regressions = []
    for rel_with_src, base_n in sorted(baseline.items()):
        rel = rel_with_src[len("src/"):] if rel_with_src.startswith("src/") else rel_with_src
        cur = counts.get(rel, 0)
        if cur > base_n:
            known = {c for _, c in details.get(rel, [])}
            regressions.append(f"{rel}: baseline={base_n} current={cur}")
    for rel in sorted(set(counts) - {k[len("src/"):] for k in baseline}):
        if counts[rel] > 0:
            regressions.append(f"{rel}: NEW file with {counts[rel]} silent excepts")

    stale = [k for k, v in exempt_pool.items() if v > 0]

    assert not regressions, (
        "静默 except ratchet 回潮（新增 `except...: pass/continue`）：\n"
        + "\n".join(regressions)
        + "\n修复：显式处理异常/记日志，或确实豁免则在 "
          "EXEMPT_FILES 登记 (路径, 行内容) 并写明理由（基线文件不许随手上调）"
    )
    assert not stale, f"EXEMPT_FILES 存在未命中行（内容漂移，请修正豁免登记）: {stale}"


def test_ratchet_baseline_self_check():
    baseline = _load_baseline()
    counts, _, _ = _current_counts()
    assert baseline, "基线文件为空——扫描器口径坏了"
    assert sum(baseline.values()) == DEV_BASELINE_TOTAL, (
        f"基线合计 {sum(baseline.values())} != dev@{DEV_BASELINE_SHA[:10]} 实测 "
        f"{DEV_BASELINE_TOTAL}（基线只许按 dev 实测重算，不得放宽整体上限）"
    )
    for rel_with_src, n in baseline.items():
        rel = rel_with_src[len("src/"):] if rel_with_src.startswith("src/") else rel_with_src
        assert (SRC_ROOT / rel).exists(), f"基线指向不存在的文件: {rel_with_src}"
        cur = counts.get(rel, 0)
        assert cur <= n, (
            f"{rel_with_src}: 当前 {cur} 高于 dev@{DEV_BASELINE_SHA[:10]} 基线 {n}"
            "（相对 dev 新增静默 except）"
        )
    total = sum(counts.values())
    assert total <= DEV_BASELINE_TOTAL, (
        f"全树静默 except 总数 {total} 高于 dev@{DEV_BASELINE_SHA[:10]} 实测 "
        f"{DEV_BASELINE_TOTAL}（整体上限不得放宽）"
    )
