"""Issue #6708：worker.log 轮转（maxBytes/backupCount，超限滚动并清理旧备份）。"""
import logging
import os

from src.kernel import worker_log_rotation as r


def _write(path, text):
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)


class TestCopytruncate:
    def test_rotates_oversized_redirect_log_and_keeps_backups(self, tmp_path):
        log = tmp_path / "worker.log"
        _write(log, "x" * 400)
        assert r.rotate_copytruncate(str(log), max_bytes=100, backup_count=2) is True
        assert os.path.getsize(log) == 0                      # 原地截断，写者继续追加
        assert os.path.getsize(str(log) + ".1") == 400        # 内容先落到 .1

    def test_below_threshold_untouched(self, tmp_path):
        log = tmp_path / "worker.log"
        _write(log, "small")
        assert r.rotate_copytruncate(str(log), max_bytes=100) is False
        assert log.read_text(encoding="utf-8") == "small"

    def test_backup_count_bounds_number_of_files(self, tmp_path):
        log = tmp_path / "worker.log"
        for _ in range(4):
            _write(log, "y" * 400)
            r.rotate_copytruncate(str(log), max_bytes=100, backup_count=2)
        backups = [n for n in os.listdir(tmp_path) if n.startswith("worker.log.")]
        assert len(backups) <= 2                              # 只保留 backupCount 份
        assert os.path.getsize(str(log) + ".1") == 400


class TestRotatingHandler:
    def test_handler_honors_max_bytes_and_backup_count(self, tmp_path):
        log = tmp_path / "devops-bot.log"
        handler = r.build_rotating_handler(str(log), max_bytes=200, backup_count=2)
        logger = logging.getLogger("test-6708-rotate")
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        for i in range(20):
            logger.info("line-%02d-%s", i, "z" * 30)
        handler.close()
        assert os.path.isfile(str(log) + ".1")
        assert not os.path.isfile(str(log) + ".3")            # 不超保留份数