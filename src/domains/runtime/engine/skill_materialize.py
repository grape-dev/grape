
import os

import hashlib

import logging

import math

import re

import shlex

import shutil

import threading

import time

import uuid

import zipfile

_log_fallback = logging.getLogger(__name__)

try:
    from src.kernel.config import log as _log
except Exception:
    _log = _log_fallback

TMP_PREFIX = ".tmp"

FALLBACK_FILENAME = "FALLBACK.md"


# 技能入口文件名：物化是否可用的判据与写入顺序都以它为准（两条物化路径同一常量）。
SKILL_MD_FILENAME = "SKILL.md"
SKILL_ENTRY_MISSING = SKILL_MD_FILENAME
SKILL_ENTRY_UNREADABLE = f"{SKILL_MD_FILENAME}:unreadable"

OBS_REF_KEY = "__obs_key__"

_CROSS_SKILL_LOGGED: set = set()

_UTF8_BOM = b"\xef\xbb\xbf"

# Binary extensions that must never be treated as text even if their bytes
# happen to decode as UTF-8 (e.g. a BOM followed by control bytes).
_BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".tif", ".tiff",
    ".pdf", ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".tar",
    ".bin", ".exe", ".dll", ".so", ".dylib", ".o", ".a", ".pyc", ".pyo",
    ".class", ".jar", ".wasm", ".whl",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".mov", ".avi", ".mkv", ".webm", ".wav", ".flac", ".ogg",
    ".db", ".sqlite", ".sqlite3",
})


class SkillWriteMismatch(RuntimeError):
    pass


def strip_utf8_bom_text(text: str) -> str:
    text = text if isinstance(text, str) else str(text)
    while text.startswith("\ufeff"):
        text = text[1:]
    return text


def normalize_skill_text(text: str) -> str:
    """Shared text contract: strip only a leading UTF-8 BOM, preserve line endings."""
    return strip_utf8_bom_text(text)


def is_skill_text_file(name: str, data: bytes | None = None) -> bool:
    """Unified text predicate shared by every materialization path.

    A file is text only when all of these hold: its extension is not a known
    binary type, its bytes decode as UTF-8, and its bytes contain no NUL
    (NUL bytes indicate binary payloads such as a BOM-prefixed ``asset.bin``).
    Anything else is binary and must be left byte-for-byte untouched. When
    ``data`` is omitted the name is only a candidate; callers that touch bytes
    pass them in to decide.
    """
    ext = os.path.splitext(str(name or "").lower())[1]
    if ext in _BINARY_EXTS:
        return False
    if data is None:
        return True
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def normalize_skill_text_bytes(raw: bytes, name: str = "") -> bytes:
    """Strip repeated UTF-8 BOM prefix from UTF-8 text; leave binary untouched."""
    if not is_skill_text_file(name, raw):
        return raw
    while raw.startswith(_UTF8_BOM):
        raw = raw[len(_UTF8_BOM):]
    return raw


def write_skill_text_exact(dest: str, content: str) -> int:
    data = strip_utf8_bom_text(content).encode("utf-8")
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)
    with open(dest, "rb") as f:
        actual = f.read()
    if actual != data:
        raise SkillWriteMismatch(
            f"{dest}: wrote {len(data)} bytes, read back {len(actual)} bytes")
    return len(data)


def normalize_skill_dir_text(skill_dir: str) -> int:
    if not os.path.isdir(skill_dir):
        return 0
    changed = 0
    for root, dirs, files in os.walk(skill_dir):
        dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", "__MACOSX", ".git"))
        for name in sorted(files):
            path = os.path.join(root, name)
            try:
                with open(path, "rb") as fp:
                    raw = fp.read()
                data = normalize_skill_text_bytes(raw, name)
                if data == raw:
                    continue
                with open(path, "wb") as fp:
                    fp.write(data)
                with open(path, "rb") as fp:
                    actual = fp.read()
                if actual != data:
                    raise SkillWriteMismatch(
                        f"{path}: wrote {len(data)} bytes, read back {len(actual)} bytes")
                changed += 1
            except OSError as exc:
                _log.warning(f"[skill] normalize text failed for {path}: {exc}")
    return changed


def strip_bom_skill_dir_text(skill_dir: str) -> int:
    return normalize_skill_dir_text(skill_dir)


def split_obs_reference(files) -> tuple[dict, str]:
    """把一个技能的 files 拆成 ``(可落盘内容, OBS 对象键)``。

    两种载荷形态共存：全量内容 ``{rel: content}``、引用标记
    ``{"__obs_key__": key}``。混合载荷按内容落盘并同时返回对象键，调用方可优先
    用键取原始 zip（含二进制）。非法/空载荷返回 ``({}, "")``。
    """
    if not isinstance(files, dict):
        return {}, ""
    key = str(files.get(OBS_REF_KEY) or "").strip()
    content = {rel: body for rel, body in files.items() if rel != OBS_REF_KEY}
    return content, key

# 档位名（与 skill 表 scope 取值一致：运行时域唯一来源）。
SCOPE_OFFICIAL = "official"
SCOPE_REPO = "repo"
SCOPE_USER = "user"
_SCOPED_DIR_SCOPES = frozenset((SCOPE_OFFICIAL, SCOPE_REPO, SCOPE_USER))


def official_fallback_allowed(scope: str) -> bool:
    """同名/异名官方包回退是否适用于绑定档位。

    仅绑定档为 official 或无档位旧载荷允许回退官方包；user/repo 档主来源失败必须走
    degraded + FALLBACK.md，不得用同名官方内容顶替执行（Issue #6837）。
    """
    _scope = (scope or "").strip()
    return not _scope or _scope == SCOPE_OFFICIAL

# 档位目录分段符；owner 片段禁用全部出现字符，反解才能按固定索引切分。
_DIR_SEP = "__"

# owner_id → 目录友好片段：仅保留 [A-Za-z0-9.-]（`_` 亦替换，片段内不得出现分段符）。
_OWNER_SLUG_ILLEGAL = re.compile(r"[^A-Za-z0-9.-]")

# owner 片段可读部分长度上限；尾部固定附 owner 的 sha1 前 8 位，使「不同 owner 归一
# 到同一可见串」仍落不同目录（片段必须单射，否则同名跨档仍互相覆盖）。
_OWNER_SLUG_MAX = 48
_OWNER_HASH_LEN = 8
# owner 为空的档位占位（可按 scope + name 反查）。
_OWNER_SLUG_EMPTY = "default"


def _materialized_owner_slug(scope: str, owner_id: str) -> str:
    """把 owner_id 压成可作目录名的片段（单射）。

    official 档无 owner 语义，固定 `official`；user/repo 档 owner 为空时用 `default`
    占位。可见串把非法字符替换为 '-'，因此可能把两个不同 owner 归一到同一串；
    尾部附 owner 哈希，使 `org/foo-bar` 与 `org-foo/bar` 仍落不同目录。
    """
    if (scope or "").strip() == SCOPE_OFFICIAL:
        return SCOPE_OFFICIAL
    owner = str(owner_id or "").strip()
    if not owner:
        return _OWNER_SLUG_EMPTY
    slug = _OWNER_SLUG_ILLEGAL.sub("-", owner)[:_OWNER_SLUG_MAX]
    digest = hashlib.sha1(owner.encode("utf-8")).hexdigest()[:_OWNER_HASH_LEN]
    return f"{slug}-{digest}"


def materialized_dir_name(scope: str, owner_id: str, skill_name: str) -> str:
    """同名跨档技能互不覆盖的确定性目录名：`<scope>__<owner_slug>__<name>`。

    scope 为空时返回原技能名（未知档位的旧调用/存量目录按名兼容，行为不变）。
    """
    name = str(skill_name or "").strip()
    scope = (scope or "").strip()
    if not name:
        return ""
    if not scope:
        return name
    return f"{scope}{_DIR_SEP}{_materialized_owner_slug(scope, owner_id)}{_DIR_SEP}{name}"


def parse_materialized_dir_name(entry: str) -> tuple:
    """反解目录名 → `(scope, owner_slug, skill_name)`；非档位目录返回 `("", "", entry)`。"""
    entry = str(entry or "")
    if not entry or entry.startswith(TMP_PREFIX):
        return "", "", entry
    parts = entry.split(_DIR_SEP, 2)
    if len(parts) == 3 and parts[0] in _SCOPED_DIR_SCOPES:
        return parts[0], parts[1], parts[2]
    return "", "", entry


def _find_scoped_dir(skills_root: str, skill_name: str, scope: str = "",
                     owner_id: str = "") -> str:
    """在 skills_root 下按档位键反查实际目录；唯一命中才返回（避免歧义误取）。"""
    name = str(skill_name or "").strip()
    if not name or not os.path.isdir(skills_root):
        return ""
    scope = (scope or "").strip()
    want_owner = _materialized_owner_slug(scope, owner_id) if owner_id else ""
    matches = []
    try:
        entries = sorted(os.listdir(skills_root))
    except OSError:
        return ""
    for entry in entries:
        e_scope, e_owner, e_name = parse_materialized_dir_name(entry)
        if not e_scope or e_name != name:
            continue
        if scope and e_scope != scope:
            continue
        if want_owner and e_owner != want_owner:
            continue
        matches.append(os.path.join(skills_root, entry))
    return matches[0] if len(matches) == 1 else ""


def resolve_materialized_dir(skills_root: str, skill_name: str, scope: str = "",
                             owner_id: str = "", for_write: bool = False) -> str:
    """物化目录解析单点（安装与读取共用）。

    - scope 为空：旧调用/存量目录按技能名兼容；旧目录不存在时反查唯一档位目录。
    - scope 非空：默认解析到档位目录；档位目录缺失且旧 `<name>` 目录存在时回退旧目录
      （升级期兼容读，不清空、不打断运行中任务）。
    - for_write=True：直接返回档位目录（安装落点），不做旧目录回退，避免新档位写进
      旧同名目录再次互相覆盖。
    """
    name = str(skill_name or "").strip()
    if not name:
        return skills_root
    legacy = os.path.join(skills_root, name)
    scope = (scope or "").strip()
    if not scope:
        if os.path.isdir(legacy):
            return legacy
        return _find_scoped_dir(skills_root, name) or legacy
    target = os.path.join(
        skills_root, materialized_dir_name(scope, owner_id, name))
    if for_write or os.path.isdir(target):
        return target
    if not owner_id:
        found = _find_scoped_dir(skills_root, name, scope)
        if found:
            return found
    if os.path.isdir(legacy):
        return legacy
    return target


def resolve_skill_recovery_dst(skills_root: str, skill_name: str,
                               scope: str = "", owner_id: str = "") -> str:
    """降级恢复落点单点：与 `write_skill_fallback` 的写入目标同一解析（for_write）。"""
    return resolve_materialized_dir(skills_root, skill_name, scope, owner_id,
                                    for_write=True)


def resolve_skill_tier(skill_id) -> dict:
    """`skill_id` → 技能档位 `{scope, owner_id, skill_path}`（读/写侧唯一解析）。

    同名跨档目录并存时按名反查必然歧义，档位只能由技能行解析（Issue #6837）。
    worker 无库时解析失败返回空档，调用方按「无档位/按名兼容」既有口径降级。
    """
    tier = {"scope": "", "owner_id": "", "skill_path": ""}
    try:
        sid = int(skill_id or 0)
    except (TypeError, ValueError):
        sid = 0
    if not sid:
        return tier
    try:
        from src.domains.mgmt.public import get_skill_by_id
        row = get_skill_by_id(sid) or {}
    except Exception as e:  # noqa: BLE001 - 无库/异常一律降级为无档位
        _log.warning(f"[skill] tier resolve failed (skill_id={sid}): {e}")
        return tier
    tier["scope"] = str(row.get("scope") or "")
    tier["owner_id"] = str(row.get("owner_id") or "")
    tier["skill_path"] = str(row.get("skill_path") or "")
    return tier


# prompt 的 layout 行是相对技能目录的（不含 skills 根），绝对路径替换命中不了；
# 落盘目录按档位定名后必须按落盘名重写（Issue #6837）。英文（prompt_builder）与
# 中文（autopilot 模板）两形态同处重写，worker 链与 direct 链共用。
_SKILL_LAYOUT_EN_TMPL = r"(layout: )%s(/SKILL\.md \(main\) plus )%s(/references/)"
_SKILL_LAYOUT_ZH_TMPL = r"(布局为 )%s(/SKILL\.md（主文件）与 )%s(/references/)"


def rewrite_prompt_skill_layout(prompt: str, skill_name: str,
                                materialized_name: str) -> str:
    """把 prompt 的技能 layout 行改写到实际落盘目录名；同名原样返回。"""
    name = str(skill_name or "").strip()
    actual = str(materialized_name or "").strip()
    if not prompt or not name or not actual or actual == name:
        return prompt
    out = prompt
    for tmpl in (_SKILL_LAYOUT_EN_TMPL, _SKILL_LAYOUT_ZH_TMPL):
        out = re.sub(tmpl % (re.escape(name), re.escape(name)),
                     lambda m: (f"{m.group(1)}{actual}{m.group(2)}"
                                f"{actual}{m.group(3)}"), out)
    return out

def _extract_cross_skill_prefix(ref: str, skill_name: str) -> str:
    head = ref.split("references/", 1)[0]
    if not head:
        return ""
    owner = head.rstrip("/").rsplit("/", 1)[-1]
    if owner and owner != skill_name:
        return owner
    return ""

def _rmtree_safe(path: str):
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass

def _dir_has_files(path: str) -> bool:
    for root, _dirs, fnames in os.walk(path):
        for fn in fnames:
            if os.path.isfile(os.path.join(root, fn)):
                return True
    return False

def prune_skill_residue(skills_root: str, skill_name: str = "",
                        tmp_prefix: str = "") -> list:
    removed: list = []
    root_ok = os.path.isdir(skills_root)
    if not root_ok:
        return removed
    try:
        entries = sorted(os.listdir(skills_root))
    except Exception:
        return removed
    for name in entries:
        full = os.path.join(skills_root, name)
        if tmp_prefix and name.startswith(tmp_prefix) and os.path.isdir(full):
            _rmtree_safe(full)
            removed.append(full)
            continue
        if skill_name and name == skill_name and os.path.isdir(full) \
                and not _dir_has_files(full):
            _rmtree_safe(full)
            removed.append(full)
    return removed

def parse_skill_md_references(skill_md_path: str, skill_name: str = "") -> list:
    skill_name = (skill_name
                  or os.path.basename(os.path.dirname(os.path.abspath(skill_md_path)))
                  or "").strip()
    try:
        with open(skill_md_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except Exception:
        return []
    return parse_skill_md_references_text(text, skill_name)

def parse_skill_md_references_text(skill_md_text: str, skill_name: str = "") -> list:
    refs = []
    skipped = 0
    for m in re.finditer(r"(?:([\w.-]+)/)?(references/[\w./-]+\.[\w]+)", skill_md_text or ""):
        prefix = m.group(1) or ""
        r = m.group(2).strip()
        if not r:
            continue
        if prefix and prefix != skill_name:
            skipped += 1
            continue
        if r not in refs:
            refs.append(r)
    if skipped and skill_name:
        key = f"{skill_name}:{skipped}"
        if key not in _CROSS_SKILL_LOGGED:
            _CROSS_SKILL_LOGGED.add(key)
            _log.info(f"[skill] skipped {skipped} cross-skill refs for skill {skill_name}")
    return refs

def classify_skill_entry(files) -> str:
    """内存态 skill_files 的入口分类（与 ``validate_skill_dir`` 落盘口径同源）。

    返回 ``"ok"`` / ``"empty"`` / ``"missing"``：SKILL.md 键在但正文空白 =
    空入口（与落盘侧 ``SKILL_ENTRY_UNREADABLE`` 同一事实，走重拉/降级链）；
    键不在或非字符串 = 入口缺失（fail-closed 拒绝写入）。调用方不得再用
    错误文案子串区分这两种事实。
    """
    files = split_obs_reference(files)[0] if isinstance(files, dict) else {}
    skill_md = files.get(SKILL_MD_FILENAME)
    if not isinstance(skill_md, str):
        return "missing"
    if not skill_entry_text_readable(skill_md):
        return "empty"
    return "ok"

def validate_skill_files(files, skill_name: str = "") -> tuple:
    files = split_obs_reference(files)[0] if isinstance(files, dict) else {}
    skill_md = files.get("SKILL.md")
    if not isinstance(skill_md, str) or not skill_entry_text_readable(skill_md):
        return False, ["SKILL.md"]
    missing = [ref for ref in parse_skill_md_references_text(skill_md, skill_name)
               if ref not in files]
    return (not missing), missing


def skill_entry_text_readable(text) -> bool:
    """入口正文是否可用：空串/纯空白/仅 BOM 一律不可用（文件侧与沙箱读回共用同一判据）。"""
    if isinstance(text, (bytes, bytearray)):
        try:
            text = bytes(text).decode("utf-8")
        except UnicodeDecodeError:
            return False
    elif not isinstance(text, str):
        return False
    return bool(strip_utf8_bom_text(text).strip())

def format_skill_materialize_failure(skill_name: str = "", missing=None, detail: str = "",
                                     *, skill_id: int = 0, version: str = "") -> str:
    """物化失败的结构化原因：技能名 / skill_id / 版本 / 缺失文件名 + 具体原因。"""
    parts = []
    if skill_name:
        parts.append(f"skill={skill_name}")
    if int(skill_id or 0):
        parts.append(f"skill_id={int(skill_id)}")
    parts.append(f"version={version or 'unknown'}")
    _missing = []
    for item in (missing or []):
        text = str(item).strip()
        if text and text not in _missing:
            _missing.append(text)
    if _missing:
        parts.append(f"missing={', '.join(_missing[:10])}")
    if detail:
        parts.append(detail)
    return " ".join(parts)


def skill_md_readable(skill_md_path: str) -> bool:
    try:
        with open(skill_md_path, "rb") as f:
            raw = f.read()
    except Exception:
        return False
    return skill_entry_text_readable(raw)

def skill_entry_readable(skills_root: str, skill_name: str) -> bool:
    """绑定技能的入口文档是否真的可用（存在且 strip 后非空）。"""
    if not str(skill_name or "").strip():
        return False
    return skill_md_readable(os.path.join(skills_root, skill_name, SKILL_MD_FILENAME))

def skill_entry_unreadable(meta: dict, skill_name: str) -> bool:
    """物化诊断里的结构化入口不可读判定（不依赖 reason 文案）。"""
    issues = ((meta or {}).get("entry_issues") or {}).get(str(skill_name or "").strip())
    return SKILL_ENTRY_UNREADABLE in list(issues or [])

def skill_detail_hint(skill_id=0) -> str:
    """已绑定技能时直接给出 skill_id 取内容命令，免去调用方先按名搜索。"""
    sid = int(skill_id or 0)
    if not sid:
        return ""
    return (f" (bound skill_id: {sid}; "
            f"`grape skills detail --skill_id {sid} --json-out`)")

def validate_skill_dir(skill_dir: str, expected_files=None, baseline_dir=None,
                       scope: str = "") -> tuple:
    missing = []
    if not os.path.isdir(skill_dir):
        return False, [skill_dir], [], {"baseline_available": False, "extra": [],
                                        "missing": [], "version": {}}
    skill_md = os.path.join(skill_dir, SKILL_MD_FILENAME)
    if not os.path.isfile(skill_md):
        missing.append(SKILL_ENTRY_MISSING)
    for rel in (expected_files or []):
        try:
            rel = _normalize_rel_path(rel)
        except ValueError:
            missing.append(str(rel))
            continue
        if rel and rel != SKILL_MD_FILENAME and not os.path.isfile(os.path.join(skill_dir, rel)):
            missing.append(rel)
    if os.path.isfile(skill_md):
        if not skill_md_readable(skill_md):
            missing.append("SKILL.md:unreadable")
        else:
            for ref in parse_skill_md_references(skill_md):
                if not os.path.isfile(os.path.join(skill_dir, ref)):
                    missing.append(ref)
    extra = []
    version_drift = None
    if baseline_dir is not None or scope:
        base = baseline_dir or resolve_baseline_dir(
            os.path.basename(os.path.normpath(skill_dir)))
        drift = compute_skill_drift(skill_dir, base)
        extra = drift.get("extra") or []
        version_drift = drift
    return (not missing), missing, extra, version_drift

def _atomic_install(tmp_dir: str, dst_dir: str) -> None:
    if os.path.isdir(dst_dir):
        ok = validate_skill_dir(dst_dir)[0]
        if ok:
            _rmtree_safe(tmp_dir)
            return
        _rmtree_safe(dst_dir)
    parent = os.path.dirname(dst_dir)
    os.makedirs(parent, exist_ok=True)
    os.rename(tmp_dir, dst_dir)

def record_skill_materialize_failure(meta, skill_name: str,
                                     version: str = "", missing=None) -> None:
    """记录本次失败的版本与缺失条目，供调用方写入降级说明（不改变失败判定）。"""
    if not isinstance(meta, dict) or not skill_name:
        return
    _missing = []
    for item in (missing or []):
        text = str(item).strip()
        if text and text not in _missing:
            _missing.append(text)
    meta.setdefault("failures", {})[skill_name] = {
        "version": version or "",
        "missing": _missing,
    }


def materialize_skill_files_atomic(skills_root: str, skill_name: str, files: dict,
                                   baseline_dir=None, scope: str = "",
                                   meta: dict | None = None, skill_id: int = 0,
                                   owner_id: str = "") -> tuple:
    if not skill_name:
        return False, "empty skill_name"
    files = split_obs_reference(files)[0] if isinstance(files, dict) else files
    if not files:
        prune_skill_residue(skills_root, skill_name)
        return False, "empty skill_files"
    os.makedirs(skills_root, exist_ok=True)
    tmp_dir = os.path.join(skills_root, f"{TMP_PREFIX}-{skill_name}-{uuid.uuid4().hex[:8]}")
    prune_skill_residue(skills_root, skill_name)

    def _fail(reason: str):
        _rmtree_safe(tmp_dir)
        prune_skill_residue(skills_root, skill_name)
        return False, reason

    try:
        expected = []
        for rel, content in files.items():
            try:
                rel = _normalize_rel_path(rel)
            except ValueError:
                return _fail(f"illegal relative path: {rel}")
            dest = os.path.join(tmp_dir, rel)
            write_skill_text_exact(dest, content if isinstance(content, str) else str(content))
            expected.append(rel)
        ok, missing, _extra, _vd = validate_skill_dir(tmp_dir, expected)
        if not ok:
            if isinstance(meta, dict):
                meta.setdefault("entry_issues", {})[skill_name] = list(missing)
            _entry = files.get("SKILL.md")
            _version = read_skill_version_text(_entry if isinstance(_entry, str) else "")
            record_skill_materialize_failure(meta, skill_name, _version, missing)
            return _fail(format_skill_materialize_failure(
                skill_name, missing, "skill_files incomplete",
                skill_id=skill_id, version=_version))
        _ok_drift, _drift_reason = _apply_baseline_check(
            tmp_dir, skill_name, baseline_dir, scope, meta, owner_id=owner_id)
        if not _ok_drift:
            return _fail(_drift_reason)
        dst = resolve_materialized_dir(
            skills_root, skill_name, scope, owner_id, for_write=True)
        _atomic_install(tmp_dir, dst)
        return True, ""
    except Exception as e:
        return _fail(f"skill_files materialize failed: {e}")

def materialize_skill_zip_atomic(skills_root: str, zip_bytes: bytes,
                                 baseline_dir=None, scope: str = "",
                                 meta: dict | None = None, skill_id: int = 0,
                                 owner_id: str = "") -> tuple:
    if not zip_bytes:
        return False, [], "empty zip bytes"
    os.makedirs(skills_root, exist_ok=True)
    tmp_root = os.path.join(skills_root, f"{TMP_PREFIX}-zip-{uuid.uuid4().hex[:8]}")
    try:
        import io

        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            zf.extractall(tmp_root)
            for info in zf.infolist():
                mode = info.external_attr >> 16
                if mode and not info.is_dir():
                    p = os.path.join(tmp_root, info.filename)
                    if os.path.isfile(p):
                        os.chmod(p, mode & 0o777)
        strip_bom_skill_dir_text(tmp_root)
        top_dirs = [d for d in sorted(os.listdir(tmp_root))
                    if os.path.isdir(os.path.join(tmp_root, d))]
        if not top_dirs:
            _rmtree_safe(tmp_root)
            return False, [], "zip has no top-level skill dir"
        installed = []
        reasons = []
        for d in top_dirs:
            src = os.path.join(tmp_root, d)
            expected = []
            for root, _dirs, fnames in os.walk(src):
                for fn in fnames:
                    full = os.path.join(root, fn)
                    expected.append(os.path.relpath(full, src))
            ok, missing, _extra, _vd = validate_skill_dir(src, expected)
            if not ok:
                if isinstance(meta, dict):
                    meta.setdefault("entry_issues", {})[d] = list(missing)
                _ver = (read_skill_version(src) if os.path.isfile(
                    os.path.join(src, "SKILL.md")) else "")
                record_skill_materialize_failure(meta, d, _ver, missing)
                reasons.append(format_skill_materialize_failure(
                    d, missing, "skill zip incomplete",
                    skill_id=skill_id, version=_ver))
                continue
            _skill_meta = {}
            _ok_drift, _drift_reason = _apply_baseline_check(
                src, d, baseline_dir, scope, _skill_meta, owner_id=owner_id)
            if not _ok_drift:
                reasons.append(f"{d}: {_drift_reason}")
                continue
            if isinstance(meta, dict):
                meta.setdefault("skills", {})[d] = _skill_meta
            _atomic_install(
                src, resolve_materialized_dir(skills_root, d, scope, owner_id,
                                              for_write=True))
            installed.append(d)
        _rmtree_safe(tmp_root)
        if not installed:
            return False, [], "; ".join(reasons) or "zip validation failed"
        if reasons:
            return True, installed, "; ".join(reasons)
        return True, installed, ""
    except Exception as e:
        _rmtree_safe(tmp_root)
        return False, [], f"zip materialize failed: {e}"

def materialize_skill_dir_atomic(skills_root: str, skill_name: str, src_dir: str,
                                 baseline_dir=None, scope: str = "",
                                 meta: dict | None = None, skill_id: int = 0,
                                 owner_id: str = "") -> tuple:
    if not skill_name or not os.path.isdir(src_dir):
        return False, f"local skill dir invalid: {src_dir}"
    os.makedirs(skills_root, exist_ok=True)
    tmp_dir = os.path.join(skills_root, f"{TMP_PREFIX}-{skill_name}-{uuid.uuid4().hex[:8]}")
    prune_skill_residue(skills_root, skill_name)

    def _fail(reason: str):
        _rmtree_safe(tmp_dir)
        prune_skill_residue(skills_root, skill_name)
        return False, reason

    try:
        shutil.copytree(src_dir, tmp_dir)
        strip_bom_skill_dir_text(tmp_dir)
        expected = []
        for root, _dirs, fnames in os.walk(tmp_dir):
            for fn in fnames:
                expected.append(os.path.relpath(os.path.join(root, fn), tmp_dir))
        ok, missing, _extra, _vd = validate_skill_dir(tmp_dir, expected)
        if not ok:
            if isinstance(meta, dict):
                meta.setdefault("entry_issues", {})[skill_name] = list(missing)
            _ver = (read_skill_version(tmp_dir) if os.path.isfile(
                os.path.join(tmp_dir, "SKILL.md")) else "")
            record_skill_materialize_failure(meta, skill_name, _ver, missing)
            return _fail(format_skill_materialize_failure(
                skill_name, missing, "local skill incomplete",
                skill_id=skill_id, version=_ver))
        _ok_drift, _drift_reason = _apply_baseline_check(
            tmp_dir, skill_name, baseline_dir, scope, meta, owner_id=owner_id)
        if not _ok_drift:
            return _fail(_drift_reason)
        _atomic_install(tmp_dir, resolve_materialized_dir(
            skills_root, skill_name, scope, owner_id, for_write=True))
        return True, ""
    except Exception as e:
        return _fail(f"local skill materialize failed: {e}")

# `skills detail` 返回 SKILL.md 正文（content）与 `files` 清单（路径+大小，
# 不含脚本/references 正文）；`--skill_id` 支持数字 id 或技能名。脚本/references
# 只能从同一响应的 `zip_url` 整包下载解压恢复。
SKILL_DETAIL_CONTRACT_TEXT = (
    "`grape skills detail` returns the SKILL.md body in `content` and a `files` "
    "manifest (paths and sizes) that does not include script or reference file "
    "bodies; `--skill_id` accepts a numeric skill id or a skill name. Recover "
    "scripts and references from the `zip_url` package in that detail response "
    "(the archive has a top-level `<skill>/` directory)."
)

# 恢复脚本从这里读 `zip_url`：指引必须把 detail 输出重定向到同一路径，
# 否则脚本找不到文件。
SKILL_DETAIL_FILE = "/tmp/skill-detail.json"


def _skill_recovery_target(skill_name: str, skill_dir: str,
                           dst: str) -> tuple[str, str]:
    """返回 (skills_root, 技能目录)：恢复落点由调用方经 `resolve_skill_recovery_dst` 解析传入。"""
    if not (dst or "").strip():
        raise ValueError("skill recovery destination must be resolved")
    root = (skill_dir or "").strip()
    return root or "<task-injected skills root>", dst.strip()

SKILL_RECOVERY_HINT = (
    "Recover with `grape skills detail --skill_id <skill_id> --json-out` "
    "(it also accepts the skill name directly as `--skill_id <skill-name>`; "
    "`grape skills search --q <skill> --json-out` resolves a name to its id). "
    "The response carries `content` (the SKILL.md body), `files` (a path+size "
    "manifest only, without file contents) and `zip_url` (a signed link to the "
    "full package). To restore references/ files, download `zip_url` and extract "
    "it under DEVOPS_SKILLS_DIR so the archive's top-level `<skill>/` directory "
    "lands at DEVOPS_SKILLS_DIR/<skill>/, preserving Unix permission bits."
)

def _skill_zip_extract_script(skill_name: str = "", skill_dir: str = "",
                              *, dst: str) -> str:
    root, target = _skill_recovery_target(skill_name, skill_dir, dst)
    name = skill_name or ""
    return (
        "python3 - <<'PY'\n"
        "import io, json, os, shutil, tempfile, urllib.request, zipfile\n"
        f"d = json.load(open({SKILL_DETAIL_FILE!r}))\n"
        f"skills_root = {root!r}\n"
        f"dst = {target!r}\n"
        f"archive_root = {name!r}\n"
        "data = urllib.request.urlopen(d['zip_url']).read()\n"
        "tmp = tempfile.mkdtemp(prefix='.skill-recover-')\n"
        "try:\n"
        "    with zipfile.ZipFile(io.BytesIO(data)) as zf:\n"
        "        zf.extractall(tmp)\n"
        "        for info in zf.infolist():\n"
        "            mode = info.external_attr >> 16\n"
        "            if mode and not info.is_dir():\n"
        "                p = os.path.join(tmp, info.filename)\n"
        "                if os.path.isfile(p):\n"
        "                    os.chmod(p, mode & 0o777)\n"
        "    src = os.path.join(tmp, archive_root) if archive_root else tmp\n"
        "    if not os.path.isfile(os.path.join(src, 'SKILL.md')):\n"
        "        raise SystemExit('invalid skill archive: no SKILL.md under '"
        " + (archive_root or 'archive root'))\n"
        "    os.makedirs(os.path.dirname(dst) or '.', exist_ok=True)\n"
        "    if os.path.isdir(dst):\n"
        "        shutil.rmtree(dst)\n"
        "    elif os.path.isfile(dst):\n"
        "        os.remove(dst)\n"
        "    shutil.move(src, dst)\n"
        "finally:\n"
        "    shutil.rmtree(tmp, ignore_errors=True)\n"
        "PY"
    )


def skill_recovery_steps_text(skill_name: str = "", skill_dir: str = "",
                              *, dst: str) -> str:
    """降级恢复步骤（FALLBACK.md 与 prompt 降级说明共用的单一来源）；dst 由 `resolve_skill_recovery_dst` 解析传入。"""
    name = skill_name or "<skill>"
    root, dst = _skill_recovery_target(skill_name, skill_dir, dst)
    q_name = shlex.quote(skill_name) if skill_name else "<skill>"
    detail_arg = shlex.quote(skill_name) if skill_name else "<skill_id>"
    script = "\n".join("    " + line
                       for line in _skill_zip_extract_script(
                           skill_name, skill_dir, dst=dst)
                       .splitlines())
    return (
        "## How to recover\n\n"
        f"{SKILL_DETAIL_CONTRACT_TEXT}\n\n"
        "1. Look the skill up by name to resolve `skill_id` (or pass the skill name\n"
        "   directly to `--skill_id`, which resolves non-numeric names):\n\n"
        f"    grape skills search --q {q_name} --json-out      # -> skill_id\n\n"
        "2. Fetch the detail response (SKILL.md `content`, `files` manifest, `zip_url`):\n\n"
        f"    grape skills detail --skill_id {detail_arg} --json-out > {SKILL_DETAIL_FILE}\n\n"
        f"3. Download the `zip_url` archive and extract it into the task-injected skills\n"
        f"   root `{root}` (restores `{dst}`; archive root is `{name}/`), preserving "
        "Unix permission bits:\n\n"
        f"{script}\n\n"
        "Then follow the recovered SKILL.md instructions. This matches the [Skill\n"
        "Materialization Notice] in the task prompt, which names the same recovery path.\n"
    )


def skill_recovery_hint_text(skill_name: str = "", skill_dir: str = "",
                             *, dst: str) -> str:
    """prompt 降级说明用的紧凑恢复指引；dst 与 FALLBACK.md 写入目标同源。"""
    name = skill_name or "<skill>"
    root, dst = _skill_recovery_target(skill_name, skill_dir, dst)
    q_name = shlex.quote(skill_name) if skill_name else "<skill>"
    detail_arg = shlex.quote(skill_name) if skill_name else "<skill_id>"
    script = _skill_zip_extract_script(skill_name, skill_dir, dst=dst)
    return (
        f"{SKILL_DETAIL_CONTRACT_TEXT} Steps: `grape skills search --q {q_name} "
        f"--json-out` -> `grape skills detail --skill_id {detail_arg} --json-out "
        f"> {SKILL_DETAIL_FILE}` "
        f"(a skill name also works; SKILL.md is in `content`; the extractor below "
        f"reads this file) -> extract the "
        f"`zip_url` archive into `{root}` to restore `{dst}`, preserving "
        f"Unix permission bits:\n{script}"
    )


def skill_fallback_notice_text(skill_name: str, reason: str = "", stage: str = "",
                               skill_dir: str = "", *, skill_id: int = 0,
                               version: str = "", missing=None,
                               dst: str) -> str:
    _extra_lines = ""
    if int(skill_id or 0):
        _extra_lines += f"- Skill id: {int(skill_id)}\n"
    if version:
        _extra_lines += f"- Skill version: {version}\n"
    _missing = [str(m).strip() for m in (missing or []) if str(m).strip()]
    if _missing:
        _extra_lines += f"- Missing files: {', '.join(_missing[:10])}\n"
    return (
        "# Skill Materialization Fallback Notice\n\n"
        "This is NOT a SKILL.md - it is a degraded-delivery notice (Issue #607).\n"
        "Skill materialization failed and this directory has no skill content.\n\n"
        f"- Skill name: {skill_name}\n"
        f"{_extra_lines}"
        f"- Failed stage: {stage or 'unknown'}\n"
        f"- Failure reason: {reason or 'unknown'}\n"
        f"- Local directory: {dst}\n\n"
        + skill_recovery_steps_text(skill_name, skill_dir, dst=dst)
    )


def write_skill_fallback(skills_root: str, skill_name: str,
                         reason: str = "", stage: str = "",
                         scope: str = "", owner_id: str = "",
                         *, skill_id: int = 0, version: str = "",
                         missing=None) -> bool:
    if not skill_name:
        return False
    read_dst = resolve_materialized_dir(skills_root, skill_name, scope, owner_id)
    if skill_md_readable(os.path.join(read_dst, SKILL_MD_FILENAME)):
        return False
    dst = resolve_skill_recovery_dst(skills_root, skill_name, scope, owner_id)
    try:
        os.makedirs(dst, exist_ok=True)
        content = skill_fallback_notice_text(
            skill_name, reason, stage, skills_root,
            skill_id=skill_id, version=version, missing=missing, dst=dst)
        write_skill_text_exact(os.path.join(dst, FALLBACK_FILENAME), content)
        _log_fallback.warning(
            f"[skill] fallback file written: skill={skill_name} "
            f"stage={stage or 'unknown'} dir={dst} reason={reason or 'unknown'}")
        return True
    except Exception as e:
        _log_fallback.error(
            f"[skill] fallback file write failed: skill={skill_name} "
            f"stage={stage}: {e}")
        return False

SKILL_REPULL_CAUSE = "skill_materialize_transient"
SKILL_BINDING_CAUSE = "skill_binding_invalid"

REPULL_MAX_ENV = "GRAPE_SKILL_REPULL_MAX"
REPULL_WINDOW_ENV = "GRAPE_SKILL_REPULL_WINDOW"
_REPULL_MAX_DEFAULT = 3
_REPULL_WINDOW_DEFAULT = 3600

_repull_guard = threading.Lock()
_repull_history: dict = {}

def _repull_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value >= 1 else default

def _repull_take_window(skill_name: str, now: float) -> tuple:
    cap = _repull_int_env(REPULL_MAX_ENV, _REPULL_MAX_DEFAULT)
    window = _repull_int_env(REPULL_WINDOW_ENV, _REPULL_WINDOW_DEFAULT)
    with _repull_guard:
        for _name in [n for n, ts in _repull_history.items()
                      if not [t for t in (ts or []) if now - t < window]]:
            _repull_history.pop(_name, None)
        stamps = [t for t in (_repull_history.get(skill_name) or [])
                  if now - t < window]
        used = len(stamps) + 1
        if used <= cap:
            stamps.append(now)
            _repull_history[skill_name] = stamps
    return used <= cap, used, cap

def reset_skill_repull_window() -> None:
    with _repull_guard:
        _repull_history.clear()


def build_repull_fetch(*, zip_url: str = "", obs_key: str = "",
                       fetch_url=None, fetch_key=None):
    if not (zip_url and callable(fetch_url)) \
            and not (obs_key and callable(fetch_key)):
        return None

    def _fetch():
        if zip_url and callable(fetch_url):
            raw = fetch_url(zip_url)
            if raw:
                return raw
        if obs_key and callable(fetch_key):
            return fetch_key(obs_key)
        return None
    return _fetch


def apply_repull_verdict(sv: dict, repull: dict | None) -> dict:
    out = dict(sv or {})
    rp = repull if isinstance(repull, dict) else {}
    if out.get("ok") is False and str(rp.get("cause") or "") == SKILL_REPULL_CAUSE:
        out["cause"] = SKILL_REPULL_CAUSE
        out["reason"] = (f"{out.get('reason') or ''} | re-pull: "
                         f"{rp.get('detail') or rp.get('status')} "
                         f"(attempts={rp.get('attempts') or 0})")
    return out


def _repull_fetch_and_install(skills_root: str, name: str, *, scope: str,
                              owner_id: str = "",
                              fetch_zip=None, source_dir: str = "",
                              meta: dict | None = None) -> tuple:
    _meta = meta if isinstance(meta, dict) else {}
    ok = False
    detail = ""
    source = ""
    raw: bytes | None = None
    if callable(fetch_zip):
        try:
            raw = fetch_zip()
        except Exception as e:
            raw = None
            detail = f"registry zip fetch raised: {e}"
        if raw:
            source = "obs_zip"
            _ok, installed, reason = materialize_skill_zip_atomic(
                skills_root, raw, scope=scope, meta=_meta, owner_id=owner_id)
            if not _ok:
                detail = f"zip materialize failed: {reason}"
            elif name not in installed:
                detail = (f"registry package lacks bound skill '{name}' "
                          f"(installed: {', '.join(installed[:5])})")
            else:
                ok = True
        elif not detail:
            detail = "registry zip fetch returned no content"
    else:
        detail = ("dispatch carried no fetch channel for the bound skill; "
                  "the next dispatch re-issues it")
    if not ok and source_dir:
        ok2, reason2 = materialize_skill_dir_atomic(
            skills_root, name, source_dir, scope=scope, meta=_meta,
            owner_id=owner_id)
        source = source or "registry_dir"
        if ok2:
            ok = True
            detail = ""
        elif not detail:
            detail = f"registry dir materialize failed: {reason2}"
    if ok:
        _installed = resolve_materialized_dir(skills_root, name, scope, owner_id,
                                              for_write=True)
        if not skill_md_readable(os.path.join(_installed, SKILL_MD_FILENAME)):
            ok = False
            detail = f"bound skill '{name}' SKILL.md still empty or unreadable after re-pull"
    return ok, (detail or "")[:300], source


def repull_registered_skill(skills_root: str, skill_name: str, *,
                            skill_id=0, scope: str = "", owner_id: str = "",
                            fetch_zip=None,
                            source_dir: str = "", meta: dict | None = None,
                            stage: str = "") -> dict:
    name = (skill_name or "").strip()
    out = {"status": "failed", "cause": SKILL_BINDING_CAUSE, "attempts": 0,
           "rate_limited": False, "source": "", "detail": "",
           "skill": name, "skill_id": int(skill_id or 0),
           "scope": str(scope or ""), "stage": stage or ""}
    if not name or not skills_root:
        out["detail"] = "no bound skill name or skills root; nothing to re-pull"
        return out
    if not (int(skill_id or 0) or str(scope or "").strip() or fetch_zip or source_dir):
        out["detail"] = f"no registry record backs bound skill '{name}'; binding invalid"
        return out
    out["cause"] = SKILL_REPULL_CAUSE
    allowed, used, cap = _repull_take_window(name, time.monotonic())
    out["attempts"] = used
    if not allowed:
        out["status"] = "skipped"
        out["rate_limited"] = True
        out["detail"] = (f"re-pull throttled: {used}/{cap} attempts within "
                         f"{_repull_int_env(REPULL_WINDOW_ENV, _REPULL_WINDOW_DEFAULT)}s "
                         f"window; defer to next dispatch")
        _log_fallback.warning(f"[skill] re-pull throttled: skill={name} "
                              f"skill_id={out['skill_id']} scope={out['scope'] or '-'} "
                              f"attempts={used}/{cap} stage={stage or '-'} pid={os.getpid()}")
        return out
    try:
        ok, detail, source = _repull_fetch_and_install(
            skills_root, name, scope=out["scope"], owner_id=owner_id,
            fetch_zip=fetch_zip, source_dir=source_dir, meta=meta)
    except Exception as e:  # noqa: BLE001 - 重拉是自愈通道，不得逃逸成未捕获异常
        ok, detail, source = False, f"re-pull raised: {e}"[:300], ""
    out["status"] = "ok" if ok else "failed"
    out["detail"] = detail
    out["source"] = source
    if ok:
        out["cause"] = ""
    _log_fallback.warning(
        f"[skill] re-pull {'ok' if ok else 'failed'}: skill={name} "
        f"skill_id={out['skill_id']} scope={out['scope'] or '-'} "
        f"source={out['source'] or '-'} attempts={used}/{cap} "
        f"stage={stage or '-'} pid={os.getpid()} "
        f"detail={(out['detail'] or '-')[:200]}")
    return out

CLI_REFERENCE_DIRNAME = "_cli-reference"
CLI_REFERENCE_ROLES = frozenset(("vod", "issue", "coding", "qa", "sre", "chat"))
CLI_REFERENCE_SHIPPED_FILES = ("grape-cli-reference.md", "grape-cli-installation.md")

def is_soul_only_task(skill_name: str, env: dict | None = None,
                      evt: dict | None = None) -> bool:
    if str(skill_name or "").strip():
        return False
    if str((env or {}).get("GRAPE_SOUL_NODE") or "") == "1":
        return True
    if str((evt or {}).get("GRAPE_SOUL_NODE") or "") == "1":
        return True
    return bool(str((evt or {}).get("_soul") or "").strip())

def skill_pack_has_cli_reference(skill_dir: str, skill_name: str, scope: str = "",
                                 owner_id: str = "") -> tuple:
    """技能包是否自带 CLI 指导文件；返回 ``(has, detail)``。

    检查 ``<skill_dir>/<档位目录>/references/`` 下 ``CLI_REFERENCE_SHIPPED_FILES``
    任一存在即视为自带。目录缺失/读取异常按无自带处理（fail-open 发卡），detail
    记录判定依据供调用方留痕。
    """
    name = str(skill_name or "").strip()
    if not name:
        return False, "no skill name"
    pack_dir = resolve_materialized_dir(str(skill_dir or ""), name, scope, owner_id)
    refs = os.path.join(pack_dir, "references")
    if not os.path.isdir(refs):
        return False, f"references directory missing: {refs}"
    try:
        entries = set(os.listdir(refs))
    except OSError as e:
        return False, f"references directory unreadable: {e}"
    found = [fn for fn in CLI_REFERENCE_SHIPPED_FILES if fn in entries]
    if found:
        return True, f"skill pack ships {', '.join(found)}"
    return False, f"skill pack references lacks {', '.join(CLI_REFERENCE_SHIPPED_FILES)}"

def needs_cli_card(skill_name: str, skill_dir: str, agent_type: str = "",
                    env: dict | None = None, evt: dict | None = None,
                    scope: str = "", owner_id: str = "") -> dict:
    result = {"needs": False, "branch": "", "detail": ""}
    if is_soul_only_task(skill_name, env=env, evt=evt):
        result.update(needs=True, branch="soul_only",
                      detail="soul-only node without skill")
        return result
    name = str(skill_name or "").strip()
    if not name:
        result["detail"] = "no skill bound"
        return result
    has_reference, detail = skill_pack_has_cli_reference(
        skill_dir, name, scope, owner_id)
    result["detail"] = detail
    if not has_reference:
        result.update(needs=True, branch="external_skill")
    return result

def _cli_reference_assets_dir() -> str:
    override = str(os.environ.get("GRAPE_CLI_REFERENCE_ASSETS_DIR") or "").strip()
    if override:
        return override
    return os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "..", "assets", "cli-reference"))

def read_cli_reference_asset(agent_type: str) -> tuple:
    role = str(agent_type or "").strip()
    if role not in CLI_REFERENCE_ROLES:
        return "", f"cli reference card role unsupported: {role or '(empty)'}"
    path = os.path.join(_cli_reference_assets_dir(), f"cli-reference-{role}.md")
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read(), path
    except OSError:
        return "", f"cli reference card missing: {path}"

def _atomic_write_text(dest: str, content: str) -> None:
    parent = os.path.dirname(dest)
    os.makedirs(parent, exist_ok=True)
    tmp = f"{dest}.tmp-{uuid.uuid4().hex[:8]}"
    try:
        write_skill_text_exact(tmp, content)
        os.replace(tmp, dest)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

def materialize_cli_reference_card(skills_root: str, agent_type: str) -> dict:
    role = str(agent_type or "").strip()
    result = {"status": "missing", "detail": "", "path": "", "rel": "", "sha": ""}
    content, source = read_cli_reference_asset(role)
    if not content:
        result["detail"] = source
        return result
    rel = f"{CLI_REFERENCE_DIRNAME}/cli-reference-{role}.md"
    dest = os.path.join(skills_root, CLI_REFERENCE_DIRNAME, f"cli-reference-{role}.md")
    expected = normalize_skill_text(content).encode("utf-8")
    result["sha"] = hashlib.sha1(expected).hexdigest()[:8]
    try:
        if os.path.isfile(dest):
            with open(dest, "rb") as f:
                if f.read() == expected:
                    result.update(status="ok", path=dest, rel=rel)
                    return result
        _atomic_write_text(dest, content)
        result.update(status="ok", path=dest, rel=rel)
    except Exception as e:
        result.update(status="degraded",
                      detail=f"cli reference card write failed: {e}")
    return result

def cli_reference_pointer_line(path: str) -> str:
    return (f"\n\ngrape CLI 命令全集（本职责）: {path}\n"
            "——动手前用 read 工具按需查阅；认证与安装说明在文件头部。\n"
            "涉及平台操作（建 PR / 评论 / 查任务 / 收尾等）时，一律用本卡中的 grape 命令执行。")


def emit_cli_card_pointer(prompt: str, skills_root: str, agent_type: str,
                           skill_name: str = "", scope: str = "",
                           owner_id: str = "") -> str:
    """Issue #6722（扩展 #6523）：物化职责命令卡并追加唯一指针（四调用点共用单一出口，CS1-14）。

    - skill_name 为空（soul-only，#6523 口径）→ 无条件发卡；
    - skill_name 非空 → needs_cli_card 判定；入参必须是**实际落盘的有效技能名**
      （#617 异名回退场景由调用方传 _final_skill / _mat["skill_name"]，CS5-16——
      按请求名探测会把官方回退误判为「未自带」而多发卡），且需带该技能所属档位
      （scope/owner_id），否则同名跨档目录并存时按名解析歧义会被判成未自带；
    - 卡缺失/降级 → cli_reference_card_missing 留痕，prompt 原样返回。
    """
    if skill_name:
        _need = needs_cli_card(skill_name, skills_root, agent_type,
                               scope=scope, owner_id=owner_id)
        if not _need.get("needs"):
            return prompt
    _card = materialize_cli_reference_card(skills_root, agent_type)
    if _card.get("status") != "ok":
        _log.warning(
            f"cli_reference_card_missing agent_type={agent_type or '-'} "
            f"status={_card.get('status')} detail={_card.get('detail')}")
        return prompt
    return prompt + cli_reference_pointer_line(_card["path"])

def materialize_skill_with_fallback(skills_root: str, skill_name: str, primary,
                                     agent_type: str = "",
                                     agent_type_fallback=None,
                                     scope: str = "", skill_type: str = "",
                                     skill_id: int = 0, baseline_dir=None,
                                     owner_id: str = "") -> dict:
    result: dict = {"status": "degraded", "detail": "", "skill_dir": ""}
    try:
        kind, payload = primary() if callable(primary) else ("none", "no primary source")
    except Exception as e:
        kind, payload = "none", f"primary source error: {e}"

    if callable(scope):
        try:
            scope = scope() or ""
        except Exception:
            scope = ""
    if callable(skill_id):
        try:
            skill_id = int(skill_id() or 0)
        except Exception:
            skill_id = 0
    if callable(owner_id):
        try:
            owner_id = owner_id() or ""
        except Exception:
            owner_id = ""

    _baseline = baseline_dir if baseline_dir is not None else ("" if scope else None)
    # 官方回退目录：主渠道声明了档位才落 official 档目录；旧调用（scope 为空）保持按名
    # 落盘，避免破坏无档位语义的存量调用。
    _official_dir_scope = SCOPE_OFFICIAL if scope else ""
    _meta: dict = {}

    ok, reason = False, ""
    if kind == "zip":
        _zip_ok, _skills, reason = materialize_skill_zip_atomic(
            skills_root, payload or b"", baseline_dir=_baseline, scope=scope, meta=_meta,
            skill_id=skill_id, owner_id=owner_id)
        ok = _zip_ok
        if ok and skill_name and skill_name not in (_skills or []):
            ok = False
            reason = format_skill_materialize_failure(
                skill_name, skill_id=skill_id,
                detail=(f"target skill '{skill_name}' not in materialized list "
                        f"[{', '.join(_skills or [])}]"))
        if not ok and not reason:
            reason = format_skill_materialize_failure(
                skill_name, skill_id=skill_id, detail="zip materialize failed")
    elif kind == "files":
        ok, reason = materialize_skill_files_atomic(
            skills_root, skill_name, payload or {},
            baseline_dir=_baseline, scope=scope, meta=_meta,
            skill_id=skill_id, owner_id=owner_id)
    elif kind == "dir":
        ok, reason = materialize_skill_dir_atomic(
            skills_root, skill_name, payload, baseline_dir=_baseline, scope=scope,
            meta=_meta, skill_id=skill_id, owner_id=owner_id)

    if ok:
        result["status"] = "ok"
        result["skill_dir"] = resolve_materialized_dir(
            skills_root, skill_name, scope, owner_id)
        return _finalize_skill_result(
            result, skills_root, skill_name, skill_id, scope, skill_type,
            _baseline, _meta, kind, owner_id=owner_id)

    # 主渠道失败/缺失 → 回退官方技能包（resolve_official_skill_path → 本地目录 copytree）。
    # 仅绑定档为 official 或无档位旧载荷允许；user/repo 档主来源失败走 degraded +
    # FALLBACK.md，不得用同名官方内容顶替执行（Issue #6837）。
    _fb_reason = reason if kind != "none" else (payload or "skill source unavailable")
    _allow_official_fb = official_fallback_allowed(scope)
    if not _allow_official_fb:
        _fb_reason = (f"{_fb_reason}; official fallback skipped for bound scope "
                      f"'{scope}' (Issue #6837)")
    else:
        try:
            from src.kernel.config import resolve_official_skill_path
            _official = resolve_official_skill_path(skill_name or "")
        except Exception as e:
            _official = ""
            _log.warning(f"skill fallback resolve failed for {skill_name}: {e}")
        if _official and os.path.isfile(_official):
            _fb_official_name = skill_name or os.path.basename(os.path.dirname(_official))
            ok2, reason2 = materialize_skill_dir_atomic(
                skills_root, _fb_official_name, os.path.dirname(_official),
                scope=_official_dir_scope, meta=_meta, skill_id=skill_id)
            if ok2:
                result["status"] = "fallback"
                result["detail"] = f"primary skill source failed ({_fb_reason}); " \
                                   f"materialized official skill package instead"
                result["skill_dir"] = resolve_materialized_dir(
                    skills_root, _fb_official_name, _official_dir_scope)
                # Issue #3914 D：回退结果带替身技能名（declared_fallback 判定的单点来源，
                # 调用点无需用 basename(skill_dir) 反推）
                result["skill_name"] = _fb_official_name
                # 官方回退内容与来源口径一致：scope=official，skill_id 未知记 0（不使用主
                # 渠道 skill_id，避免「主来源 id + 官方 digest」溯源错配，review）。
                result.update(build_skill_drift_and_source(
                    skills_root, _fb_official_name, 0, SCOPE_OFFICIAL, skill_type,
                    _baseline if _baseline is not None else ""))
                return result
            _fb_reason = f"{_fb_reason}; official fallback failed ({reason2})"
        else:
            _fb_reason = f"{_fb_reason}; official skill package not found"

        # Issue #617：按名未命中 → 按 agent_type 回退官方检查器（resolver 由服务端注入）
        if agent_type and callable(agent_type_fallback):
            _fb_skill = {}
            try:
                _fb_skill = agent_type_fallback(agent_type) or {}
            except Exception as e:
                _log.warning(f"agent_type fallback resolve failed for {agent_type}: {e}")
            _fb_name = str(_fb_skill.get("skill_name") or "")
            _fb_dir = str(_fb_skill.get("skill_dir") or "")
            _fb_id = int(_fb_skill.get("skill_id") or 0)
            if _fb_name and _fb_dir and os.path.isfile(os.path.join(_fb_dir, "SKILL.md")):
                ok3, reason3 = materialize_skill_dir_atomic(
                    skills_root, _fb_name, _fb_dir, scope=_official_dir_scope,
                    meta=_meta, skill_id=_fb_id)
                if ok3:
                    result["status"] = "fallback"
                    result["skill_dir"] = resolve_materialized_dir(
                        skills_root, _fb_name, _official_dir_scope)
                    result["skill_id"] = _fb_id
                    # Issue #3914 D：同上，替身技能名随结果返回（门禁按它判 declared_fallback）
                    result["skill_name"] = _fb_name
                    result["detail"] = (
                        f"skill '{skill_name}' not found ({_fb_reason}); materialized official "
                        f"checker '{_fb_name}' for agent_type '{agent_type}' instead "
                        f"(fetch via `grape skills detail --skill_id {_fb_id}`)")
                    # review：agent_type 回退同样构造 source/drift（官方检查器 scope=official）
                    result.update(build_skill_drift_and_source(
                        skills_root, _fb_name, _fb_id, SCOPE_OFFICIAL, skill_type,
                        _baseline if _baseline is not None else ""))
                    return result
                _fb_reason = f"{_fb_reason}; agent_type checker fallback failed ({reason3})"

    result["status"] = "degraded"
    result["detail"] = _fb_reason
    result["skill_id"] = int(skill_id or 0)
    result["skill_name"] = skill_name
    _failures = _meta.get("failures") or {}
    _fail_info = _failures.get(skill_name) or next(iter(_failures.values()), {})
    result["missing"] = list(_fail_info.get("missing") or [])
    result["version"] = _fail_info.get("version") or ""
    result["source"] = {"skill_id": int(skill_id or 0), "scope": scope or "unknown",
                        "type": skill_type or "",
                        "version": result.get("version") or "unknown", "digest": ""}
    result["drift"] = compute_skill_drift("", "")
    return result

def _scan_materialized_entries(skill_dir: str) -> list:
    """扫描物化目录，返回 `(scope, owner_slug, skill_name)` 列表（跳过临时目录）。"""
    entries = []
    try:
        for entry in sorted(os.listdir(skill_dir)):
            if entry.startswith(TMP_PREFIX):
                continue
            if skill_md_readable(os.path.join(skill_dir, entry, "SKILL.md")):
                entries.append(parse_materialized_dir_name(entry))
    except Exception:
        pass
    return entries

def _scan_materialized_skills(skill_dir: str) -> list:
    """扫描物化目录，返回技能名列表（档位目录反解回技能名，去重保序）。"""
    skills = []
    for _scope, _owner, name in _scan_materialized_entries(skill_dir):
        if name and name not in skills:
            skills.append(name)
    return skills

SKILL_CONSISTENCY_KEY = "_skill_consistency"

VERIFY_WAIT_ENV = "GRAPE_SKILL_VERIFY_WAIT_SEC"
VERIFY_BACKOFF_ENV = "GRAPE_SKILL_VERIFY_BACKOFF_SEC"
_VERIFY_WAIT_DEFAULT = 3.0
_VERIFY_BACKOFF_DEFAULT = 0.2
_VERIFY_BACKOFF_CAP = 0.5
_VERIFY_WAIT_MAX = 30.0
_VERIFY_BACKOFF_MAX = _VERIFY_WAIT_MAX / 15
_VERIFY_BACKOFF_FLOOR = 0.02

def _verify_env_float(name: str, default: float, upper: float | None = None) -> float:
    try:
        _v = float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        _v = float(default)
    if not math.isfinite(_v):
        _v = float(default)
    if _v < 0:
        _v = 0.0
    if upper is not None and _v > upper:
        _v = upper
    return _v

def verify_wait_budget() -> float:
    return _verify_env_float(VERIFY_WAIT_ENV, _VERIFY_WAIT_DEFAULT, _VERIFY_WAIT_MAX)

def verify_backoff_interval() -> float:
    return max(_VERIFY_BACKOFF_FLOOR, _verify_env_float(VERIFY_BACKOFF_ENV,
                                      _VERIFY_BACKOFF_DEFAULT,
                                      _VERIFY_BACKOFF_MAX))

def _skills_dir_signature(skill_dir: str) -> str:
    try:
        return ",".join(sorted(os.listdir(skill_dir)))
    except Exception:
        return ""

def _wait_for_bound_skill(skill_dir: str, bound: str,
                           budget: float | None = None,
                           bound_dir: str = "") -> dict:
    """有界等待 ``<skill_dir>/<bound>/SKILL.md`` 出现。

    budget 为 None 时取 ``GRAPE_SKILL_VERIFY_WAIT_SEC``（默认 3s）；每轮按
    ``GRAPE_SKILL_VERIFY_BACKOFF_SEC`` 起始间隔倍增重探（上限 0.5s），不越过 deadline。
    返回 found/attempts（重探次数，正常路径不等待即 0）/waited_sec/progressed。

    等待是阻塞自旋，只在「绑定未落盘」这条异常路径上发生，耗时以 budget 为上界：调用方
    可能是 worker 的事件循环，正常路径（绑定已落盘）一次都不进入这里。
    """
    _budget = verify_wait_budget() if budget is None else max(0.0, float(budget))
    _target = bound_dir or os.path.join(skill_dir, bound)
    out = {"found": skill_md_readable(os.path.join(_target, "SKILL.md")),
           "attempts": 0, "waited_sec": 0.0, "progressed": False}
    if out["found"] or _budget <= 0:
        return out
    _t0 = time.monotonic()
    _deadline = _t0 + _budget
    _interval = verify_backoff_interval()
    _sig = _skills_dir_signature(skill_dir)
    while True:
        _remaining = _deadline - time.monotonic()
        if _remaining <= 0:
            from src.kernel.batch_fault_metrics import fault_inc
            fault_inc("skill_materialize_timeout", detail="wait_budget_expired")
            break
        time.sleep(min(_interval, _remaining))
        out["attempts"] += 1
        if skill_md_readable(os.path.join(_target, "SKILL.md")):
            out["found"] = True
            break
        _sig_now = _skills_dir_signature(skill_dir)
        if _sig_now != _sig:
            out["progressed"] = True
            _sig = _sig_now
        _interval = min(_interval * 2, _VERIFY_BACKOFF_CAP)
    out["waited_sec"] = round(time.monotonic() - _t0, 3)
    return out

def _with_skill_diagnostics(sv: dict, skill_dir: str, bound: str,
                            progressed: bool = False,
                            elsewhere: bool = False,
                            expected_dir: str = "") -> dict:
    """补拒跑现场事实：期望目录绝对路径 / 实际目录内容 / 判定时刻 / 失败类别。

    类别只陈述可观测的时序事实，不推断原因：等待期间目录指纹有推进 → ``materializing``
    （物化在跑但未落完）；目录已持有其它技能而全程无变化 → ``materialized_elsewhere``
    （绑定技能的落点在别处）；都没有 → ``not_materialized``（始终没有落盘动作）。
    """
    from datetime import datetime, timezone
    sv["expected_dir"] = os.path.abspath(
        expected_dir or os.path.join(skill_dir, bound))
    sv["contents"] = _scan_materialized_skills(skill_dir)
    sv["checked_at"] = datetime.now(timezone.utc).isoformat()
    if progressed:
        sv["category"] = "materializing"
    elif elsewhere or sv["contents"]:
        sv["category"] = "materialized_elsewhere"
    else:
        sv["category"] = "not_materialized"
    return sv

def skill_mismatch_error(sv: dict) -> str:
    sv = sv or {}
    _reason = sv.get("reason") or "skill consistency check failed"
    _cause = str(sv.get("cause") or "").strip()
    if _cause == SKILL_REPULL_CAUSE:
        msg = f"[skill_mismatch] {SKILL_REPULL_CAUSE}: {_reason}"
    else:
        msg = f"[skill_mismatch] {_reason}"
    _diag: list = []
    if sv.get("expected_dir"):
        _diag.append(f"expected_dir={sv['expected_dir']}")
    if "contents" in sv:
        _diag.append(f"actual_contents=[{', '.join(sv.get('contents') or [])}]")
    if sv.get("category"):
        _diag.append(f"category={sv['category']}")
    if sv.get("checked_at"):
        _diag.append(f"checked_at={sv['checked_at']}")
    if "retries" in sv:
        _diag.append(f"retries={sv['retries']}")
    if not _diag:
        return msg
    return msg + "\n  " + " ".join(_diag)

def _verify_skill_execution_consistency_core(skill_name: str, skill_dir: str,
                                             skill_fallback: dict | None = None,
                                             extra_scan_dirs: list | None = None,
                                             skill_origin: str = "",
                                             scope: str = "",
                                             owner_id: str = "") -> dict:
    bound = (skill_name or "").strip()
    _origin = (skill_origin or "").strip()
    if _origin not in ("context_named", "explicit"):
        _origin = ""
    result = {"ok": True, "bound": bound, "actual": bound,
              "source": _origin or "bound", "reason": "", "local_cache": [],
              "retries": 0, "waited_sec": 0.0}
    if not bound:
        result.update({"actual": "", "source": "unbound",
                       "reason": "no bound skill; engine local cache may apply as fallback"})
        return result
    scope = (scope or "").strip()
    owner_id = str(owner_id or "").strip()
    from src.domains.runtime.engine.health import check_skill_consistency
    # 按档位解析绑定目录：同名不同档不再互相判「已物化」（Issue #6837）。
    _bound_dir = resolve_materialized_dir(skill_dir, bound, scope, owner_id)
    _bound_md = os.path.join(_bound_dir, SKILL_MD_FILENAME)
    if skill_md_readable(_bound_md):
        result["reason"] = "bound skill materialized"
        return result
    _fb_name = str(((skill_fallback or {}).get("skill_name")) or "").strip()
    # 官方回退放行只适用于绑定档为 official 或无档位旧载荷；user/repo 档即使载荷
    # 声明了回退名也不得按官方包放行（Issue #6837）。
    if _fb_name and official_fallback_allowed(scope):
        _fb_dir = resolve_materialized_dir(skill_dir, _fb_name, SCOPE_OFFICIAL)
        if not skill_md_readable(os.path.join(_fb_dir, SKILL_MD_FILENAME)):
            _fb_dir = resolve_materialized_dir(skill_dir, _fb_name, scope, owner_id)
        if skill_md_readable(os.path.join(_fb_dir, SKILL_MD_FILENAME)):
            _chk = check_skill_consistency(bound, _fb_name, declared=True)
            result.update({"actual": _fb_name, "source": "declared_fallback",
                           "ok": _chk["ok"], "reason": _chk["detail"]})
            return result
    # 同名不同档：绑定档位未物化，但目录内存在同名其它档 → 不得当作已物化（跨档校验）。
    _bound_degraded = os.path.isfile(os.path.join(_bound_dir, FALLBACK_FILENAME))
    if (scope or owner_id) and not _bound_degraded:
        for e_scope, e_owner, e_name in _scan_materialized_entries(skill_dir):
            if e_name != bound:
                continue
            if e_scope == scope and (not owner_id or e_owner == _materialized_owner_slug(scope, owner_id)):
                continue
            result.update({
                "ok": False, "actual": bound, "source": "scope_mismatch",
                "reason": (f"bound skill '{bound}' (scope={scope or '-'}, "
                           f"owner={owner_id or '-'}) not materialized; only a same-name "
                           f"skill under a different tier key is present "
                           f"(scope={e_scope or 'legacy'}, owner={e_owner or '-'}); "
                           f"refusing to treat it as materialized (Issue #6837)")})
            return result
    if os.path.isfile(_bound_md) and not skill_md_readable(_bound_md):
        result.update({
            "ok": False, "source": "empty_entry",
            "reason": (f"bound skill '{bound}' {SKILL_MD_FILENAME} is empty or "
                       f"unreadable; re-materialize before execution (Issue #7874)")})
        return _with_skill_diagnostics(result, skill_dir, bound,
                                       expected_dir=_bound_dir)
    # Issue #6862：绑定未落盘且无明示回退时，先在预算内等它落盘（物化在跑、判定先到）。
    # 明示回退已成立的分支不等——那场景绑定技能本就不该出现，等待只会白拖。
    _wait = _wait_for_bound_skill(skill_dir, bound, bound_dir=_bound_dir)
    result["retries"] = _wait["attempts"]
    result["waited_sec"] = _wait["waited_sec"]
    if _wait["found"]:
        result.update({"source": "materialized",
                       "reason": (f"bound skill materialized after bounded wait "
                                  f"({_wait['attempts']} retries, {_wait['waited_sec']}s)")})
        return result
    _extra = [d for d in (extra_scan_dirs or []) if d and os.path.isdir(d)]
    _extra_others: list[str] = []
    for _d in _extra:
        _extra_others.extend(s for s in _scan_materialized_skills(_d) if s != bound)
    _others = [s for s in _scan_materialized_skills(skill_dir) if s != bound]
    if _others:
        result.update({"ok": False, "actual": _others[0], "source": "local_cache",
                       "reason": (f"bound skill '{bound}' not materialized while local skill "
                                  f"cache holds other skill(s) [{', '.join(_others[:5])}]; "
                                  f"refusing execution to prevent silent wrong-skill run "
                                  f"(Issue #887)"),
                       "local_cache": _others})
        return _with_skill_diagnostics(result, skill_dir, bound,
                                       progressed=_wait["progressed"],
                                       expected_dir=_bound_dir)
    if os.path.isfile(os.path.join(_bound_dir, FALLBACK_FILENAME)):
        result.update({"source": "degraded_recovery",
                       "reason": ("bound skill not materialized; FALLBACK.md instructs "
                                  "authoritative fetch via `grape skills detail` + "
                                  "`zip_url` package recovery "
                                  "(Issue #607/#7638 recovery, actual stays bound)"),
                       "local_cache": _extra_others[:10]})
        return result
    if any(skill_entry_readable(_d, bound) for _d in _extra):
        result.update({"source": "engine_native",
                       "reason": ("bound skill not materialized in task skill dir but "
                                  "present in engine native skill cache; engine loads "
                                  "the bound skill by name (Issue #887)"),
                       "local_cache": _extra_others[:10]})
        return result
    if _extra_others:
        result.update({"ok": False, "actual": _extra_others[0], "source": "engine_native",
                       "reason": (f"bound skill '{bound}' not materialized anywhere while "
                                  f"engine native skill cache holds other skill(s) "
                                  f"[{', '.join(_extra_others[:5])}]; refusing execution "
                                  f"to prevent silent wrong-skill run (Issue #887)"),
                       "local_cache": _extra_others[:10]})
        return _with_skill_diagnostics(result, skill_dir, bound,
                                       progressed=_wait["progressed"], elsewhere=True,
                                       expected_dir=_bound_dir)
    result.update({"source": "missing",
                   "reason": "bound skill not materialized and no local cache content; "
                             "prompt instructs authoritative fetch"})
    return _with_skill_diagnostics(result, skill_dir, bound,
                                   progressed=_wait["progressed"],
                                   expected_dir=_bound_dir)

def verify_skill_execution_consistency(skill_name: str, skill_dir: str,
                                       skill_fallback: dict | None = None,
                                       extra_scan_dirs: list | None = None,
                                       skill_origin: str = "",
                                       scope: str = "",
                                       owner_id: str = "") -> dict:
    return _verify_skill_execution_consistency_core(
        skill_name, skill_dir, skill_fallback=skill_fallback,
        extra_scan_dirs=extra_scan_dirs, skill_origin=skill_origin,
        scope=scope, owner_id=owner_id)

def _normalize_rel_path(rel) -> str:
    original = str(rel)
    rel = original[2:] if original.startswith("./") else original
    if not rel or rel == ".":
        raise ValueError(f"illegal relative path: {original}")
    if rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", rel):
        raise ValueError(f"illegal relative path: {original}")
    if any(seg == ".." for seg in re.split(r"[\\/]", rel)):
        raise ValueError(f"illegal relative path: {original}")
    return rel

def collect_manifest(skill_dir: str) -> list:
    manifest = []
    if not skill_dir or not os.path.isdir(skill_dir):
        return manifest
    for root, dirs, fnames in os.walk(skill_dir):
        dirs[:] = [d for d in dirs if not d.startswith(TMP_PREFIX)]
        for fn in fnames:
            if fn in MANIFEST_EXCLUDE_NAMES:
                continue
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, skill_dir).replace(os.sep, "/")
            manifest.append(rel)
    return sorted(manifest)

def package_digest(skill_dir: str) -> str:
    h = hashlib.sha256()
    for rel in collect_manifest(skill_dir):
        try:
            size = os.path.getsize(os.path.join(skill_dir, rel))
        except OSError:
            size = 0
        h.update(f"{rel}\x00{size}\n".encode("utf-8"))
    return h.hexdigest()[:16]

def read_skill_version_text(text: str) -> str:
    m = re.match(r"^\s*---\s*\n(.*?)\n---\s*(?:\n|$)", text or "", re.S)
    body = m.group(1) if m else (text or "")
    vm = re.search(r"(?m)^\s*version\s*:\s*['\"]?([^'\"\s]+)", body)
    return vm.group(1).strip() if vm else ""

def read_skill_version(skill_dir: str) -> str:
    skill_md = os.path.join(skill_dir or "", "SKILL.md")
    try:
        with open(skill_md, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except Exception:
        return ""
    return read_skill_version_text(text)

def _semver_tuple(version: str) -> tuple:
    m = _SEMVER_RE.match((version or "").strip())
    if not m:
        return ()
    return tuple(int(x) for x in m.groups())

def resolve_baseline_dir(skill_name: str) -> str:
    """解析技能比对基线目录（官方包）。

    基线只按技能名对应官方包，与物化档位无关：同名各档都与同一份官方内容比对漂移。
    """
    try:
        from src.kernel.config import resolve_official_skill_path
        p = resolve_official_skill_path(skill_name or "")
        return os.path.dirname(p) if p else ""
    except Exception:
        return ""

def _version_kind(pkg_version: str, base_version: str, has_file_diff: bool) -> str:
    pkg_t, base_t = _semver_tuple(pkg_version), _semver_tuple(base_version)
    if pkg_t and base_t:
        if pkg_t > base_t:
            return "baseline_lag"
        if pkg_t < base_t:
            return "stale_package"
    return "content_mismatch" if has_file_diff else ""

def compute_skill_drift(skill_dir: str, baseline_dir: str) -> dict:
    pkg_manifest = collect_manifest(skill_dir)
    pkg_version = read_skill_version(skill_dir)
    if not baseline_dir or not os.path.isdir(baseline_dir):
        return {"baseline_available": False, "extra": [], "missing": [],
                "version": {"package": pkg_version or "unknown",
                            "baseline": "unavailable",
                            "kind": "baseline_unavailable"}}
    base_manifest = collect_manifest(baseline_dir)
    extra = sorted(set(pkg_manifest) - set(base_manifest))
    if extra:
        cited = set()
        for ref in parse_skill_md_references(os.path.join(skill_dir, "SKILL.md")):
            try:
                cited.add(_normalize_rel_path(ref))
            except ValueError:
                continue
        extra = [e for e in extra if not (e.startswith("references/") and e in cited)]
    missing = sorted(set(base_manifest) - set(pkg_manifest))
    base_version = read_skill_version(baseline_dir)
    kind = _version_kind(pkg_version, base_version, bool(extra or missing))
    return {"baseline_available": True, "extra": extra, "missing": missing,
            "version": {"package": pkg_version or "unknown",
                        "baseline": base_version or "unknown",
                        "kind": kind}}

def drift_blocks(drift: dict, scope: str) -> bool:
    if (scope or "") != SCOPE_OFFICIAL or not isinstance(drift, dict):
        return False
    if not drift.get("baseline_available"):
        return False
    kind = (drift.get("version") or {}).get("kind") or ""
    return kind in ("stale_package", "content_mismatch")

def drift_summary(drift: dict) -> str:
    if not isinstance(drift, dict) or not drift.get("baseline_available"):
        return "baseline_unavailable"
    ver = drift.get("version") or {}
    return (f"extra={drift.get('extra') or []} missing={drift.get('missing') or []} "
            f"package={ver.get('package')} baseline={ver.get('baseline')} "
            f"kind={ver.get('kind') or 'none'}")


def build_skill_source(skill_dir: str, skill_name: str, skill_id: int = 0,
                       scope: str = "", skill_type: str = "") -> dict:
    d = os.path.join(skill_dir, skill_name) if skill_name else skill_dir
    return {"skill_id": int(skill_id or 0), "scope": scope or "unknown",
            "type": skill_type or "", "version": read_skill_version(d) or "unknown",
            "digest": package_digest(d)}

def build_skill_drift_and_source(skill_dir: str, skill_name: str, skill_id: int = 0,
                                 scope: str = "", skill_type: str = "",
                                 baseline_dir: str = "", owner_id: str = "") -> dict:
    d = skill_dir
    if skill_name:
        d = resolve_materialized_dir(skill_dir, skill_name, scope, owner_id)
        # 来源/漂移是「对已落盘内容取指纹」，档位目录缺失时容忍按名反查（与门禁的
        # 严格按档判定不同：这里不判是否物化，只算内容摘要）。
        if not os.path.isdir(d):
            d = (_find_scoped_dir(skill_dir, skill_name)
                 or os.path.join(skill_dir, skill_name))
    base = baseline_dir if baseline_dir else resolve_baseline_dir(skill_name)
    return {
        "drift": compute_skill_drift(d, base),
        "source": build_skill_source(d, "", skill_id, scope, skill_type),
    }

def _apply_baseline_check(skill_dir: str, skill_name: str, baseline_dir, scope: str,
                          meta: dict | None, owner_id: str = "") -> tuple:
    if baseline_dir is None and not scope:
        return True, ""
    base = baseline_dir if baseline_dir else resolve_baseline_dir(skill_name)
    drift = compute_skill_drift(skill_dir, base)
    if isinstance(meta, dict):
        meta.setdefault("drift", drift)
    if drift_blocks(drift, scope):
        return False, f"baseline drift blocked (scope={scope}): {drift_summary(drift)}"
    if scope in (SCOPE_USER, SCOPE_REPO) and drift.get("baseline_available"):
        kind = (drift.get("version") or {}).get("kind") or ""
        if drift.get("extra") or drift.get("missing") or kind == "content_mismatch":
            _log.warning(f"[skill] baseline drift (non-blocking, scope={scope}) "
                         f"skill={skill_name}: {drift_summary(drift)}")
    return True, ""

def _meta_drift(meta, skill_name: str, kind: str):
    if not isinstance(meta, dict):
        return None
    if kind == "zip":
        return ((meta.get("skills") or {}).get(skill_name) or {}).get("drift")
    return meta.get("drift")

def _finalize_skill_result(result: dict, skills_root: str, skill_name: str,
                           skill_id: int, scope: str, skill_type: str,
                           baseline_dir, meta, kind: str,
                           owner_id: str = "") -> dict:
    _skill_path = (resolve_materialized_dir(skills_root, skill_name, scope, owner_id)
                   if skill_name else skills_root)
    _enabled = baseline_dir is not None
    _drift = _meta_drift(meta, skill_name, kind) if _enabled else None
    if _drift is not None:
        result["drift"] = _drift
        result["source"] = build_skill_source(_skill_path, "", skill_id, scope, skill_type)
    elif _enabled:
        result.update(build_skill_drift_and_source(
            skills_root, skill_name, skill_id, scope, skill_type, baseline_dir,
            owner_id=owner_id))
    else:
        result["source"] = build_skill_source(_skill_path, "", skill_id, scope, skill_type)
        result["drift"] = None
    return result

try:
    from src.kernel.config import log as _log
except Exception:
    import logging as _logging

    _log = _logging.getLogger(__name__)

MANIFEST_EXCLUDE_NAMES = {FALLBACK_FILENAME}

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")
