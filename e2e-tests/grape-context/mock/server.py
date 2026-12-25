#!/usr/bin/env python3
"""Local mock Git platform (GitHub-style API + smart HTTP git) and LLM endpoint."""
from __future__ import annotations

import base64
import copy
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

DATA = "/data"
GIT_ROOT = os.path.join(DATA, "git")
REPO = os.path.join(GIT_ROOT, "owner", "issues.git")
CERT = "/certs/server.crt"
KEY = "/certs/server.key"
GIT_HTTP_BACKEND = "/usr/lib/git-core/git-http-backend"

PRS: list[dict] = []
NEXT_PR = [1]
LLM_CALLS: list[dict] = []
WORKER_CALLS: list[dict] = []
IN_FLIGHT: dict[str, int] = {}
WORKER_READY = [False]
FAILURES: dict[str, int] = {}
INJECTED: dict[str, int] = {}
HIDDEN_ISSUES: set[int] = set()
DELAYS: dict[str, float] = {}
STATE_LOCK = threading.Lock()

KNOWN_FAILURES = {"get_issue", "get_file", "llm_extract", "llm_aggregate", "merge_pr"}

ISSUES = {
    1: {
        "number": 1,
        "title": "缓存键缺少租户导致跨租户读取旧数据",
        "body": (
            "复现步骤：\n"
            "1. 租户 A 查询缓存 `user:1`。\n"
            "2. 租户 B 命中同一缓存，读取到租户 A 的数据。\n\n"
            "![缓存架构图](https://mock/assets/pic.png)\n"
            "![外链图片](https://evil.example/x.png)\n"
            "![明文图片](http://mock/plain.png)\n\n"
            "期望：缓存键包含租户维度。"
        ),
        "state": "open",
        "labels": ["bug", "priority:high"],
        "author": {"login": "alice"},
        "created_at": "2026-12-18T08:00:00Z",
        "updated_at": "2026-12-19T09:30:00Z",
    },
    2: {
        "number": 2,
        "title": "热点接口缓存过期时数据库被并发查询打满",
        "body": (
            "热点接口在缓存过期后出现大量并发请求，数据库连接被打满。\n"
            "需要评估互斥锁重建与批量查询优化。"
        ),
        "state": "open",
        "labels": ["performance"],
        "author": {"login": "bob"},
        "created_at": "2026-12-19T08:00:00Z",
        "updated_at": "2026-12-19T09:45:00Z",
    },
    3: {
        "number": 3,
        "title": "缓存预热任务并发重复执行",
        "body": "缓存预热任务在实例重启后重复执行，产生大量无效加载。\n需要增加互斥与幂等保护。",
        "state": "open",
        "labels": ["bug"],
        "author": {"login": "carol"},
        "created_at": "2026-12-19T10:00:00Z",
        "updated_at": "2026-12-19T10:05:00Z",
    },
    4: {
        "number": 4,
        "title": "LLM 瞬时失败重试场景",
        "body": "模拟抽取后端瞬时失败时的重试路径。\n需要保证失败后按退避重试且不丢失任务。",
        "state": "open",
        "labels": ["reliability"],
        "author": {"login": "dave"},
        "created_at": "2026-12-19T11:00:00Z",
        "updated_at": "2026-12-19T11:05:00Z",
    },
    5: {
        "number": 5,
        "title": "发布合并失败重试场景",
        "body": "模拟发布阶段 PR 合并失败时的重试路径。\n需要保留 ready 产物并复用开放 PR。",
        "state": "open",
        "labels": ["reliability"],
        "author": {"login": "erin"},
        "created_at": "2026-12-19T12:00:00Z",
        "updated_at": "2026-12-19T12:05:00Z",
    },
    6: {
        "number": 6,
        "title": "锁竞争暂停发布场景",
        "body": "模拟目标锁被占用时的发布等待行为。\n锁释放后应继续发布。",
        "state": "open",
        "labels": ["reliability"],
        "author": {"login": "frank"},
        "created_at": "2026-12-19T13:00:00Z",
        "updated_at": "2026-12-19T13:05:00Z",
    },
    7: {
        "number": 7,
        "title": "最小刷新间隔合并场景",
        "body": "模拟重复事件在最小刷新间隔内合并。\nforce 刷新应绕过间隔限制。",
        "state": "open",
        "labels": ["reliability"],
        "author": {"login": "grace"},
        "created_at": "2026-12-19T14:00:00Z",
        "updated_at": "2026-12-19T14:05:00Z",
    },
    8: {
        "number": 8,
        "title": "Worker 抽取后端任务执行场景",
        "body": "验证 worker 抽取后端通过真实任务表入队并回读结果。\n结果应由执行任务写回。",
        "state": "open",
        "labels": ["worker"],
        "author": {"login": "heidi"},
        "created_at": "2026-12-19T15:00:00Z",
        "updated_at": "2026-12-19T15:05:00Z",
    },
    9: {
        "number": 9,
        "title": "并发更新场景 v1",
        "body": "并发更新场景初始内容 v1。",
        "state": "open",
        "labels": ["concurrency"],
        "author": {"login": "ivan"},
        "created_at": "2026-12-19T16:00:00Z",
        "updated_at": "2026-12-19T16:05:00Z",
    },
    10: {
        "number": 10,
        "title": "并发入队场景 A",
        "body": "并发入队场景内容 A。",
        "state": "open",
        "labels": ["concurrency"],
        "author": {"login": "judy"},
        "created_at": "2026-12-19T17:00:00Z",
        "updated_at": "2026-12-19T17:05:00Z",
    },
    11: {
        "number": 11,
        "title": "并发入队场景 B",
        "body": "并发入队场景内容 B。",
        "state": "open",
        "labels": ["concurrency"],
        "author": {"login": "judy"},
        "created_at": "2026-12-19T17:10:00Z",
        "updated_at": "2026-12-19T17:15:00Z",
    },
    12: {
        "number": 12,
        "title": "并发入队场景 C",
        "body": "并发入队场景内容 C。",
        "state": "open",
        "labels": ["concurrency"],
        "author": {"login": "judy"},
        "created_at": "2026-12-19T17:20:00Z",
        "updated_at": "2026-12-19T17:25:00Z",
    },
    14: {
        "number": 14,
        "title": "图片数量上限场景",
        "body": (
            "图片数量上限安全校验。\n\n"
            "![图1](https://mock/assets/1.png)\n"
            "![图2](https://evil.example/2.png)\n"
            "![图3](https://mock/assets/3.png)\n"
            "![图4](http://mock/4.png)"
        ),
        "state": "open",
        "labels": ["security"],
        "author": {"login": "kate"},
        "created_at": "2026-12-19T18:00:00Z",
        "updated_at": "2026-12-19T18:05:00Z",
    },
}

COMMENTS = {
    1: [
        {
            "id": 101,
            "user": {"login": "bob"},
            "created_at": "2026-12-19T10:00:00Z",
            "body": "补充：线上日志确认 key 为 user:1，未带 tenant。",
            "html_url": "https://mock/owner/issues/issues/1#issuecomment-101",
        },
        {
            "id": 102,
            "user": {"login": "carol"},
            "created_at": "2026-12-19T11:00:00Z",
            "body": "> 补充：线上日志确认 key 为 user:1，未带 tenant。\n已修复租户维度。",
            "reply_to": "101",
            "html_url": "https://mock/owner/issues/issues/1#issuecomment-102",
        },
    ],
}


def _git(args: list[str], *, input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "--git-dir", REPO] + args,
        input=input_bytes,
        capture_output=True,
        timeout=30,
    )


def _init_repo() -> None:
    if os.path.isdir(REPO):
        shutil.rmtree(REPO)
    os.makedirs(os.path.dirname(REPO), exist_ok=True)
    subprocess.run(["git", "init", "--bare", REPO], check=True, capture_output=True)
    with tempfile.TemporaryDirectory() as work:
        subprocess.run(["git", "init", work], check=True, capture_output=True)
        subprocess.run(["git", "-C", work, "config", "user.name", "e2e"], check=True)
        subprocess.run(["git", "-C", work, "config", "user.email", "e2e@local"], check=True)
        with open(os.path.join(work, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("# E2E target repo\n")
        subprocess.run(["git", "-C", work, "add", "README.md"], check=True)
        subprocess.run(["git", "-C", work, "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", work, "push", REPO, "HEAD:refs/heads/main"],
                       check=True, capture_output=True)
    subprocess.run(["git", "--git-dir", REPO, "symbolic-ref", "HEAD", "refs/heads/main"],
                   check=True)
    subprocess.run(["git", "--git-dir", REPO, "config", "http.receivepack", "true"],
                   check=True)
    print("[mock] bare repo initialized", flush=True)


def _ref_sha(ref: str) -> str:
    out = subprocess.run(
        ["git", "--git-dir", REPO, "rev-parse", "--verify", ref],
        capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else ""


def _show_file(ref: str, path: str) -> bytes | None:
    out = _git(["show", f"{ref}:{path}"])
    if out.returncode != 0:
        return None
    return out.stdout


def _list_context_files() -> dict[str, str]:
    tree = _git(["ls-tree", "-r", "--name-only", "refs/heads/main"])
    files: dict[str, str] = {}
    for name in (tree.stdout or b"").decode("utf-8", "replace").splitlines():
        if not name.startswith("grape-context/"):
            continue
        raw = _show_file("refs/heads/main", name)
        if raw is not None:
            files[name] = raw.decode("utf-8", "replace")
    return files


def _commit_main_file(path: str, content: str) -> str:
    clean = str(path or "").lstrip("/")
    if (not clean.startswith("grape-context/") or "\\" in clean
            or any(part in ("", ".", "..") for part in clean.split("/"))):
        raise ValueError(f"invalid tamper path: {path!r}")
    blob = subprocess.run(
        ["git", "--git-dir", REPO, "hash-object", "-w", "--stdin"],
        input=str(content).encode("utf-8"), capture_output=True, check=True).stdout.decode().strip()
    fd, index_path = tempfile.mkstemp(prefix="e2e-index-")
    os.close(fd)
    os.unlink(index_path)
    env = os.environ.copy()
    env.update({
        "GIT_INDEX_FILE": index_path,
        "GIT_AUTHOR_NAME": "e2e", "GIT_AUTHOR_EMAIL": "e2e@local",
        "GIT_COMMITTER_NAME": "e2e", "GIT_COMMITTER_EMAIL": "e2e@local",
    })

    def git_env(args: list[str]):
        return subprocess.run(
            ["git", "--git-dir", REPO] + args, env=env, capture_output=True, check=True)

    try:
        git_env(["read-tree", "refs/heads/main"])
        git_env(["update-index", "--add", "--cacheinfo", f"100644,{blob},{clean}"])
        tree = git_env(["write-tree"]).stdout.decode().strip()
        parent = _ref_sha("refs/heads/main")
        commit_args = ["commit-tree", tree]
        if parent:
            commit_args += ["-p", parent]
        commit_args += ["-m", "e2e tamper"]
        commit = git_env(commit_args).stdout.decode().strip()
        git_env(["update-ref", "refs/heads/main", commit])
        return commit
    finally:
        try:
            os.unlink(index_path)
        except OSError:
            pass


def _merge_pr(pr: dict) -> dict:
    head_ref = str((pr.get("head") or {}).get("ref") or "")
    if not head_ref:
        return {"error": "missing head ref"}
    expected = _ref_sha(f"refs/heads/{head_ref}")
    if not expected:
        return {"error": "head branch not found"}
    proc = subprocess.run(
        ["git", "--git-dir", REPO, "update-ref", "refs/heads/main", expected],
        capture_output=True, text=True)
    if proc.returncode != 0:
        return {"error": proc.stderr.strip() or "update-ref failed"}
    pr["state"] = "closed"
    pr["merged"] = True
    pr["merged_at"] = int(time.time())
    pr["merge_commit_sha"] = expected
    return {"sha": expected, "merged": True, "message": "Pull Request successfully merged"}


def _take_failure(name: str) -> bool:
    with STATE_LOCK:
        remaining = int(FAILURES.get(name, 0) or 0)
        if remaining <= 0:
            return False
        FAILURES[name] = remaining - 1
        INJECTED[name] = int(INJECTED.get(name, 0) or 0) + 1
        return True


def _take_delay(name: str) -> float:
    with STATE_LOCK:
        value = float(DELAYS.pop(name, 0.0) or 0.0)
        return max(0.0, value)


def _inflight(name: str, delta: int) -> None:
    with STATE_LOCK:
        value = max(0, int(IN_FLIGHT.get(name, 0) or 0) + delta)
        if value:
            IN_FLIGHT[name] = value
        else:
            IN_FLIGHT.pop(name, None)


class MockBase(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "GrapeE2EMock/1.0"

    def log_message(self, fmt, *args):
        print("[mock] " + (fmt % args), flush=True)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class HttpsHandler(MockBase):
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        raw_path = parsed.path
        path = unquote(raw_path)
        qs = parse_qs(parsed.query)
        if ".git/" in raw_path:
            self._git_backend(method, parsed, path)
            return
        if path == "/debug/state" and method == "GET":
            with STATE_LOCK:
                prs = copy.deepcopy(PRS)
                calls = [dict(c) for c in LLM_CALLS]
                worker_calls = [dict(c) for c in WORKER_CALLS]
                failures = dict(FAILURES)
                injected = dict(INJECTED)
                hidden = sorted(HIDDEN_ISSUES)
                inflight = dict(IN_FLIGHT)
                worker_ready = bool(WORKER_READY[0])
            self._send_json(200, {
                "prs": prs,
                "main_sha": _ref_sha("refs/heads/main"),
                "rolling_sha": _ref_sha("refs/heads/grape-context"),
                "files": _list_context_files(),
                "llm_calls": calls,
                "worker_calls": worker_calls,
                "worker_ready": worker_ready,
                "in_flight": inflight,
                "failures": failures,
                "injected": injected,
                "hidden_issues": hidden,
            })
            return
        if path == "/debug/fail" and method == "POST":
            data = self._json_body(self._read_body())
            if data.get("reset"):
                with STATE_LOCK:
                    FAILURES.clear()
                self._send_json(200, {"failures": {}})
                return
            for key, value in data.items():
                if key not in KNOWN_FAILURES:
                    self._send_json(400, {"error": f"unknown failure key: {key}"})
                    return
                try:
                    FAILURES[key] = max(0, int(value))
                except Exception:
                    self._send_json(400, {"error": f"invalid count for {key}"})
                    return
            with STATE_LOCK:
                snapshot = dict(FAILURES)
            self._send_json(200, {"failures": snapshot})
            return
        if path == "/debug/delay" and method == "POST":
            data = self._json_body(self._read_body())
            with STATE_LOCK:
                for key, value in data.items():
                    if key in ("merge", "get_issue", "extract", "aggregate"):
                        DELAYS[key] = max(0.0, float(value or 0))
            self._send_json(200, {"delays": dict(DELAYS)})
            return
        if path == "/debug/tamper" and method == "POST":
            data = self._json_body(self._read_body())
            try:
                commit = _commit_main_file(str(data.get("path") or ""),
                                           str(data.get("content") or ""))
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"main_sha": commit})
            return
        m = re.match(r"^/debug/issue/(\d+)$", path)
        if m and method == "POST":
            number = int(m.group(1))
            data = self._json_body(self._read_body())
            with STATE_LOCK:
                if "hidden" in data:
                    if data["hidden"]:
                        HIDDEN_ISSUES.add(number)
                    else:
                        HIDDEN_ISSUES.discard(number)
                issue = ISSUES.get(number)
                if issue is not None:
                    for key in ("title", "body", "state", "labels", "updated_at", "created_at"):
                        if key in data:
                            issue[key] = data[key]
                    if "comments" in data and isinstance(data["comments"], list):
                        COMMENTS[number] = data["comments"]
                result = copy.deepcopy(issue) if issue is not None else None
                hidden = number in HIDDEN_ISSUES
            self._send_json(200, {"issue": result, "hidden": hidden})
            return
        if path.startswith("/api/v5/repos/owner/issues"):
            self._vcs_api(method, path, qs)
            return
        self._send_json(404, {"message": "Not Found", "path": path})

    @staticmethod
    def _json_body(body: bytes) -> dict:
        if not body:
            return {}
        try:
            parsed = json.loads(body.decode("utf-8"))
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _git_backend(self, method: str, parsed, path: str) -> None:
        body = self._read_body() if method in ("POST", "PUT", "PATCH") else b""
        env = os.environ.copy()
        env.update({
            "GIT_PROJECT_ROOT": GIT_ROOT,
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path,
            "QUERY_STRING": parsed.query,
            "REQUEST_METHOD": method,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_ADDR": self.client_address[0],
        })
        proto = self.headers.get("Git-Protocol")
        if proto:
            env["GIT_PROTOCOL"] = proto
        proc = subprocess.run(
            [GIT_HTTP_BACKEND], input=body, env=env, capture_output=True, timeout=60)
        out = proc.stdout or b""
        idx = out.find(b"\r\n\r\n")
        sep = 4
        if idx < 0:
            idx = out.find(b"\n\n")
            sep = 2
        if idx < 0:
            print(f"[mock] git backend bad output rc={proc.returncode} "
                  f"stderr={proc.stderr[:300]!r}", flush=True)
            self._send_text(500, "git backend error")
            return
        header_blob = out[:idx].decode("latin-1")
        payload = out[idx + sep:]
        status = 200
        headers: dict[str, str] = {}
        for line in header_blob.splitlines():
            if not line.strip():
                continue
            name, _, value = line.partition(":")
            lname = name.strip().lower()
            if lname == "status":
                try:
                    status = int(value.strip().split()[0])
                except Exception:
                    status = 200
            elif lname in ("content-type", "cache-control", "expires", "pragma",
                           "content-disposition", "location"):
                headers[name.strip()] = value.strip()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(payload)

    def _vcs_api(self, method: str, path: str, qs: dict) -> None:
        body = self._read_body() if method in ("POST", "PUT", "PATCH") else b""
        data = self._json_body(body)

        m = re.match(r"^/api/v5/repos/owner/issues/issues/(\d+)$", path)
        if m and method == "GET":
            number = int(m.group(1))
            with STATE_LOCK:
                hidden = number in HIDDEN_ISSUES
                issue = copy.deepcopy(ISSUES.get(number))
            if hidden or issue is None:
                self._send_json(404, {"message": "Issue Not Found"})
                return
            if _take_failure("get_issue"):
                self._send_json(503, {"message": "injected get_issue failure"})
                return
            delay = _take_delay("get_issue")
            if delay > 0:
                _inflight("get_issue", 1)
                try:
                    time.sleep(delay)
                finally:
                    _inflight("get_issue", -1)
            issue["html_url"] = f"https://mock/owner/issues/issues/{number}"
            issue["user"] = issue.get("author")
            self._send_json(200, issue)
            return

        m = re.match(r"^/api/v5/repos/owner/issues/issues/(\d+)/comments$", path)
        if m and method == "GET":
            number = int(m.group(1))
            with STATE_LOCK:
                if number in HIDDEN_ISSUES:
                    comments = None
                else:
                    comments = copy.deepcopy(COMMENTS.get(number, []))
            if comments is None:
                self._send_json(404, {"message": "Issue Not Found"})
                return
            self._send_json(200, comments)
            return

        if path == "/api/v5/repos/owner/issues" and method == "GET":
            self._send_json(200, {"name": "issues", "default_branch": "main",
                                  "full_name": "owner/issues"})
            return

        m = re.match(r"^/api/v5/repos/owner/issues/contents/(.+)$", path)
        if m and method == "GET":
            ref = (qs.get("ref") or ["main"])[0] or "main"
            file_path = m.group(1)
            if _take_failure("get_file"):
                self._send_json(503, {"message": "injected get_file failure"})
                return
            raw = _show_file(ref, file_path)
            if raw is None:
                self._send_json(404, {"message": "Not Found"})
                return
            self._send_json(200, {
                "type": "file",
                "encoding": "base64",
                "size": len(raw),
                "name": os.path.basename(file_path),
                "path": file_path,
                "content": base64.b64encode(raw).decode("ascii"),
            })
            return

        if path == "/api/v5/repos/owner/issues/pulls" and method == "GET":
            state = (qs.get("state") or ["all"])[0]
            head = (qs.get("head") or [""])[0]
            branch = head.split(":", 1)[1] if ":" in head else head
            try:
                page = int((qs.get("page") or ["1"])[0])
            except Exception:
                page = 1
            with STATE_LOCK:
                items = copy.deepcopy(PRS)
            if state != "all":
                items = [p for p in items if p.get("state") == state]
            if branch:
                items = [p for p in items
                         if str((p.get("head") or {}).get("ref") or "") == branch]
            if page > 1:
                items = []
            self._send_json(200, items)
            return

        if path == "/api/v5/repos/owner/issues/pulls" and method == "POST":
            head = str(data.get("head") or "")
            base = str(data.get("base") or "main")
            if not head or not _ref_sha(f"refs/heads/{head}"):
                self._send_json(422, {"message": "head branch missing"})
                return
            with STATE_LOCK:
                number = NEXT_PR[0]
                NEXT_PR[0] += 1
                pr = {
                    "number": number,
                    "title": data.get("title") or "",
                    "body": data.get("body") or "",
                    "state": "open",
                    "merged": False,
                    "head": {"ref": head, "sha": _ref_sha(f"refs/heads/{head}")},
                    "base": {"ref": base},
                    "html_url": f"https://mock/owner/issues/pulls/{number}",
                }
                PRS.append(pr)
                result = copy.deepcopy(pr)
            self._send_json(201, result)
            return

        m = re.match(r"^/api/v5/repos/owner/issues/pulls/(\d+)$", path)
        if m and method == "GET":
            number = int(m.group(1))
            with STATE_LOCK:
                pr = next((p for p in PRS if p["number"] == number), None)
                result = copy.deepcopy(pr) if pr else None
            if result is None:
                self._send_json(404, {"message": "Not Found"})
                return
            self._send_json(200, result)
            return

        m = re.match(r"^/api/v5/repos/owner/issues/pulls/(\d+)/merge$", path)
        if m and method == "PUT":
            number = int(m.group(1))
            with STATE_LOCK:
                pr = next((p for p in PRS if p["number"] == number), None)
            if pr is None:
                self._send_json(404, {"message": "Not Found"})
                return
            delay = _take_delay("merge")
            if delay > 0:
                time.sleep(delay)
            if _take_failure("merge_pr"):
                self._send_json(503, {"message": "injected merge_pr failure"})
                return
            with STATE_LOCK:
                result = _merge_pr(pr)
                pr_copy = copy.deepcopy(pr)
            if "error" in result:
                self._send_json(422, {"message": result["error"], "pr": pr_copy})
                return
            self._send_json(200, result)
            return

        self._send_json(404, {"message": "Not Found", "path": path, "method": method})


def _llm_result(prompt: str) -> tuple[str, dict, str, list]:
    if "cross-issue similar grouping" in prompt:
        units = sorted(set(re.findall(r"[A-Za-z0-9_-]+-issue-\d+", prompt)))
        payload = {
            "groups": [{
                "heading": "cache-module的缓存功能",
                "entries": [{"unit_key": u, "line": f"{u} 相关缓存问题。"} for u in units],
            }]
        }
        return "aggregate", payload, "", units
    title_match = re.search(r"(?m)^Issue: (.+)$", prompt)
    title = title_match.group(1).strip() if title_match else ""
    if "跨租户" in prompt:
        heading = "cache-module的缓存键功能"
        abstract = "Issue 1 摘要：缓存键缺少租户导致跨租户读取旧数据。"
        overview = ("Issue 1 详细说明：多租户环境下缓存键未包含租户，"
                    "导致租户 B 命中租户 A 的缓存，需要将租户维度加入缓存键。")
        line = "缓存键未包含租户维度，导致跨租户数据污染。"
    elif "热点接口" in prompt:
        heading = "cache-module的缓存击穿功能"
        abstract = "Issue 2 摘要：热点接口缓存过期时数据库被并发查询打满。"
        overview = ("Issue 2 详细说明：热点缓存过期瞬间大量请求绕过缓存直达数据库，"
                    "需要加入互斥重建与批量查询优化。")
        line = "热点缓存过期时缺少互斥重建，数据库被并发请求打满。"
    elif "缓存预热" in prompt:
        heading = "cache-module的缓存预热功能"
        abstract = "Issue 3 摘要：缓存预热任务并发重复执行。"
        overview = "Issue 3 详细说明：实例重启后预热任务缺少互斥与幂等保护，需要补充控制。"
        line = "缓存预热任务并发重复执行，产生无效加载。"
    elif "瞬时失败" in prompt:
        heading = "cache-module的缓存重试功能"
        abstract = "Issue 4 摘要：抽取后端瞬时失败后按退避重试。"
        overview = "Issue 4 详细说明：失败任务保留在队列中按退避策略重试，成功后发布。"
        line = "抽取失败需要退避重试且不能丢失任务。"
    elif "发布合并失败" in prompt:
        heading = "cache-module的发布恢复功能"
        abstract = "Issue 5 摘要：发布合并失败后保留 ready 产物并重试。"
        overview = "Issue 5 详细说明：合并失败不触发重新抽取，重试时复用滚动分支和开放 PR。"
        line = "发布失败保留产物并复用开放 PR 重试。"
    elif "锁竞争" in prompt:
        heading = "cache-module的锁竞争功能"
        abstract = "Issue 6 摘要：目标锁被占用时发布等待。"
        overview = "Issue 6 详细说明：发布前需要获取目标分布式锁，锁释放后继续发布。"
        line = "目标锁竞争时发布等待，不产生脏写。"
    elif "最小刷新间隔" in prompt:
        heading = "cache-module的缓存合并功能"
        abstract = "Issue 7 摘要：重复事件按最小刷新间隔合并。"
        overview = "Issue 7 详细说明：最小刷新间隔内的重复事件不重置队列，force 刷新绕过限制。"
        line = "重复事件在最小刷新间隔内合并，force 可绕过。"
    elif "Worker 抽取后端" in prompt:
        heading = "cache-module的Worker抽取功能"
        abstract = "Issue 8 摘要：worker 抽取后端通过任务表执行抽取。"
        overview = "Issue 8 详细说明：任务入队后由执行方写回 result_text，适配器轮询读取并发布。"
        line = "worker 抽取后端通过任务队列执行并回读结果。"
    elif "并发更新" in prompt:
        heading = "cache-module的并发更新功能"
        abstract = "Issue 9 摘要：并发更新期间旧结果不得覆盖新版本。"
        overview = "Issue 9 详细说明：源内容在抽取过程中变化时，新触发必须保留并最终发布新版本。"
        line = "并发更新以最新快照为准，旧结果不得覆盖。"
    elif "图片数量上限" in prompt:
        heading = "cache-module的图片数量限制功能"
        abstract = "Issue 14 摘要：图片数量超过上限时只读取配置数量的图片。"
        overview = "Issue 14 详细说明：超出 asset_max_images 的图片应直接标记错误而不发起网络请求。"
        line = "超过图片上限的引用不下载并记录错误标记。"
    elif "并发入队" in prompt:
        heading = "cache-module的并发入队功能"
        abstract = "Issue 摘要：并发入队请求合并到同一队列行。"
        overview = "Issue 详细说明：webhook 与刷新并发到达时只保留一个待处理工作项。"
        line = "并发入队请求去重并安全入队。"
    else:
        heading = "cache-module的缓存功能"
        abstract = "Issue 摘要。"
        overview = "Issue 详细说明。"
        line = "缓存相关问题。"
    payload = {
        "abstract": abstract,
        "overview": overview,
        "topics": [{"heading": heading, "line": line}],
        "images": [],
    }
    return "extract", payload, title, []


class LlmHandler(MockBase):
    def do_GET(self):
        if self.path == "/health":
            self._send_text(200, "ok")
            return
        self._send_text(404, "not found")

    def do_POST(self):
        body = self._read_body()
        try:
            request = json.loads(body.decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": "invalid json"})
            return
        messages = request.get("messages") or []
        last = messages[-1] if messages else {}
        content = last.get("content")
        image_count = 0
        if isinstance(content, list):
            text_parts = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    text_parts.append(str(part.get("text") or ""))
                elif part.get("type") == "image_url":
                    image_count += 1
            prompt = "\n".join(text_parts)
        else:
            prompt = str(content or "")

        kind = "aggregate" if "cross-issue similar grouping" in prompt else "extract"
        failure_key = "llm_aggregate" if kind == "aggregate" else "llm_extract"
        if _take_failure(failure_key):
            self._send_json(503, {"error": f"injected {kind} failure"})
            return
        delay = _take_delay(kind)
        if delay > 0:
            _inflight(kind, 1)
            try:
                time.sleep(delay)
            finally:
                _inflight(kind, -1)
        kind, payload, title, units = _llm_result(prompt)
        with STATE_LOCK:
            LLM_CALLS.append({
                "kind": kind,
                "image_count": image_count,
                "has_images": image_count > 0,
                "title": title,
                "units": units if kind == "aggregate" else [],
                "prompt_head": prompt[:100],
            })
            call_number = len(LLM_CALLS)
        response = {
            "id": f"chatcmpl-e2e-{call_number}",
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant",
                            "content": json.dumps(payload, ensure_ascii=False)},
                "finish_reason": "stop",
            }],
        }
        self._send_json(200, response)


def _worker_loop() -> None:
    import pymysql

    conn = None
    while True:
        try:
            if conn is None:
                conn = pymysql.connect(
                    host=os.environ.get("DEVOPS_DB_HOST", "mysql"),
                    port=int(os.environ.get("DEVOPS_DB_PORT", "3306") or 3306),
                    user=os.environ.get("DEVOPS_DB_USER", "grape"),
                    password=os.environ.get("DEVOPS_DB_PASSWORD", ""),
                    database=os.environ.get("DEVOPS_DB_NAME", "grape_db"),
                    charset="utf8mb4",
                    autocommit=True,
                )
                with STATE_LOCK:
                    WORKER_READY[0] = True
            cur = conn.cursor()
            cur.execute(
                "SELECT id, prompt FROM agent_tasks "
                "WHERE event_type=%s AND status=%s ORDER BY created_at ASC, id ASC LIMIT 10",
                ("grape_context_extract", "queued"),
            )
            rows = cur.fetchall() or []
            for task_id, prompt in rows:
                kind, payload, title, units = _llm_result(str(prompt or ""))
                with STATE_LOCK:
                    WORKER_CALLS.append({
                        "kind": kind,
                        "title": title,
                        "units": units if kind == "aggregate" else [],
                        "prompt_head": str(prompt or "")[:100],
                    })
                cur.execute(
                    "UPDATE agent_tasks SET status=%s, result_text=%s, completed_at=%s "
                    "WHERE id=%s AND status=%s",
                    ("completed", json.dumps(payload, ensure_ascii=False),
                     time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     task_id, "queued"),
                )
            cur.close()
        except Exception as exc:
            print(f"[mock] worker loop error: {exc}", flush=True)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            conn = None
            with STATE_LOCK:
                WORKER_READY[0] = False
        time.sleep(0.2)


def _serve_https() -> None:
    httpd = ThreadingHTTPServer(("0.0.0.0", 443), HttpsHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    print("[mock] https vcs+git listening on 443", flush=True)
    httpd.serve_forever()


def _serve_llm() -> None:
    httpd = ThreadingHTTPServer(("0.0.0.0", 8000), LlmHandler)
    print("[mock] llm listening on 8000", flush=True)
    httpd.serve_forever()


def main() -> None:
    os.makedirs(DATA, exist_ok=True)
    _init_repo()
    threading.Thread(target=_serve_llm, daemon=True).start()
    threading.Thread(target=_worker_loop, daemon=True).start()
    _serve_https()


if __name__ == "__main__":
    main()
