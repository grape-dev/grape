"""执行结果失败判据的中立单一来源（Issue #4802 / PR #2744 复审 REQ-D14）。

云端执行结果经 ``_execute_fn`` 注入回流到 ``agent._run_loop``（``cloud_worker.py``
的 ``_cloud_run_loop`` 两处注入），生产侧（``cloud_worker._build_error_frame_result``
把 error 帧转成失败结果）与消费侧（``agent._run_loop`` 决定 complete / fail）判断
「这个结果是不是失败」必须用同一份判据。各写一份就是「改一处漏一处」的分叉：本轮
（head 6566eaf0）生产侧已收敛为「收到 error 帧即失败」，消费侧仍只看 ``_error``
真值——合成文案路径一退化，结果就回落到 ``no done event`` 兜底（#4802 原症状）。

本模块只读结果 dict 的标志位，**不 import ``cloud_worker`` / ``agent``**（也不 import
任何 runtime engine 模块），保证两侧都能安全引用而不制造模块级环（R5）。
"""

# 结果只置 ``_error_frame`` 而未给 ``_error`` 时的兜底原因（两侧同文案）。
EMPTY_ERROR_FRAME_REASON = "engine error frame with empty payload"


def result_is_error(result) -> bool:
    """结果是否代表失败：已收到 error 帧即失败，不再仅凭 ``_error`` 真值。

    非 dict 结果无失败标志（超时哨兵 / None / 字符串等由调用方各自语义处理）。
    """
    if not isinstance(result, dict):
        return False
    return bool(result.get("_error")) or bool(result.get("_error_frame"))


def result_failure_reason(result) -> str:
    """失败原因文本：优先 ``_error``，缺省时按 ``_error_frame`` 合成非空可读原因。

    消费侧直接上报 ``_error`` 会在「只置 ``_error_frame``」的结果上再次变成空原因，
    与生产侧同源取原因可避免第二套文案。``_raw_frame`` 由生产侧脱敏后写入，此处只做
    拼接，不重复打码。
    """
    if not isinstance(result, dict):
        return ""
    _text = str(result.get("_error") or "").strip()
    if _text:
        return _text
    if not result.get("_error_frame"):
        return ""
    _raw_frame = str(result.get("_raw_frame") or "").strip()
    if _raw_frame:
        return f"{EMPTY_ERROR_FRAME_REASON} (raw={_raw_frame})"
    return EMPTY_ERROR_FRAME_REASON
