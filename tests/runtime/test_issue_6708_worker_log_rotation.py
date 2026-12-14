"""Issue #6708：worker.log 轮转（maxBytes/backupCount，超限滚动并清理旧备份）。

进程内直写日志走 ``DailySizeRotatingFileHandler``：按大小滚动 + 备份名带日期时间
（时间维度不丢），backupCount 限制总量；重定向日志走 copytruncate。
"""
import logging
import os
import re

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


class TestDailySizeHandler:
    _BACKUP_RE = re.compile(r"^devops-bot\.log\.\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}")

    def test_size_rollover_keeps_date_in_backup_name(self, tmp_path):
        log = tmp_path / "devops-bot.log"
        handler = r.build_daily_rotating_handler(
            str(log), max_bytes=200, backup_count=5)
        logger = logging.getLogger("test-6708-daily")
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        for i in range(20):
            logger.info("line-%02d-%s", i, "z" * 30)
        handler.close()
        backups = [n for n in os.listdir(tmp_path) if self._BACKUP_RE.match(n)]
        assert backups, "大小滚动必须产生带日期时间的备份"
        assert os.path.getsize(log) < 200                      # 当前文件回到阈值下

    def test_same_day_multiple_rollovers_keep_unique_backups(self, tmp_path):
        log = tmp_path / "devops-bot.log"
        handler = r.build_daily_rotating_handler(
            str(log), max_bytes=200, backup_count=2)
        logger = logging.getLogger("test-6708-daily2")
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        for round_ in range(3):
            for i in range(10):
                logger.info("r%d-%02d-%s", round_, i, "w" * 30)
        handler.close()
        backups = [n for n in os.listdir(tmp_path) if self._BACKUP_RE.match(n)]
        assert len(backups) <= 2                               # backupCount 限总量
        assert len(set(backups)) == len(backups)               # 同日多次滚动不重名

    def test_below_threshold_no_backup(self, tmp_path):
        log = tmp_path / "devops-bot.log"
        handler = r.build_daily_rotating_handler(
            str(log), max_bytes=100_000, backup_count=5)
        logger = logging.getLogger("test-6708-daily3")
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        logger.info("one line")
        handler.close()
        backups = [n for n in os.listdir(tmp_path) if self._BACKUP_RE.match(n)]
        assert not backups                                      # 未超限不滚动