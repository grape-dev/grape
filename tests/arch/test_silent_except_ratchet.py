"""静默 except 棘轮：`except ...: pass/continue` 只许减少，不许静默新增。

基线 `tests/silent_except_baseline.json` 的格式（v2）::

    {
      "_anchor": {"commit": "<sha>", "total": 1504},
      "src/api/db_setup.py": {"except Exception:": 26}
    }

- `_anchor` 记录基线是在哪个提交上实测的、当时合计多少，供自检与追溯。
- 每个文件的键是「except 行文本」，值是「扣掉豁免后仍剩余的条数」。按子句分项而不是
  只记文件总数，失败时才能直接指出是哪个 except 变多了——原来只报
  `baseline=74 current=80`，八十行的文件里哪六行是新增的完全看不出来。
- 基线一律用 `scripts/regen_silent_except_baseline.py` 重算，**不要手改**。

基线必须与实测**完全相等**（既不许多，也不许少）：多出来的是后门——同文件今后真新增的
静默 except 会先被多余配额吞掉，CI 不红；少记的会在下次回归时冒充新增。两种偏差都要求
在同一个提交里跑一次 `--write`，让改动落在 diff 上。
"""

import json
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_ROOT = REPO_ROOT / "src"
BASELINE_PATH = Path(__file__).resolve().parents[1] / "silent_except_baseline.json"

ANCHOR_KEY = "_anchor"
REGEN_HINT = "python scripts/regen_silent_except_baseline.py --write"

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


# (相对 src 的路径, except 行文本) -> 允许静默的条数。
# 配额必须与实测**恰好相等**：修好一处就同步下调（棘轮只许收紧），多出来的配额是后门。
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
    ('domains/runtime/engine/worktree_guard.py', 'except Exception:'): 1,


    ('api/session_store.py', 'except Exception:'): 1,

    ('domains/insight/routes/dashboard.py', 'except Exception:'): 1,

    ('domains/mgmt/routes/autopilot.py', 'except Exception:'): 1,



    ('domains/mgmt/routes/scenes.py', 'except (TypeError, ValueError):'): 1,
    ('domains/mgmt/routes/scenes.py', 'except Exception:'): 1,


    ('domains/runtime/agents/hermes_acp.py', 'except Exception:'): 7,

    ('domains/runtime/agents/materializer/knowledge.py', 'except Exception:'): 2,

    ('domains/runtime/agents/materializer/skill.py', 'except Exception:'): 1,

    ('domains/runtime/agents/sandbox/alert.py', 'except (ValueError, TypeError):'): 1,
    ('domains/runtime/agents/sandbox/alert.py', 'except ValueError:'): 1,

    ('domains/runtime/agents/sandbox/audit.py', 'except Exception:'): 2,
    ('domains/runtime/agents/sandbox/audit.py', 'except json.JSONDecodeError:'): 1,

    ('domains/runtime/agents/sandbox/backends/bwrap.py', 'except Exception:'): 4,

    ('domains/runtime/agents/sandbox/backends/cloud_base.py', 'except Exception:'): 1,

    ('domains/runtime/agents/sandbox/backends/cubesandbox.py', 'except Exception:'): 8,
    ('domains/runtime/agents/sandbox/backends/cubesandbox.py', 'except FileNotFoundError:'): 1,
    ('domains/runtime/agents/sandbox/backends/cubesandbox.py', 'except ValueError:'): 1,

    ('domains/runtime/agents/sandbox/backends/devbox.py', 'except Exception:'): 2,

    ('domains/runtime/agents/sandbox/bootstrap.py', 'except (PermissionError, OSError):'): 1,

    ('domains/runtime/agents/sandbox/detect.py', 'except Exception:'): 1,

    ('domains/runtime/agents/sandbox/isolation/network.py', 'except Exception:'): 6,
    ('domains/runtime/agents/sandbox/isolation/network.py', 'except ValueError:'): 5,

    ('domains/runtime/agents/sandbox/isolation/policy.py', 'except Exception:'): 3,
    ('domains/runtime/agents/sandbox/isolation/policy.py', 'except ValueError:'): 1,

    ('domains/runtime/agents/sandbox/isolation/resource.py', 'except Exception:'): 1,

    ('domains/runtime/agents/sandbox/isolation/seccomp.py', 'except Exception:'): 2,
    ('domains/runtime/agents/sandbox/isolation/seccomp.py', 'except OSError:'): 1,

    ('domains/runtime/agents/sandbox/manager.py', 'except Exception:'): 1,

    ('domains/runtime/agents/sandbox/overlay.py', 'except Exception:'): 5,

    ('domains/runtime/agents/sandbox/repository.py', 'except Exception:'): 1,


    ('domains/runtime/agents/sandbox/stage2.py', 'except (OSError, ValueError):'): 1,
    ('domains/runtime/agents/sandbox/stage2.py', 'except OSError:'): 2,
    ('domains/runtime/agents/sandbox/stage2.py', 'except OSError: pass'): 7,

    ('domains/runtime/agents/sandbox/wrappers/_ndjson_common.py', 'except Exception:'): 2,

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


def _clause_histogram(hits) -> dict:
    """把命中行按 except 行文本聚合成 {子句: 条数}。"""
    hist: dict = {}
    for _, content in hits:
        hist[content] = hist.get(content, 0) + 1
    return hist


def _current_counts():
    """返回 (每文件剩余条数, 每文件剩余命中行, 豁免配额池)。

    命中行是**扣掉豁免后**的剩余部分，这样基线里存的就是真正要盯的条数。
    """
    counts, details = {}, {}
    exempt_pool = dict(EXEMPT_FILES)
    for p in sorted(SRC_ROOT.rglob("*.py")):
        rel = str(p.relative_to(SRC_ROOT))
        _, hits = count_silent_excepts(p)
        kept = []
        for lineno, content in hits:
            quota = exempt_pool.get((rel, content), 0)
            if quota > 0:
                exempt_pool[(rel, content)] = quota - 1
            else:
                kept.append((lineno, content))
        counts[rel] = len(kept)
        details[rel] = kept
    return counts, details, exempt_pool


def _rel(key: str) -> str:
    return key[len("src/"):] if key.startswith("src/") else key


def _load_raw() -> dict:
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def _load_baseline() -> dict:
    data = {}
    for key, value in _load_raw().items():
        if key == ANCHOR_KEY:
            continue
        if isinstance(value, int):
            raise AssertionError(
                f"基线条目 {key} 还是 v1 的整数格式，v2 已改为按 except 子句分项；"
                f"请运行 `{REGEN_HINT}` 重建（`{REGEN_HINT} --allow-increase` 仅用于明确放宽）。"
            )
        if not isinstance(value, dict) or not value:
            raise AssertionError(f"基线条目格式不对: {key}={value!r}")
        data[key] = value
    assert data, "基线无可计数条目"
    return data


def _load_anchor() -> dict:
    anchor = _load_raw().get(ANCHOR_KEY) or {}
    assert isinstance(anchor, dict), "基线 _anchor 必须是对象"
    return anchor


def test_silent_except_ratchet():
    baseline = _load_baseline()
    counts, details, _ = _current_counts()

    grown, fresh = [], []
    for key, base_hist in sorted(baseline.items()):
        cur_hist = _clause_histogram(details.get(_rel(key), []))
        for clause in sorted(set(base_hist) | set(cur_hist)):
            base_n, cur_n = base_hist.get(clause, 0), cur_hist.get(clause, 0)
            if cur_n > base_n:
                grown.append(f"  {key}  [{clause}] {base_n} → {cur_n}（+{cur_n - base_n}）")
    for rel, hits in sorted(details.items()):
        if hits and f"src/{rel}" not in baseline:
            fresh.append(f"  src/{rel}  {len(hits)} 条（基线里没有这个文件）")

    assert not grown and not fresh, (
        "静默 except 回潮（新增 `except ...: pass/continue`），共 "
        f"{len(grown) + len(fresh)} 处：\n"
        + "\n".join(grown + fresh)
        + "\n修复：显式处理异常（至少 log.warning/log.debug 留痕）或收窄异常类型；"
          "确实该静默的，在 EXEMPT_FILES 登记 (路径, 行内容) 并写明理由，"
          f"然后跑 `{REGEN_HINT}` 重算基线。"
    )


def test_baseline_is_not_more_generous_than_reality():
    """基线比实测宽的每一条配额，都是同文件今后新增静默 except 的掩体。"""
    baseline = _load_baseline()
    counts, details, _ = _current_counts()

    slack = []
    for key, base_hist in sorted(baseline.items()):
        cur_hist = _clause_histogram(details.get(_rel(key), []))
        for clause in sorted(base_hist):
            base_n, cur_n = base_hist[clause], cur_hist.get(clause, 0)
            if base_n > cur_n:
                slack.append(
                    f"  {key}  [{clause}] 基线 {base_n} > 实测 {cur_n}（多 {base_n - cur_n} 条配额）"
                )

    assert not slack, (
        "基线比实测宽（这些多余配额会吞掉以后真正的回潮，CI 不会红）：\n"
        + "\n".join(slack)
        + f"\n修复：这些位置大多已经改成带日志的显式处理了，跑一次 `{REGEN_HINT}` "
          "把基线收到实测值即可（diff 里是纯减少）。"
    )


def test_exempt_quota_is_exactly_used():
    _, _, exempt_pool = _current_counts()
    stale = []
    for (rel, content), left in sorted(exempt_pool.items()):
        if left > 0:
            quota = EXEMPT_FILES[(rel, content)]
            stale.append(
                f"  {rel}  [{content}] 配额 {quota} 只用到 {quota - left}，余 {left} 未命中"
            )
    assert not stale, (
        "EXEMPT_FILES 配额大于实际命中：\n"
        + "\n".join(stale)
        + "\n通常是因为那些 `except: pass` 已经改成带日志的显式处理——这是好事，"
          "但配额必须同步下调（棘轮只许收紧），否则同文件今后真新增的静默 except 会被它吞掉。"
    )


def test_ratchet_baseline_self_check():
    baseline = _load_baseline()
    anchor = _load_anchor()

    assert anchor.get("commit"), "基线缺少 _anchor.commit（无法追溯是哪个提交上实测的）"
    assert isinstance(anchor.get("total"), int), "基线缺少 _anchor.total"
    assert anchor["total"] == sum(sum(h.values()) for h in baseline.values()), (
        f"_anchor.total={anchor['total']} 与逐文件合计不一致——"
        f"JSON 被手改过，请跑 `{REGEN_HINT}` 重建"
    )
    for key in baseline:
        assert (SRC_ROOT / _rel(key)).exists(), f"基线指向不存在的文件: {key}"


def test_baseline_anchor_commit_exists():
    """锚点必须是本仓库真实存在的提交。

    原锚点写的是 `e44cca1a1a`，`git cat-file -e` 直接回 “Not a valid object name”。
    连对比对象都不存在，「基线只许按 dev 实测重算」这句话就没法复核，
    于是基线漂了 166 条也没人发现。
    """
    sha = str(_load_anchor().get("commit") or "")
    assert re.fullmatch(r"[0-9a-f]{7,40}", sha), f"锚点不是提交 SHA: {sha!r}"
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("非 git 工作树（发布包内），跳过锚点解析")
    probe = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=str(REPO_ROOT), capture_output=True, text=True,
    )
    if probe.stdout.strip() == "true":
        pytest.skip("浅克隆解析不到历史锚点")
    check = subprocess.run(
        ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
        cwd=str(REPO_ROOT), capture_output=True, text=True,
    )
    assert check.returncode == 0, (
        f"基线锚点 {sha} 不是本仓库的提交：{check.stderr.strip()}\n"
        f"基线必须锚在真实提交上，否则「按实测重算」无法复核；请跑 `{REGEN_HINT}` 重锚。"
    )
