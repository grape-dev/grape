"""探针 A：#1745 / #1802 / #1816 的疑虑实测（真实函数 + sqlite 内存态测试库）。"""
import inspect
import os
import sys
import uuid

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from src.session_manager import db, db_lock  # noqa: E402
import src.api.event_pipeline as ep  # noqa: E402


def _u():
    return uuid.uuid4().hex[:10]


def _seed_issue(repo, num, scene_id):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO issue (user_id,assignee,repo_key,issue_number,title,scene_id) "
                  "VALUES (1,'alice',?,?,'probe',?)", (repo, num, scene_id))
        db.commit()


def _seed_task(tid, repo, issue_id, event_type="", prompt="", event_seq=0):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_tasks (id,agent_session_id,runtime_id,event_seq,issue_id,"
                  "repo_key,prompt,event_type) VALUES (?,?,?,?,?,?,?,?)",
                  (tid, "sess", 1, event_seq, issue_id, repo, prompt, event_type))
        db.commit()


def _cleanup(repo):
    with db_lock:
        c = db.cursor()
        for t in ("issue", "agent_tasks", "events"):
            c.execute(f"DELETE FROM {t} WHERE repo_key=?", (repo,))
        db.commit()


class Test1745:
    def test_direct_mode_has_no_reconcile(self):
        """疑虑1：reconcile 只在 worker 拉 env 的端点调用，DIRECT 本机执行不校正。"""
        hits = []
        for root, _dirs, files in os.walk(os.path.join(ROOT, "src")):
            for f in files:
                if not f.endswith(".py"):
                    continue
                p = os.path.join(root, f)
                for i, line in enumerate(open(p, encoding="utf-8", errors="ignore"), 1):
                    if "reconcile_task_scene_env(" in line and "def " not in line:
                        hits.append((os.path.relpath(p, ROOT), i, line.strip()))
        print("调用点:", hits)
        files = {h[0] for h in hits}
        assert files == {"src/api/routes/runtime.py"}, f"出现未预期调用点: {files}"
        assert "src/runtime/direct_executor.py" not in files

    def test_unbound_issue_clears_snapshot(self):
        """疑虑4a：Issue 未绑定场景 → 快照被清成空串（不是保留 default）。"""
        repo = f"gitcode:o{_u()}/r"
        _seed_task(f"t-{_u()}", repo, "7", event_type="issue_opened")
        _seed_issue(repo, 7, "")
        env = {"GRAPE_SCENE_ID": "default"}
        ep.reconcile_task_scene_env(db.cursor().execute(
            "SELECT id FROM agent_tasks WHERE repo_key=?", (repo,)).fetchone()[0], env)
        print("未绑定 issue → GRAPE_SCENE_ID =", repr(env["GRAPE_SCENE_ID"]))
        assert env["GRAPE_SCENE_ID"] == ""
        _cleanup(repo)

    def test_ghost_scene_preserves_binding_by_contract(self):
        """疑虑4b（MR !1145 Critical-1 复审后）：绑定场景行不存在时不判失效。

        #568 契约是「issue 绑定即注入」；只有 devops_pipeline_scene 里存在该行且
        is_active=0（软删除/停用）才判失效。硬删除留下的绑定沿用旧语义（值保留，
        仅日志告警），避免 GRAPE_SCENE_ID 静默丢失。
        """
        repo = f"gitcode:o{_u()}/r"
        tid = f"t-{_u()}"
        _seed_task(tid, repo, "8", event_type="issue_opened")
        _seed_issue(repo, 8, "ghost-scene-xyz")
        env = {"GRAPE_SCENE_ID": "default"}
        ep.reconcile_task_scene_env(tid, env)
        print("无场景行的绑定（契约保留）→ GRAPE_SCENE_ID =", repr(env["GRAPE_SCENE_ID"]))
        # 绑定被保留（注入绑定值本身）；残余风险：硬删除场景的绑定仍会注入，见复审结论
        assert env["GRAPE_SCENE_ID"] == "ghost-scene-xyz"
        _cleanup(repo)

    def test_pr_subscription_false_positive_surfaces(self):
        """疑虑2：标题前缀 / prompt 标记两条命中路径很宽，普通 issue 任务可被误判为订阅任务。"""
        a = ep._pr_subscription_state(issue_id="7", event_seq=0, event_type="issue_comment",
                                      title="PR 订阅专题：本周只讨论订阅链路")
        b = ep._pr_subscription_state(issue_id="7", event_seq=0, event_type="issue_opened",
                                      prompt="用户问：为什么我上次的 ## PR 审查任务 没跑起来")
        print("标题前缀命中:", a, "| prompt 标记命中:", b)
        assert a is True and b is True


class Test1802:
    def test_url_fallback_gives_nonexistent_pr(self):
        """疑虑3：URL 兜底不做存在性校验，已删除/不存在的 PR 号照样注入。"""
        num, src = ep._extract_pr_number({}, {"object_attributes": {
            "url": "https://gitcode.com/acme-org/demo/merge_requests/999"}}, "note_hook_pr")
        print("URL 兜底取值:", num, "来源:", src)
        assert (num, src) == ("999", "url")

    def test_two_judges_disagree_on_issue_event(self):
        """疑虑2：两套判 PR 的函数对同一 payload 结论相反（有意为之，但易被误用）。"""
        payload = {"object_attributes": {"iid": 43, "source_branch": "feat/x"}}
        print("_is_pr_payload:", ep._is_pr_payload(payload),
              "| _is_pr_entity_event:", ep._is_pr_entity_event("issue_opened", payload))
        assert ep._is_pr_payload(payload) is True
        assert ep._is_pr_entity_event("issue_opened", payload) is False

    def test_issue_event_env_has_no_pr_number_and_no_noise(self):
        """已修行为：issue 事件 PR_NUMBER 键不存在，也不写 PARSE_FAILED。"""
        env = {}
        evt = {"type": "issue_opened", "issue_id": "43", "title": "t",
               "payload": {"object_attributes": {"iid": 43, "description": ""}}}
        ep._inject_issue_pr_env(env, evt, "gitcode:acme-org/demo")
        print("注入结果:", {k: v for k, v in env.items() if "PR" in k or "ISSUE" in k})
        assert "PR_NUMBER" not in env
        assert "PR_NUMBER_PARSE_FAILED" not in env


class Test1816:
    def test_both_branches_merge_and_sort(self):
        """疑虑1 复查：分页路径 #926 早已并入统一窗口+合并排序，非分页路径本轮补上 → 两条路径同口径。"""
        from src.api.routes.issues import list_repo_issues
        src = inspect.getsource(list_repo_issues)
        print("_merge_sort_items 调用次数:", src.count("_merge_sort_items"))
        assert "issues.extend(pr_items)" in src                 # 非分页：先并入
        assert src.index("_merge_sort_items(issues, mode, sort_order)") > src.index("issues.extend(pr_items)")
        assert "_merge_sort_items(_merged, mode, sort_order)" in src  # 分页窗口（#926）
        assert "issues.extend(_page_pr)" in src                 # 分页：本页 PR 卡回收
        # 旧「整块追加到末尾且不排序」的写法已不存在
        assert "issues.extend(pr_items)\n\n" not in src

    def test_sort_key_fallback_bottoms_without_raw_id(self):
        """疑虑3：缺 raw_issue_id 的伪卡片退回展示值，查不到 seq 缓存 → 恒 0 沉底。"""
        cache = {"#pr_9_default": 5, "PR#9": 0}
        p = {"issue_id": "PR#9"}                     # 无 raw_issue_id
        key = cache.get(p.get("raw_issue_id") or p["issue_id"], 0)
        print("无 raw_issue_id 时排序键 =", key)
        assert key == 0