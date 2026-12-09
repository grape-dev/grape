"""Issue #4555：任务附件物化到工位 + prompt 引用路径自检。

派发侧（``enqueue_task``）把 ``_attach_list`` 生成的附件清单放进任务 payload
``attachments``；worker（``agent._execute_task``）与 direct
（``event_pipeline._materialize_direct_workdir``）在 **worktree 初始化之后、prompt
最终注入之前** 调用本模块，把附件原子落盘到 ``{ws}/attachments/``。

设计口径（Issue #2123 Spec）：
- 单文件超限（默认 20MB，``ATTACHMENT_MATERIALIZE_MAX_MB`` 可覆盖）或下载失败只降级
  记录，不阻断任务；
- 物化优先走 ``storage_key`` 存储直连 / 同机 ``local_path`` 复制，URL 仅作兜底下载；
- prompt 构建后的引用路径存在性自检：缺失的本地路径一律改写为带 ``expires_at``
  的签名 URL，并输出 warn 日志与缺失清单，死路径不得进入 prompt。

本模块为纯函数实现（无 DB / 全局状态），便于 worker 线程池调用与单测 mock。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.request

from src.kernel.attachment_refs import safe_filename as _safe_filename
from src.kernel.attachment_refs import url_fallback_text as _url_fallback_text
from src.kernel.config import log

DEFAULT_MAX_BYTES = 20 * 1024 * 1024


def _max_bytes() -> int:
    raw = os.environ.get("ATTACHMENT_MATERIALIZE_MAX_MB", "20")
    try:
        return int(raw) * 1024 * 1024
    except (TypeError, ValueError):
        return DEFAULT_MAX_BYTES


def parse_attachments(raw) -> list:
    """str/list 兼容解析附件清单；异形值/解析失败一律返回 ``[]``。

    worker 任务行 ``attachments`` 可能是 JSON 字符串（DB TEXT），而 direct evt /
    内存任务可能是 list；两侧共用本函数避免 list 值触发 ``json.loads`` TypeError。
    """
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _read_storage_bytes(storage_key: str):
    try:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
        if storage is None or not storage_key:
            return None
        return storage.read_bytes(storage_key)
    except Exception as e:  # noqa: BLE001 - 存储直连失败降级 URL
        log.debug(f"attachment materialize: storage read failed key={storage_key}: {e}")
        return None


DEFAULT_DOWNLOAD_TIMEOUT = 10.0


def _download_timeout() -> float:
    """URL 兜底下载超时（默认 10s，env 覆盖；MR !3485 B2 待决策数值）。"""
    raw = os.environ.get("ATTACHMENT_DOWNLOAD_TIMEOUT_SECONDS", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_DOWNLOAD_TIMEOUT
    return value if value > 0 else DEFAULT_DOWNLOAD_TIMEOUT


def _download_url(url: str):
    try:
        with urllib.request.urlopen(url, timeout=_download_timeout()) as resp:
            return resp.read()
    except Exception as e:  # noqa: BLE001 - 下载失败降级记录
        # 只记异常类型：URL 含 OBS 预签名 query，禁止整段落日志。
        log.debug(f"attachment materialize: url download failed: {type(e).__name__}")
        return None


def materialize_attachments(attachments, dest_dir: str, *,
                            max_bytes: int | None = None) -> dict:
    """把附件清单物化到 ``dest_dir``（原子 tmp+rename）。

    Returns:
        {
          "dir": dest_dir,
          "materialized": [filename, ...],
          "degraded": [{"filename", "reason", "url", "expires_at"}, ...],
        }
    """
    result = {"dir": dest_dir, "materialized": [], "degraded": []}
    if not attachments:
        return result
    limit = max_bytes if max_bytes is not None else _max_bytes()
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except Exception as e:  # noqa: BLE001 - 目录不可建 → 全部降级
        for att in attachments:
            result["degraded"].append({
                "filename": _safe_filename((att or {}).get("filename")),
                "reason": f"attachments dir unavailable: {e}",
                "url": (att or {}).get("url") or "",
                "expires_at": (att or {}).get("expires_at") or "",
            })
        log.warning(f"attachment materialize: dest dir unavailable {dest_dir}: {e}")
        return result

    for att in attachments:
        if not isinstance(att, dict):
            continue
        fname = _safe_filename(att.get("filename"))
        if not fname:
            continue
        url = str(att.get("url") or "")
        expires_at = str(att.get("expires_at") or "")

        def _degrade(reason: str, _fname=fname, _url=url, _exp=expires_at):
            result["degraded"].append({
                "filename": _fname, "reason": reason,
                "url": _url, "expires_at": _exp,
            })
            log.warning(f"attachment materialize degraded: file={_fname} reason={reason}")

        size_hint = att.get("size") or 0
        try:
            if size_hint and int(size_hint) > limit:
                _degrade(f"exceeds size limit ({size_hint}>{limit} bytes)")
                continue
        except (TypeError, ValueError):
            pass

        data = None
        storage_key = str(att.get("storage_key") or "")
        if storage_key:
            data = _read_storage_bytes(storage_key)
        if data is None:
            local_path = str(att.get("local_path") or "")
            if local_path and os.path.isfile(local_path):
                try:
                    with open(local_path, "rb") as f:
                        data = f.read()
                except Exception as e:  # noqa: BLE001
                    log.debug(f"attachment materialize: local copy failed {local_path}: {e}")
                    data = None
        if data is None and url:
            data = _download_url(url)
        if data is None:
            _degrade("download failed (storage/local/url all unavailable)")
            continue
        if len(data) > limit:
            _degrade(f"exceeds size limit ({len(data)}>{limit} bytes)")
            continue

        dest = os.path.join(dest_dir, fname)
        tmp = None
        fd = -1
        try:
            fd, tmp = tempfile.mkstemp(prefix=f".{fname}.", dir=dest_dir)
            with os.fdopen(fd, "wb") as f:
                fd = -1  # 所有权移交 file 对象，with 退出负责关闭
                f.write(data)
            os.replace(tmp, dest)
            result["materialized"].append(fname)
        except Exception as e:  # noqa: BLE001
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            _degrade(f"atomic write failed: {e}")

    if result["degraded"]:
        log.warning(
            f"attachment materialize: {len(result['materialized'])} ok, "
            f"{len(result['degraded'])} degraded dir={dest_dir}")
    return result


def rewrite_unresolved_attachments_placeholder(prompt: str, dest_dir: str,
                                               attachments) -> str:
    """兜底：物化目录未替换前残留的占位符逐文件替换（缺失时直接给 URL）。

    正常路径由调用方先把 ``{{ATTACHMENTS_DIR}}/<filename>`` 替换为真实路径，本函数
    处理「已知附件但占位符/异形路径仍在」的防御场景：存在文件 → 真实路径，缺失 →
    带 expires_at 的签名 URL，避免死路径进入 prompt。
    """
    if not prompt:
        return prompt
    by_name = {}
    for att in attachments or []:
        if isinstance(att, dict):
            fname = _safe_filename(att.get("filename"))
            if fname:
                by_name[fname] = att
    marker = "{{ATTACHMENTS_DIR}}/"
    for fname, att in by_name.items():
        ref = os.path.join(dest_dir, fname)
        if os.path.isfile(ref):
            prompt = prompt.replace(marker + fname, ref)
        else:
            prompt = prompt.replace(marker + fname, _url_fallback_text(att))
    # 裸目录占位符（其后无文件名）→ 真实物化目录；带文件名的残留不在这一步误替。
    prompt = re.sub(r"\{\{ATTACHMENTS_DIR\}\}(?!/)", dest_dir, prompt)
    # 已知附件已逐文件替换；此步仍残留的 ``{{ATTACHMENTS_DIR}}/<name>`` 属清单外/过期
    # 引用（构建与执行间清单变化）。不得落成不存在的绝对路径（死路径），保留可识别
    # 占位并告警，由调用方/模型按降级说明处理，不虚构 URL。
    leftover = []

    def _downgrade(m):
        leftover.append(m.group(1))
        return f"[attachment unavailable: {m.group(0)}]"

    prompt = re.sub(r"\{\{ATTACHMENTS_DIR\}\}/([^\s)\]>,;\"']+)", _downgrade, prompt)
    if leftover:
        log.warning("attachment placeholder unresolved (list stale/unknown): "
                    f"{sorted(set(leftover))}")
    return prompt


def rewrite_prompt_attachment_refs(prompt: str, dest_dir: str,
                                   attachments, *, log_prefix: str = "") -> tuple:
    """prompt 引用路径自检：缺失的本地附件引用改写为签名 URL。

    先由 ``rewrite_unresolved_attachments_placeholder`` 处理占位符/异形路径，再对
    已物化为绝对路径的引用做存在性自检，覆盖「占位符未替换」与「路径已替换但文件
    缺失」两种死路径场景。无附件清单时原样返回（不把占位符替换成不存在的绝对路径）。

    Returns:
        (new_prompt, missing_filenames)
    """
    if not prompt or not attachments:
        return prompt, []
    prompt = rewrite_unresolved_attachments_placeholder(prompt, dest_dir, attachments)
    missing = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        fname = _safe_filename(att.get("filename"))
        if not fname:
            continue
        ref = os.path.join(dest_dir, fname)
        if not os.path.isfile(ref):
            missing.append(fname)
            prompt = prompt.replace(ref, _url_fallback_text(att))
    if missing:
        log.warning(f"{log_prefix or 'attachment prompt self-check'}: "
                    f"missing local refs rewritten to signed URL: {missing}")
    return prompt, missing


def apply_attachment_prompt(prompt: str, dest_dir: str, attachments, *,
                            log_prefix: str = "") -> tuple:
    """物化后统一收口：占位符替换 + 引用路径存在性自检（worker/direct 共用）。

    返回 ``(new_prompt, missing_filenames)``；``missing`` 为缺失并已改写为签名 URL
    的附件名清单，供调用方结构化告警。
    """
    return rewrite_prompt_attachment_refs(
        prompt, dest_dir, attachments, log_prefix=log_prefix)
