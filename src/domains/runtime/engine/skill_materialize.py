# -*- coding: utf-8 -*-

import os

import logging

import math

import re

import shutil

import threading

import time

import uuid

import zipfile

# 模块级 logger：下面的降级/兜底日志必须独立于 src.kernel.config，
# 否则 kernel.config 导入失败（worker 裁剪场景）时 _logging 未定义 → NameError
# 会把整个任务执行协程炸掉（任务停在 running，被 orphan 回收直到 attempts cap）。
_log_fallback = logging.getLogger(__name__)

try:
    from src.kernel.config import log as _log
except Exception:  # pragma: no cover
    _log = _log_fallback

TMP_PREFIX = ".tmp"

FALLBACK_FILENAME = "FALLBACK.md"

# 技能入口文件名：物化是否可用的判据与写入顺序都以它为准（两条物化路径同一常量）。
SKILL_MD_FILENAME = "SKILL.md"

# 任务载荷里「内容在 OBS、不内联」的引用标记（派发侧对 file_path 非空的技能只存
# {"<skill>": {"__obs_key__": <对象键>}}）。标记本身不是文件：当成内容落盘只会写出
# 一份没有 SKILL.md 的目录，并把物化误报为成功。
OBS_REF_KEY = "__obs_key__"

_CROSS_SKILL_LOGGED: set = set()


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
    """清理物化残留：本技能的临时目录与被中断留下的空壳目录。

    - ``tmp_prefix`` 命中本技能本次物化的临时目录前缀，只按前缀删自己的，
      不扫全盘 ``.tmp-*``：同机并行任务会把技能物化到同一个 skills_root，
      按通配删除会拆掉别人进行中的拷贝。
    - ``skill_name`` 命中目标目录且其下没有任何文件 → 空壳，删除；含
      FALLBACK.md 的降级通知目录不是空壳，保留（它是失败后的可读凭据）。

    返回被删除的路径。
    """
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
    """从 SKILL.md 正文解析它声明的 references（给出文本的入口，避免先落盘再校验）。

    同一条解析规则服务两条物化路径：引擎侧读到文件后调它，云沙箱侧此时内容还在
    内存 dict 里——「SKILL.md 引用的 reference 是否都到位」只能有一份判据。
    """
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

def validate_skill_files(files, skill_name: str = "") -> tuple:
    """校验内存态 skill_files 的完整性（写盘前用）。

    与 ``validate_skill_dir`` 同口径：SKILL.md 必须在且正文可读，其引用的
    references 必须都在包内。返回 ``(ok, missing)``。调用方 sink 只能逐文件写入、
    落盘后无法回滚，因此在写入前用内容本身判完整，缺项拒绝而不是半成品伪成功。
    """
    files = split_obs_reference(files)[0] if isinstance(files, dict) else {}
    skill_md = files.get("SKILL.md")
    if not isinstance(skill_md, str) or not skill_md.strip():
        return False, ["SKILL.md"]
    missing = [ref for ref in parse_skill_md_references_text(skill_md, skill_name)
               if ref not in files]
    return (not missing), missing

def skill_md_readable(skill_md_path: str) -> bool:
    """SKILL.md 能否读出内容。

    引用清单只能从 SKILL.md 正文解析；读不出正文时引用集合为空，
    「引用齐全」就成了空真（压缩包把 SKILL.md 解出 0000 权限即命中此路径），
    校验必须把它当作缺失项而不是通过。空白正文同样不可用——与内存态
    ``validate_skill_files`` 的 ``.strip()`` 判据同口径，否则同一份包在两条
    物化路径上得出相反结论。
    """
    try:
        with open(skill_md_path, "r", encoding="utf-8", errors="ignore") as f:
            return bool(f.read().strip())
    except Exception:
        return False

def validate_skill_dir(skill_dir: str, expected_files=None, baseline_dir=None,
                       scope: str = "") -> tuple:
    missing = []
    if not os.path.isdir(skill_dir):
        return False, [skill_dir], [], {"baseline_available": False, "extra": [],
                                        "missing": [], "version": {}}
    skill_md = os.path.join(skill_dir, "SKILL.md")
    if not os.path.isfile(skill_md):
        missing.append("SKILL.md")
    for rel in (expected_files or []):
        try:
            rel = _normalize_rel_path(rel)
        except ValueError:
            # 非法路径 fail closed：计入 missing，不放行
            missing.append(str(rel))
            continue
        if rel and rel != "SKILL.md" and not os.path.isfile(os.path.join(skill_dir, rel)):
            missing.append(rel)
    if os.path.isfile(skill_md):
        if not skill_md_readable(skill_md):
            # 机读键：会经 service 拼进对外 reason，不混入中文说明。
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

def materialize_skill_files_atomic(skills_root: str, skill_name: str, files: dict,
                                   baseline_dir=None, scope: str = "",
                                   meta: dict | None = None) -> tuple:
    if not skill_name:
        return False, "empty skill_name"
    files = split_obs_reference(files)[0] if isinstance(files, dict) else files
    if not files:
        # 空包提前返回：清掉本技能上一次失败/中断留下的空壳目录，避免残留窗口。
        prune_skill_residue(skills_root, skill_name)
        return False, "empty skill_files"
    os.makedirs(skills_root, exist_ok=True)
    tmp_dir = os.path.join(skills_root, f"{TMP_PREFIX}-{skill_name}-{uuid.uuid4().hex[:8]}")
    # 只清空壳；不删同技能的其它临时目录——那可能是同机并行任务正在写入的拷贝。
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
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as f:
                f.write(content if isinstance(content, str) else str(content))
            expected.append(rel)
        ok, missing, _extra, _vd = validate_skill_dir(tmp_dir, expected)
        if not ok:
            return _fail(f"skill_files incomplete, missing: {', '.join(missing[:10])}")
        _ok_drift, _drift_reason = _apply_baseline_check(
            tmp_dir, skill_name, baseline_dir, scope, meta)
        if not _ok_drift:
            return _fail(_drift_reason)
        dst = os.path.join(skills_root, skill_name)
        _atomic_install(tmp_dir, dst)
        return True, ""
    except Exception as e:
        return _fail(f"skill_files materialize failed: {e}")

def materialize_skill_zip_atomic(skills_root: str, zip_bytes: bytes,
                                 baseline_dir=None, scope: str = "",
                                 meta: dict | None = None) -> tuple:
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
                reasons.append(f"{d}: missing {', '.join(missing[:10])}")
                continue
            _skill_meta = {}
            _ok_drift, _drift_reason = _apply_baseline_check(
                src, d, baseline_dir, scope, _skill_meta)
            if not _ok_drift:
                reasons.append(f"{d}: {_drift_reason}")
                continue
            if isinstance(meta, dict):
                meta.setdefault("skills", {})[d] = _skill_meta
            _atomic_install(src, os.path.join(skills_root, d))
            installed.append(d)
        _rmtree_safe(tmp_root)
        if not installed:
            return False, [], "; ".join(reasons) or "zip validation failed"
        if reasons:
            return True, installed, "; ".join(reasons)
        return True, installed, ""
    except Exception as e:
        # 只删本次的临时目录：全局 .tmp-zip- 前缀会拆掉同 skills_root 下其它进行中的物化。
        _rmtree_safe(tmp_root)
        return False, [], f"zip materialize failed: {e}"

def materialize_skill_dir_atomic(skills_root: str, skill_name: str, src_dir: str,
                                 baseline_dir=None, scope: str = "",
                                 meta: dict | None = None) -> tuple:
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
        expected = []
        for root, _dirs, fnames in os.walk(tmp_dir):
            for fn in fnames:
                expected.append(os.path.relpath(os.path.join(root, fn), tmp_dir))
        ok, missing, _extra, _vd = validate_skill_dir(tmp_dir, expected)
        if not ok:
            return _fail(f"local skill incomplete, missing: {', '.join(missing[:10])}")
        _ok_drift, _drift_reason = _apply_baseline_check(
            tmp_dir, skill_name, baseline_dir, scope, meta)
        if not _ok_drift:
            return _fail(_drift_reason)
        _atomic_install(tmp_dir, os.path.join(skills_root, skill_name))
        return True, ""
    except Exception as e:
        return _fail(f"local skill materialize failed: {e}")

def skill_fallback_notice_text(skill_name: str, reason: str = "", stage: str = "",
                               skill_dir: str = "") -> str:
    """降级说明正文（FALLBACK.md 与 prompt Notice 共用的单一来源）。

    内容面向「读不到 SKILL.md 的调用方」：说明这不是技能内容、失败阶段与可读原因、
    本地目录位置，并给出权威取回命令。

    正文只断言「目录里没有可读的技能内容」这一条：写 FALLBACK 的两处都在技能目录
    没有 SKILL.md 时才落笔（`write_skill_fallback` 的存在守卫、沙箱侧 `_degrade`
    见到已落地的 SKILL.md 就跳过）。SKILL.md 已落地但声明的 references 缺席时目录里
    有可读正文，沙箱侧改由 prompt notice 说明它不可照做（见 `_degrade_notice`）。
    """
    dst = os.path.join(skill_dir, skill_name) if skill_dir and skill_name else skill_dir
    return (
        "# Skill Materialization Fallback Notice\n\n"
        "This is NOT a SKILL.md - it is a degraded-delivery notice (Issue #607).\n"
        "Skill materialization failed and this directory has no skill content.\n\n"
        f"- Skill name: {skill_name}\n"
        f"- Failed stage: {stage or 'unknown'}\n"
        f"- Failure reason: {reason or 'unknown'}\n"
        f"- Local directory: {dst or 'unknown'}\n\n"
        "## How to recover\n\n"
        "Look the skill up by name, then read it by the id the lookup returns:\n\n"
        f"    grape skills search --q {skill_name} --json-out      # -> skill_id\n"
        "    grape skills detail --skill_id <skill_id> --json-out # -> SKILL.md content\n\n"
        "(`--skill` on `skills detail` is an alias of `--skill_id`, so a name passed\n"
        "there returns 404; the search step resolves the name to the id.) Then follow\n"
        "the retrieved SKILL.md instructions. This matches the [Skill Materialization\n"
        "Notice] in the task prompt, which names the same lookup path.\n"
    )


def write_skill_fallback(skills_root: str, skill_name: str,
                         reason: str = "", stage: str = "") -> bool:
    if not skill_name:
        return False
    dst = os.path.join(skills_root, skill_name)
    try:
        if os.path.isfile(os.path.join(dst, "SKILL.md")):
            return False
        os.makedirs(dst, exist_ok=True)
        content = skill_fallback_notice_text(skill_name, reason, stage, skills_root)
        with open(os.path.join(dst, FALLBACK_FILENAME), "w", encoding="utf-8") as f:
            f.write(content)
        _log_fallback.warning(
            f"[skill] fallback file written: skill={skill_name} "
            f"stage={stage or 'unknown'} dir={dst} reason={reason or 'unknown'}")
        return True
    except Exception as e:
        _log_fallback.error(
            f"[skill] fallback file write failed: skill={skill_name} "
            f"stage={stage}: {e}")
        return False

# Issue #6523/#6722：职责 CLI 命令卡。soul-only 任务必发；外部 skill
# 未自带 CLI 指导文件时也发——官方技能自带 references/，重复注入只会扩大上下文。
# ── Issue #6695：绑定技能未物化 → 按注册源重拉自愈 ──────────────────────────
# 失败原因码按「注册源里有没有这个技能」二分，调用方据此决定重派还是拒执行：
#   * 注册源有它（skill_id / scope / 取包通道任一在手）而本地快照没落下 →
#     可重试派发错误：换引擎或换 worker 重派，新一轮 claim 会重新下发包通道。
#   * 注册源没有它（绑定名非法，没有任何可拉取的东西）→ 永久，保持 Issue #887
#     拒执行语义（fail-closed，不重试、不静默换源）。
SKILL_REPULL_CAUSE = "skill_materialize_transient"
SKILL_BINDING_CAUSE = "skill_binding_invalid"

#: 重拉限速：注册源与 OBS 是共享读资源，无上限重拉会把「单工位缺技能」放大成
#: 注册源读风暴。计数在取包之前扣减——取包失败同样算一次。
#: 口径是**单进程**：窗口保存在进程内存里，worker/引擎各自计数，集群总次数 = 进程数 ×
#: 额度。重派本身就会换进程，这条限速只压住「同一进程反复为重派失败的任务取包」，
#: 用于让共享读资源免遭单点打爆，不是集群级配额。
REPULL_MAX_ENV = "GRAPE_SKILL_REPULL_MAX"
REPULL_WINDOW_ENV = "GRAPE_SKILL_REPULL_WINDOW"
_REPULL_MAX_DEFAULT = 3
_REPULL_WINDOW_DEFAULT = 3600

_repull_guard = threading.Lock()
#: skill_name → 本进程内的取包时间戳（monotonic）。窗口外的戳与空键在每次取用/复位时淘汰。
_repull_history: dict = {}

def _repull_int_env(name: str, default: int) -> int:
    """读限速 env 整数：缺省/空白/非法/小于 1 一律回落 ``default``。

    小于 1 的额度或窗口没有可用语义（0 次额度=永远限速，0 秒窗口=任何时间戳
    都已过期），把它夹到 1 只会让配置错误变成静默退化的限速，因此按默认口径跑。
    """
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value >= 1 else default

def _repull_take_window(skill_name: str, now: float) -> tuple:
    """占用一次窗口配额，返回 ``(allowed, used, cap)``（used 含本次）。

    同一技能名窗口过期的键会被清掉——限速表不能随技能名只增不减。
    """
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
    """清空限速窗口（仅测试与运维手工复位使用）。"""
    with _repull_guard:
        _repull_history.clear()


def build_repull_fetch(*, zip_url: str = "", obs_key: str = "",
                       fetch_url=None, fetch_key=None):
    """装配本轮已下发的取包通道为一个 fetch 闭包（Issue #6695）。

    通道顺序固定：预签名 URL → OBS 键代拉。两者皆无返回 ``None``——调用方
    据此说明本轮无从取包，``repull_registered_skill`` 只判绑定是否成立。``fetch_url`` /
    ``fetch_key`` 是两侧各自的传输（worker 侧引擎取包、direct 侧服务端取包），通道优先级
    与「有没有通道」的判定只在这里写一份：两处各写一份时，改一侧漏一侧不会有任何报错。
    """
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
    """把重拉结论并进一致性判定（worker 门禁与 direct 门禁同一实现，Issue #6695）。

    ``cause == SKILL_REPULL_CAUSE`` 表示「注册源在、本轮没落地」：判定必须带上该原因码，
    拒执行文案才会被失败归类认成可重派派发错误（换引擎/worker 重派）；绑定非法不挂码，
    保持 Issue #887 拒执行终态。返回新 dict，不改调用方持有的判定。
    """
    out = dict(sv or {})
    rp = repull if isinstance(repull, dict) else {}
    if out.get("ok") is False and str(rp.get("cause") or "") == SKILL_REPULL_CAUSE:
        out["cause"] = SKILL_REPULL_CAUSE
        out["reason"] = (f"{out.get('reason') or ''} | re-pull: "
                         f"{rp.get('detail') or rp.get('status')} "
                         f"(attempts={rp.get('attempts') or 0})")
    return out


def _repull_fetch_and_install(skills_root: str, name: str, *, scope: str,
                              fetch_zip=None, source_dir: str = "",
                              meta: dict | None = None) -> tuple:
    """取包 + 原子物化 + 落地复验，返回 ``(ok, detail, source)``（Issue #6695）。

    注册源的两条取包通道都试：zip 先打（worker 预签名 URL / ``__obs_key__`` 代拉、
    direct 服务端取包），未落地再用注册目录。``source`` 记录本轮实际用过的通道，
    与 ``ok`` 无关——轨迹要能看出重拉走的是哪条路。
    """
    _meta = meta if isinstance(meta, dict) else {}
    ok = False
    detail = ""
    source = ""
    raw: bytes | None = None
    if callable(fetch_zip):
        try:
            raw = fetch_zip()
        except Exception as e:  # noqa: BLE001 - 取包失败按未取到处理，异常不逃逸
            raw = None
            detail = f"registry zip fetch raised: {e}"
        if raw:
            source = "obs_zip"
            _ok, installed, reason = materialize_skill_zip_atomic(
                skills_root, raw, scope=scope, meta=_meta)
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
            skills_root, name, source_dir, scope=scope, meta=_meta)
        source = source or "registry_dir"
        if ok2:
            ok = True
            detail = ""
        elif not detail:
            detail = f"registry dir materialize failed: {reason2}"
    if ok and not os.path.isfile(os.path.join(skills_root, name, "SKILL.md")):
        ok = False
        detail = f"bound skill '{name}' still absent after re-pull"
    return ok, (detail or "")[:300], source


def repull_registered_skill(skills_root: str, skill_name: str, *,
                            skill_id=0, scope: str = "", fetch_zip=None,
                            source_dir: str = "", meta: dict | None = None,
                            stage: str = "") -> dict:
    """绑定技能未物化时按注册源重拉并二次物化（Issue #6695）。

    只处理「注册源里有、本地没落下」这一事实。取包通道由调用方注入——worker 侧
    是 claim 载荷里的预签名 URL / ``__obs_key__`` 代拉，direct 侧是服务端
    ``get_skill_zip_bytes``——本函数不新增通道，只收口限速、原子物化与失败归类。

    返回 ``status`` / ``cause`` / ``attempts`` / ``rate_limited`` / ``source`` /
    ``detail``（外加 ``skill`` / ``skill_id`` / ``scope`` / ``stage`` 供轨迹留痕）：
    ``cause == SKILL_REPULL_CAUSE`` 表示应归为可重试派发错误（本轮尝试过但没落地，
    或被限速跳过）；``cause == SKILL_BINDING_CAUSE`` 表示应保持拒执行终态；
    ``status == "ok"`` 时 ``cause`` 为空——落了地就不该留可重派原因码，复检若仍
    不通过要按复检自己的结论判。
    """
    name = (skill_name or "").strip()
    out = {"status": "failed", "cause": SKILL_BINDING_CAUSE, "attempts": 0,
           "rate_limited": False, "source": "", "detail": "",
           "skill": name, "skill_id": int(skill_id or 0),
           "scope": str(scope or ""), "stage": stage or ""}
    if not name or not skills_root:
        out["detail"] = "no bound skill name or skills root; nothing to re-pull"
        return out
    # 注册源有无该技能的证据全部来自调用方载荷：skill_id / scope / 已下发的取包
    # 通道。三者皆无说明绑定名在注册源里根本不存在，重拉无从下手。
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
            skills_root, name, scope=out["scope"], fetch_zip=fetch_zip,
            source_dir=source_dir, meta=meta)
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
    """判定任务是否 soul-only：skill 为空且带 Soul 标记。

    标记来源二选一：worker 侧 env ``GRAPE_SOUL_NODE=1``（#5999 快照下发），
    direct 侧 evt ``_soul`` 正文（#5999 派发写入）。两者皆无 → 老场景/技能节点。
    """
    if str(skill_name or "").strip():
        return False
    if str((env or {}).get("GRAPE_SOUL_NODE") or "") == "1":
        return True
    if str((evt or {}).get("GRAPE_SOUL_NODE") or "") == "1":
        return True
    return bool(str((evt or {}).get("_soul") or "").strip())

def skill_pack_has_cli_reference(skill_dir: str, skill_name: str) -> tuple:
    """技能包是否自带 CLI 指导文件；返回 ``(has, detail)``。

    检查 ``<skill_dir>/<skill_name>/references/`` 下 ``CLI_REFERENCE_SHIPPED_FILES``
    任一存在即视为自带。目录缺失/读取异常按无自带处理（fail-open 发卡），detail
    记录判定依据供调用方留痕。
    """
    name = str(skill_name or "").strip()
    if not name:
        return False, "no skill name"
    refs = os.path.join(str(skill_dir or ""), name, "references")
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
                   env: dict | None = None, evt: dict | None = None) -> dict:
    """判定是否物化职责命令卡；返回 ``{"needs", "branch", "detail"}``。

    分支 A：soul-only（skill 空 + Soul 标记）保持 #6523 口径。
    分支 B：skill 非空且技能包未自带 CLI 指导文件。
    官方技能（自带任一文件）不命中，prompt 保持逐字节不变。
    """
    result = {"needs": False, "branch": "", "detail": ""}
    if is_soul_only_task(skill_name, env=env, evt=evt):
        result.update(needs=True, branch="soul_only",
                      detail="soul-only node without skill")
        return result
    name = str(skill_name or "").strip()
    if not name:
        result["detail"] = "no skill bound"
        return result
    has_reference, detail = skill_pack_has_cli_reference(skill_dir, name)
    result["detail"] = detail
    if not has_reference:
        result.update(needs=True, branch="external_skill")
    return result

def _cli_reference_assets_dir() -> str:
    """命令卡入库目录（``assets/cli-reference``）；允许环境变量覆盖便于部署/测试。"""
    override = str(os.environ.get("GRAPE_CLI_REFERENCE_ASSETS_DIR") or "").strip()
    if override:
        return override
    return os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "..", "assets", "cli-reference"))

def read_cli_reference_asset(agent_type: str) -> tuple:
    """读取职责命令卡资产；返回 ``(content, source)``。缺失/非法职责返回 ``("", 原因)``。"""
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
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, dest)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

def materialize_cli_reference_card(skills_root: str, agent_type: str) -> dict:
    """把职责命令卡原子写入 ``skills_root/_cli-reference/``（幂等）。

    返回 ``{"status": ok|missing|degraded, "detail", "path", "rel", "sha"}``；
    调用方必须在 ``status != ok`` 时降级（不出 prompt 指针、留痕），不得阻断任务。
    """
    role = str(agent_type or "").strip()
    result = {"status": "missing", "detail": "", "path": "", "rel": "", "sha": ""}
    content, source = read_cli_reference_asset(role)
    if not content:
        result["detail"] = source
        return result
    rel = f"{CLI_REFERENCE_DIRNAME}/cli-reference-{role}.md"
    dest = os.path.join(skills_root, CLI_REFERENCE_DIRNAME, f"cli-reference-{role}.md")
    result["sha"] = hashlib.sha1(content.encode("utf-8")).hexdigest()[:8]
    try:
        if os.path.isfile(dest):
            with open(dest, "r", encoding="utf-8", errors="ignore") as f:
                if f.read() == content:
                    result.update(status="ok", path=dest, rel=rel)
                    return result
        _atomic_write_text(dest, content)
        result.update(status="ok", path=dest, rel=rel)
    except Exception as e:
        result.update(status="degraded",
                      detail=f"cli reference card write failed: {e}")
    return result

def cli_reference_pointer_line(path: str) -> str:
    """prompt 的唯一 CLI 卡指针（指向可读文件，不内联命令）。

    CS2-07：追加半句独立成行；soul-only 无技能场景不提「技能中」，措辞通用化。
    """
    return (f"\n\ngrape CLI 命令全集（本职责）: {path}\n"
            "——动手前用 read 工具按需查阅；认证与安装说明在文件头部。\n"
            "涉及平台操作（建 PR / 评论 / 查任务 / 收尾等）时，一律用本卡中的 grape 命令执行。")


def emit_cli_card_pointer(prompt: str, skills_root: str, agent_type: str,
                          skill_name: str = "") -> str:
    """Issue #6722（扩展 #6523）：物化职责命令卡并追加唯一指针（四调用点共用单一出口，CS1-14）。

    - skill_name 为空（soul-only，#6523 口径）→ 无条件发卡；
    - skill_name 非空 → needs_cli_card 判定；入参必须是**实际落盘的有效技能名**
      （#617 异名回退场景由调用方传 _final_skill / _mat["skill_name"]，CS5-16——
      按请求名探测会把官方回退误判为「未自带」而多发卡）；
    - 卡缺失/降级 → cli_reference_card_missing 留痕，prompt 原样返回。
    """
    if skill_name:
        _need = needs_cli_card(skill_name, skills_root, agent_type)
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
                                     skill_id: int = 0, baseline_dir=None) -> dict:
    result = {"status": "degraded", "detail": "", "skill_dir": ""}
    try:
        kind, payload = primary() if callable(primary) else ("none", "no primary source")
    except Exception as e:
        kind, payload = "none", f"primary source error: {e}"

    # Issue #1635 review：scope/skill_id 支持惰性取值（callable）。服务端主渠道的来源
    # meta 由 primary() 执行时才写入，若调用点在参数求值阶段直接读取 dict 会恒为空
    # （scope="" skill_id=0），导致 direct/服务端主链路漂移校验被完全跳过。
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

    # baseline_dir=None 且未指定 scope → 不做漂移校验（向后兼容旧调用）
    _baseline = baseline_dir if baseline_dir is not None else ("" if scope else None)
    _meta: dict = {}

    ok, reason = False, ""
    if kind == "zip":
        _zip_ok, _skills, reason = materialize_skill_zip_atomic(
            skills_root, payload or b"", baseline_dir=_baseline, scope=scope, meta=_meta)
        ok = _zip_ok
        # Issue #564 review：zip 部分成功（或全成功）都必须确认目标 skill_name
        # 属于实际 installed 列表，否则视为未物化 → 进入官方包回退链。
        if ok and skill_name and skill_name not in (_skills or []):
            ok = False
            reason = (f"target skill '{skill_name}' not in materialized list "
                      f"[{', '.join(_skills or [])}]")
        if not ok and not reason:
            reason = "zip materialize failed"
    elif kind == "files":
        ok, reason = materialize_skill_files_atomic(
            skills_root, skill_name, payload or {},
            baseline_dir=_baseline, scope=scope, meta=_meta)
    elif kind == "dir":
        ok, reason = materialize_skill_dir_atomic(
            skills_root, skill_name, payload, baseline_dir=_baseline, scope=scope, meta=_meta)

    if ok:
        result["status"] = "ok"
        result["skill_dir"] = os.path.join(skills_root, skill_name) if skill_name else skills_root
        return _finalize_skill_result(
            result, skills_root, skill_name, skill_id, scope, skill_type,
            _baseline, _meta, kind)

    # 主渠道失败/缺失 → 回退官方技能包（resolve_official_skill_path → 本地目录 copytree）
    _fb_reason = reason if kind != "none" else (payload or "skill source unavailable")
    try:
        from src.kernel.config import resolve_official_skill_path
        _official = resolve_official_skill_path(skill_name or "")
    except Exception as e:
        _official = ""
        _log.warning(f"skill fallback resolve failed for {skill_name}: {e}")
    if _official and os.path.isfile(_official):
        _fb_official_name = skill_name or os.path.basename(os.path.dirname(_official))
        ok2, reason2 = materialize_skill_dir_atomic(
            skills_root, _fb_official_name, os.path.dirname(_official))
        if ok2:
            result["status"] = "fallback"
            result["detail"] = f"primary skill source failed ({_fb_reason}); " \
                               f"materialized official skill package instead"
            result["skill_dir"] = os.path.join(skills_root, _fb_official_name)
            # Issue #3914 D：回退结果带替身技能名（declared_fallback 判定的单点来源，
            # 调用点无需用 basename(skill_dir) 反推）
            result["skill_name"] = _fb_official_name
            # 官方回退内容与来源口径一致：scope=official，skill_id 未知记 0（不使用主
            # 渠道 skill_id，避免「主来源 id + 官方 digest」溯源错配，review）。
            result.update(build_skill_drift_and_source(
                skills_root, _fb_official_name, 0, "official", skill_type,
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
            ok3, reason3 = materialize_skill_dir_atomic(skills_root, _fb_name, _fb_dir)
            if ok3:
                result["status"] = "fallback"
                result["skill_dir"] = os.path.join(skills_root, _fb_name)
                result["skill_id"] = _fb_id
                # Issue #3914 D：同上，替身技能名随结果返回（门禁按它判 declared_fallback）
                result["skill_name"] = _fb_name
                result["detail"] = (
                    f"skill '{skill_name}' not found ({_fb_reason}); materialized official "
                    f"checker '{_fb_name}' for agent_type '{agent_type}' instead "
                    f"(fetch via `grape skills detail --skill_id {_fb_id}`)")
                # review：agent_type 回退同样构造 source/drift（官方检查器 scope=official）
                result.update(build_skill_drift_and_source(
                    skills_root, _fb_name, _fb_id, "official", skill_type,
                    _baseline if _baseline is not None else ""))
                return result
            _fb_reason = f"{_fb_reason}; agent_type checker fallback failed ({reason3})"

    result["status"] = "degraded"
    result["detail"] = _fb_reason
    result["source"] = {"skill_id": int(skill_id or 0), "scope": scope or "unknown",
                        "type": skill_type or "", "version": "unknown", "digest": ""}
    result["drift"] = compute_skill_drift("", "")
    return result

def _scan_materialized_skills(skill_dir: str) -> list:
    skills = []
    try:
        for entry in sorted(os.listdir(skill_dir)):
            if entry.startswith(TMP_PREFIX):
                continue
            if os.path.isfile(os.path.join(skill_dir, entry, "SKILL.md")):
                skills.append(entry)
    except Exception:
        pass
    return skills

# Issue #887：evt 携带一致性判定结果的契约键（event_pipeline / scheduler 共用，
# 消除跨 ~500 行的魔法字符串隐式耦合；缺失时调用方显式降级放行 + 告警）。
SKILL_CONSISTENCY_KEY = "_skill_consistency"

# Issue #6862：绑定技能落盘与判定可见性之间有窗口——物化（OBS 解压 / copytree）与
# 执行前校验并行时，校验读到的是物化前的目录快照，于是「绑定未物化 + 缓存持有异名
# 技能」被判成立而整单拒跑，随后技能又落盘（事后工位两者并存）。判定前先做有界等待，
# 把窗口内的竞态收敛为「等到即通过」；上限内等不到才按真异常拒跑。
VERIFY_WAIT_ENV = "GRAPE_SKILL_VERIFY_WAIT_SEC"
VERIFY_BACKOFF_ENV = "GRAPE_SKILL_VERIFY_BACKOFF_SEC"
# 数值来源（五源闸门登记）：默认 3.0s 取自 #6862 同日三节点复发单的实测——物化走
# 「临时目录 + 原子改名」，复现窗口内 copytree/OBS 拉取均在 3s 内收敛；超出即按真异常
# 拒跑（runbook 的 materializing 分类兜底重派）。无更大样本实测，故同时暴露 env 可调。
_VERIFY_WAIT_DEFAULT = 3.0
# 退避 0.2s 起（明确定义：#6862 runbook 的判定时机节是明确业务要求）；倍增封顶 0.5s 同源
# （runbook「0.2s 起、逐轮倍增到 0.5s」）。辅助实测（2026-12-17，本机 aarch64/ext4，
# 200 轮双线程）：rename 原子改名后的可见性延迟 p50=0.031ms / p95=0.048ms / max=0.135ms
# ——等待窗口覆盖的是调度粒度而非文件系统可见性，退避取百毫秒级即为保守值。
_VERIFY_BACKOFF_DEFAULT = 0.2
# 倍增封顶（与 runbook 同源）：循环内 min(_interval*2, 本值)；不用 env 上限当封顶——
# env 上限是误配保护，与倍增封顶是两把尺子，混用会形成双重封顶。
_VERIFY_BACKOFF_CAP = 0.5
# 误配保护上限：等待预算不超过 30s，避免把执行前校验拖成分钟级阻塞。
# 来源=五源登记：<undecided: 需要最长物化耗时 p99 测量>（docs/issue-6862/pending-values.md）。
_VERIFY_WAIT_MAX = 30.0
# env 可配的退避起始上限（推导式，非拍脑袋）：= 等待绝对上限 / 15。口径注意：「误配
# 顶格时预算内保 ≥15 轮」**仅在等待预算同时取 30s 上限时成立**；默认 3s 预算下退避
# 顶格 2.0s 时约 3 轮（首轮 2s + 0.5s 封顶两轮）——该上限的本意是拦「把退避配到与
# 等待预算同量级」的误配，不是轮次下限承诺（轮次由封顶 0.5s 保证）。
_VERIFY_BACKOFF_MAX = _VERIFY_WAIT_MAX / 15
# 重探轮次下限保护：实测 rename 可见性 p95=0.048ms，0.02s 量级仍有 ~400× 裕度——
# 下限只为防「封顶后剩余预算只够一次 stat」的退化，非覆盖文件系统延迟本身。
_VERIFY_BACKOFF_FLOOR = 0.02

def _verify_env_float(name: str, default: float, upper: float | None = None) -> float:
    try:
        _v = float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        _v = float(default)
    # NaN/inf 能通过 float() 但会让 deadline 比较恒 False → 等待循环永不退出；按误配回落默认。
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
    """技能根目录当前条目指纹；等待期间指纹变化 = 物化确实在推进（失败类别据此区分）。"""
    try:
        return ",".join(sorted(os.listdir(skill_dir)))
    except Exception:
        return ""

def _wait_for_bound_skill(skill_dir: str, bound: str,
                          budget: float | None = None) -> dict:
    """有界等待 ``<skill_dir>/<bound>/SKILL.md`` 出现。

    budget 为 None 时取 ``GRAPE_SKILL_VERIFY_WAIT_SEC``（默认 3s）；每轮按
    ``GRAPE_SKILL_VERIFY_BACKOFF_SEC`` 起始间隔倍增重探（上限 0.5s），不越过 deadline。
    返回 found/attempts（重探次数，正常路径不等待即 0）/waited_sec/progressed。

    等待是阻塞自旋，只在「绑定未落盘」这条异常路径上发生，耗时以 budget 为上界：调用方
    可能是 worker 的事件循环，正常路径（绑定已落盘）一次都不进入这里。
    """
    _budget = verify_wait_budget() if budget is None else max(0.0, float(budget))
    out = {"found": os.path.isfile(os.path.join(skill_dir, bound, "SKILL.md")),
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
            # 只有真正「等满预算仍未落盘」才计 materialize timeout（CS5-16：
            # 此前的计数在 skill_mismatch_error 格式化函数里，materializing/
            # materialized_elsewhere/not_materialized 等非超时拒跑也会被计入，
            # 指标语义与告警口径偏移）。
            from src.kernel.batch_fault_metrics import fault_inc
            fault_inc("skill_materialize_timeout", detail="wait_budget_expired")
            break
        time.sleep(min(_interval, _remaining))
        out["attempts"] += 1
        if os.path.isfile(os.path.join(skill_dir, bound, "SKILL.md")):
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
                            elsewhere: bool = False) -> dict:
    """补拒跑现场事实：期望目录绝对路径 / 实际目录内容 / 判定时刻 / 失败类别。

    类别只陈述可观测的时序事实，不推断原因：等待期间目录指纹有推进 → ``materializing``
    （物化在跑但未落完）；目录已持有其它技能而全程无变化 → ``materialized_elsewhere``
    （绑定技能的落点在别处）；都没有 → ``not_materialized``（始终没有落盘动作）。
    """
    from datetime import datetime, timezone
    sv["expected_dir"] = os.path.abspath(os.path.join(skill_dir, bound))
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
    # Issue #6695：只有「注册源在、本轮没落地」才带原因码——它让失败归类走可重试派发错误
    # （换引擎/worker 重派），而非落永久判死。绑定非法保持原文案不变。
    _cause = str(sv.get("cause") or "").strip()
    if _cause == SKILL_REPULL_CAUSE:
        msg = f"[skill_mismatch] {SKILL_REPULL_CAUSE}: {_reason}"
    else:
        msg = f"[skill_mismatch] {_reason}"
    # Issue #6862：拒跑现场自重述 reason 的对象名升级为可定位事实——期望目录（绝对路径）
    # /实际目录内容/失败类别/判定时刻/等待重探次数；缺字段时保持原样，不虚构。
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
                                             skill_origin: str = "") -> dict:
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
    from src.domains.runtime.engine.health import check_skill_consistency
    if os.path.isfile(os.path.join(skill_dir, bound, "SKILL.md")):
        result["reason"] = "bound skill materialized"
        return result
    _fb_name = str(((skill_fallback or {}).get("skill_name")) or "").strip()
    if _fb_name and os.path.isfile(os.path.join(skill_dir, _fb_name, "SKILL.md")):
        _chk = check_skill_consistency(bound, _fb_name, declared=True)
        result.update({"actual": _fb_name, "source": "declared_fallback",
                       "ok": _chk["ok"], "reason": _chk["detail"]})
        return result
    # Issue #6862：绑定未落盘且无明示回退时，先在预算内等它落盘（物化在跑、判定先到）。
    # 明示回退已成立的分支不等——那场景绑定技能本就不该出现，等待只会白拖。
    _wait = _wait_for_bound_skill(skill_dir, bound)
    result["retries"] = _wait["attempts"]
    result["waited_sec"] = _wait["waited_sec"]
    if _wait["found"]:
        # 最终来源就是「物化完成」，与判前即已落盘的 bound/origin 语义区分开：这条
        # 结论本身要告诉下游本次是通过等待窗口内的落盘才通过的。
        result.update({"source": "materialized",
                       "reason": (f"bound skill materialized after bounded wait "
                                  f"({_wait['attempts']} retries, {_wait['waited_sec']}s)")})
        return result
    # 引擎原生缓存（extra_scan_dirs）：绑定同名技能存在 → 引擎按绑定名加载，内容一致
    _extra = [d for d in (extra_scan_dirs or []) if d and os.path.isdir(d)]
    _extra_others: list[str] = []
    for _d in _extra:
        _extra_others.extend(s for s in _scan_materialized_skills(_d) if s != bound)
    # 绑定未物化：任务技能目录本地缓存若存在其它技能，执行将由缓存决定 → 拒绝（fail-fast）
    # （seq=46108 原始场景：残留优先于 FALLBACK.md，杜绝静默跑错流程）
    _others = [s for s in _scan_materialized_skills(skill_dir) if s != bound]
    if _others:
        result.update({"ok": False, "actual": _others[0], "source": "local_cache",
                       "reason": (f"bound skill '{bound}' not materialized while local skill "
                                  f"cache holds other skill(s) [{', '.join(_others[:5])}]; "
                                  f"refusing execution to prevent silent wrong-skill run "
                                  f"(Issue #887)"),
                       "local_cache": _others})
        return _with_skill_diagnostics(result, skill_dir, bound,
                                       progressed=_wait["progressed"])
    if os.path.isfile(os.path.join(skill_dir, bound, FALLBACK_FILENAME)):
        result.update({"source": "degraded_recovery",
                       "reason": ("bound skill not materialized; FALLBACK.md instructs "
                                  "authoritative fetch via `grape skills detail` "
                                  "(Issue #607 recovery, actual stays bound)"),
                       "local_cache": _extra_others[:10]})
        return result
    if any(os.path.isfile(os.path.join(_d, bound, "SKILL.md")) for _d in _extra):
        result.update({"source": "engine_native",
                       "reason": ("bound skill not materialized in task skill dir but "
                                  "present in engine native skill cache; engine loads "
                                  "the bound skill by name (Issue #887)"),
                       "local_cache": _extra_others[:10]})
        return result
    # 引擎原生缓存残留（seq=46108 原生缓存版）：绑定无处可加载 + 原生缓存持有其它
    # 技能 + 无 FALLBACK.md 权威取回指引 → 引擎将随原生缓存跑错技能 → 拒绝。
    if _extra_others:
        result.update({"ok": False, "actual": _extra_others[0], "source": "engine_native",
                       "reason": (f"bound skill '{bound}' not materialized anywhere while "
                                  f"engine native skill cache holds other skill(s) "
                                  f"[{', '.join(_extra_others[:5])}]; refusing execution "
                                  f"to prevent silent wrong-skill run (Issue #887)"),
                       "local_cache": _extra_others[:10]})
        return _with_skill_diagnostics(result, skill_dir, bound,
                                       progressed=_wait["progressed"], elsewhere=True)
    result.update({"source": "missing",
                   "reason": "bound skill not materialized and no local cache content; "
                             "prompt instructs authoritative fetch"})
    return _with_skill_diagnostics(result, skill_dir, bound,
                                   progressed=_wait["progressed"])

def verify_skill_execution_consistency(skill_name: str, skill_dir: str,
                                       skill_fallback: dict | None = None,
                                       extra_scan_dirs: list | None = None,
                                       skill_origin: str = "") -> dict:
    return _verify_skill_execution_consistency_core(
        skill_name, skill_dir, skill_fallback=skill_fallback,
        extra_scan_dirs=extra_scan_dirs, skill_origin=skill_origin)

import hashlib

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
    # 平台同步链回填的仓库根共享片段（如 references/temp-dir-snippet.md）：
    # 被本包 SKILL.md 引用、包内实际存在，但基线副本尚未回填 → 属平台补齐，不是技能
    # 自造内容，不计入漂移新增（否则跨机物化会被 content_mismatch 拦下）。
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
    if (scope or "") != "official" or not isinstance(drift, dict):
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
                                 baseline_dir: str = "") -> dict:
    d = os.path.join(skill_dir, skill_name) if skill_name else skill_dir
    base = baseline_dir if baseline_dir else resolve_baseline_dir(skill_name)
    return {
        "drift": compute_skill_drift(d, base),
        "source": build_skill_source(d, "", skill_id, scope, skill_type),
    }

def _apply_baseline_check(skill_dir: str, skill_name: str, baseline_dir, scope: str,
                          meta: dict | None) -> tuple:
    if baseline_dir is None and not scope:
        return True, ""
    base = baseline_dir if baseline_dir else resolve_baseline_dir(skill_name)
    drift = compute_skill_drift(skill_dir, base)
    if isinstance(meta, dict):
        meta.setdefault("drift", drift)
    if drift_blocks(drift, scope):
        return False, f"baseline drift blocked (scope={scope}): {drift_summary(drift)}"
    if scope in ("user", "repo") and drift.get("baseline_available"):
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
                           baseline_dir, meta, kind: str) -> dict:
    _skill_path = os.path.join(skills_root, skill_name) if skill_name else skills_root
    _enabled = baseline_dir is not None
    _drift = _meta_drift(meta, skill_name, kind) if _enabled else None
    if _drift is not None:
        result["drift"] = _drift
        result["source"] = build_skill_source(_skill_path, "", skill_id, scope, skill_type)
    elif _enabled:
        result.update(build_skill_drift_and_source(
            skills_root, skill_name, skill_id, scope, skill_type, baseline_dir))
    else:
        result["source"] = build_skill_source(_skill_path, "", skill_id, scope, skill_type)
        result["drift"] = None
    return result

try:
    from src.kernel.config import log as _log
except Exception:  # pragma: no cover
    import logging as _logging

    _log = _logging.getLogger(__name__)

# Issue #1635：物化包与仓库基线的双向漂移校验。
MANIFEST_EXCLUDE_NAMES = {FALLBACK_FILENAME}

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")
