import ast
import os

import pytest
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

_SRC = Path(__file__).resolve().parent.parent.parent / "src"
_TESTS = Path(__file__).resolve().parent
_APP_JS = _SRC / "api" / "frontend" / "shell" / "js" / "app.js"
_INDEX_HTML = _SRC / "api" / "frontend" / "shell" / "index.html"


def _js_brace_depth_at(line_no: int, lines: list) -> int:
    depth = 0
    for line in lines[: line_no - 1]:
        code = re.sub(r"'[^']*'|\"[^\"]*\"", "", line)
        code = code.split("//")[0]
        depth += code.count("{") - code.count("}")
    return depth



def test_uc13_appjs_strip_prefix_closure():
    lines = _APP_JS.read_text(encoding="utf-8").splitlines()
    fn_line = next(i for i, l in enumerate(lines, 1) if "function stripRepoPrefix" in l)
    next_fn = next((i for i, l in enumerate(lines[fn_line:], fn_line + 1)
                    if re.match(r"function \w+", l.strip())), None)
    assert next_fn is not None, "stripRepoPrefix 后未找到任何 function 声明"
    depth = _js_brace_depth_at(next_fn, lines)
    assert depth == 0, (
        f"app.js line {next_fn} 的 function 声明出现在大括号深度 {depth}（应为 0）——"
        "stripRepoPrefix 未在其 return 后闭合（36ca1cfb4 截断形态回潮）"
    )


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_uc13_appjs_toplevel_reachable():
    if shutil.which("node") is None:
        import pytest
        pytest.skip("node 不可用，实弹段跳过（结构守卫见 test_uc13_appjs_strip_prefix_closure）")
    r = subprocess.run(["node", "--check", str(_APP_JS)], capture_output=True, text=True)
    assert r.returncode == 0, f"node --check 失败: {r.stderr}"

    harness = r'''
const fs=require('fs');
globalThis.window=globalThis;
window.addEventListener=()=>{};window.removeEventListener=()=>{};
globalThis.document={addEventListener:()=>{},removeEventListener:()=>{},getElementById:()=>null,querySelector:()=>null,querySelectorAll:()=>[],createElement:()=>({style:{},classList:{add:()=>{},remove:()=>{}},setAttribute:()=>{},appendChild:()=>{}}),body:{appendChild:()=>{}},head:{appendChild:()=>{}}};
globalThis.localStorage={getItem:()=>null,setItem:()=>{},removeItem:()=>{}};
globalThis.location={href:'',pathname:'/',search:'',hash:''};
globalThis.fetch=()=>Promise.resolve({ok:true,json:()=>Promise.resolve({})});
globalThis.setInterval=()=>{};globalThis.requestAnimationFrame=()=>{};
globalThis.API={get:()=>Promise.resolve({platforms:[]}),post:()=>Promise.resolve({})};
globalThis.I18N={t:(k)=>k};
let crashed=false;
try{ (0,eval)(fs.readFileSync(process.argv.pop(),'utf8')); }
catch(e){ crashed=true; console.log('CRASH: '+e.message); }
console.log(crashed?'RESULT:CRASH':'RESULT:OK');
'''
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / "uc13_eval_appjs.js"
    tmp.write_text(harness, encoding="utf-8")
    r = subprocess.run(["node", str(tmp), str(_APP_JS)], capture_output=True, text=True,
                       timeout=60)
    assert "RESULT:OK" in r.stdout, f"app.js 直接 eval 加载失败: {r.stdout} {r.stderr}"


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_uc13_appjs_host_from_catalog():
    if shutil.which("node") is None:
        import pytest
        pytest.skip("node 不可用，实弹段跳过")
    harness = r'''
const fs=require('fs');
globalThis.window=globalThis;
window.addEventListener=()=>{};window.removeEventListener=()=>{};
globalThis.document={addEventListener:()=>{},getElementById:()=>null,querySelector:()=>null,querySelectorAll:()=>[],createElement:()=>({style:{},classList:{add:()=>{},remove:()=>{}},setAttribute:()=>{},appendChild:()=>{}}),body:{appendChild:()=>{}},head:{appendChild:()=>{}}};
globalThis.localStorage={getItem:()=>null,setItem:()=>{},removeItem:()=>{}};
globalThis.location={href:'',pathname:'/',search:'',hash:''};
globalThis.fetch=()=>Promise.resolve({ok:true,json:()=>Promise.resolve({})});
globalThis.setInterval=()=>{};globalThis.requestAnimationFrame=()=>{};
globalThis.API={get:()=>Promise.resolve({platforms:[{provider:'gitee',host:'gitee.com'},{provider:'github',host:'github.com'},{provider:'gitcode',host:'gitcode.com'}]}),post:()=>Promise.resolve({})};
globalThis.I18N={t:(k)=>k};
(0,eval)(fs.readFileSync(process.argv.pop(),'utf8'));
const assert=(c,m)=>{if(!c){console.error('ASSERT_FAIL: '+m);process.exit(1);}};
assert(stripRepoPrefix('github:a/b')==='a/b','strip github prefix');
assert(stripRepoPrefix('a/b')==='a/b','bare key passthrough');
assert(typeof window._repoWebHost==='function','_repoWebHost top-level');
// S103 竞态窗口修复后：目录未载入时按已知前缀同步兜底（gitee→gitee.com），
// 不再误跳 gitcode.com——与 UC13②b docstring「gitee host 不再回退 gitcode.com」一致
assert(_repoWebHost('gitee:o/r')==='gitee.com','known-prefix sync fallback in race window');
_appLoadVcsCatalog().then(()=>{
  assert(_repoWebHost('gitee:o/r')==='gitee.com','gitee host from catalog');
  assert(_repoWebHost('github:o/r')==='github.com','github host from catalog');
  assert(_repoWebHost('o/r')==='gitcode.com','bare key fallback gitcode');
  assert(_repoWebLink('gitee:o/r','o/r')==='https://gitee.com/o/r','web link from catalog');
  console.log('UC13_FUNCS_OK');
}).catch(e=>{console.error('CRASH: '+e.message);process.exit(1);});
'''
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / "uc13_funcs_appjs.js"
    tmp.write_text(harness, encoding="utf-8")
    r = subprocess.run(["node", str(tmp), str(_APP_JS)], capture_output=True, text=True,
                       timeout=60)
    assert "UC13_FUNCS_OK" in r.stdout, f"行为验证失败: {r.stdout} {r.stderr}"

    m = re.search(r'app\.js\?v=(\d+)', _INDEX_HTML.read_text(encoding="utf-8"))
    assert m and int(m.group(1)) >= 216, "app.js 缓存版本应随本批修复递增（?v=216 起）"



def test_uc14_gitee_url_redaction():
    from src.domains.runtime.vcs.providers.gitee import _redact_url
    u1 = "https://gitee.com/api/v5/repos/o/r/issues?access_token=SECRET123&per_page=20"
    u2 = "https://gitee.com/api/v5/repos/o/r/issues?per_page=20&access_token=SECRET123"
    u3 = "https://gitee.com/api/v5/repos/o/r/issues"
    r1, r2, r3 = _redact_url(u1), _redact_url(u2), _redact_url(u3)
    assert "SECRET123" not in r1 and r1.endswith("access_token=***&per_page=20")
    assert "SECRET123" not in r2 and "per_page=20&access_token=***" in r2
    assert r3 == u3, "无凭据 URL 不应被改写"
    src = (_SRC / "domains" / "runtime" / "vcs" / "providers" / "gitee.py").read_text(encoding="utf-8")
    assert re.search(r"raise UpstreamAPIError\(method,\s*_redact_url\(url\)", src), (
        "gitee HTTPError 路径未走 _redact_url——token 会随 UpstreamAPIError 进日志"
    )



def test_uc15_no_root_hardcoded_paths():
    offenders = []
    pat = re.compile(r"""Path\(\s*['"]/root/""")
    for py in sorted(_TESTS.rglob("*.py")):
        if py == Path(__file__):
            continue
        for i, line in enumerate(py.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if pat.search(line):
                offenders.append(f"{py.relative_to(_TESTS.parent)}:{i}")
    assert not offenders, f"/root 硬编码 Path 构造残留（其他环境 PermissionError 全红）: {offenders}"


def test_uc15_platform_card_no_duplicate_fields():
    src = (_SRC / "domains" / "runtime" / "vcs" / "platform_card.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "PlatformCard":
            anns = [n.target.id for n in node.body if isinstance(n, ast.AnnAssign)]
            dups = sorted(x for x in set(anns) if anns.count(x) > 1)
            assert not dups, f"PlatformCard 重复字段: {dups}"


def test_uc15_db_no_duplicate_s80b_block():
    db_lines = (_SRC / "domains" / "mgmt" / "user" / "db.py").read_text(encoding="utf-8").splitlines()
    idx = next((i for i, l in enumerate(db_lines) if "def get_webhook_verify_token" in l), None)
    assert idx is not None, "get_webhook_verify_token 不存在"
    body = db_lines[idx: idx + 120]
    seen = {}
    for i in range(len(body) - 6):
        key = "\n".join(body[i: i + 6])
        if len(key.strip()) > 80:
            if key in seen:
                raise AssertionError(
                    f"get_webhook_verify_token 存在逐字重复块（line {seen[key]+idx+1} 与 {i+idx+1}）"
                )
            seen[key] = i


def test_uc15_sqlalchemy_in_requirements():
    req = (_TESTS.parent / "requirements.txt").read_text(encoding="utf-8")
    local = (_TESTS.parent / "requirements-local.txt").read_text(encoding="utf-8")
    worker = (_TESTS.parent / "requirements-worker.txt").read_text(encoding="utf-8")
    assert re.search(r"(?i)^sqlalchemy\s*>=", req, re.M), "requirements.txt 缺 SQLAlchemy"
    assert re.search(r"(?i)^sqlalchemy\s*>=", local, re.M), "requirements-local.txt 缺 SQLAlchemy"
    assert re.search(r"(?i)^sqlalchemy\s*>=", worker, re.M), (
        "requirements-worker.txt 缺 SQLAlchemy>=2.0 —— chat token 注入链/身份解析"
        "依赖 persistence ORM（D85），缺失则 import 被吞、token 静默为空"
    )
    assert re.search(r"(?i)^fastapi\s*>=", worker, re.M), (
        "requirements-worker.txt 缺 fastapi —— deps.py 顶层 from fastapi import（D85）"
    )
