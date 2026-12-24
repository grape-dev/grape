from __future__ import annotations


def test_message_report_alias():
    from src.domains.runtime.engine.message_report import (
        build_msg_entry_id,
        degrade_failed_batch,
        truncate_message,
    )


def test_client_alias():
    from src.domains.runtime.engine.client import ReportBatchError


def test_health_alias():
    from src.domains.runtime.engine.health import aggregate_skill_consistency, parse_dt


def test_engine_select_alias():
    from src.domains.runtime.engine.engine_select import node_matches_agent_role


def test_task_log_stream_alias():
    from src.domains.runtime.engine.task_log_stream import build_skill_source_message


def test_os_adapter_alias():
    from src.domains.runtime.engine.os_adapter import engine_skill_dirs
