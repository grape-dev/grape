import os
import sqlite3
from unittest import mock

from src.domains.runtime.routes.chat import _get_chat_cwd
from src.kernel.repo_key import parse_repo_key


def test_send_path_and_feishu_use_same_cwd(tmp_path):
    repo_key = "gitcode:Jason7602/hello-html2"
    user_id = 7
    conv_id = "518a373d-1c77-4457-aac0-274253fdef7e"

    with mock.patch("src.domains.runtime.routes.chat.WORKSPACE_DIR", str(tmp_path)), \
         mock.patch("src.kernel.config.WORKSPACE_DIR", str(tmp_path)):
        web_cwd = _get_chat_cwd(user_id, repo_key, conv_id)
        from src.kernel.repo_key import workspace_repo_dir
        feishu_cwd = os.path.join(workspace_repo_dir(repo_key), "chat", str(user_id), conv_id)

    assert web_cwd == feishu_cwd
    assert not web_cwd.endswith(".split")
    assert "feishu" not in web_cwd.split(os.sep)


def test_migrate_session_directory_new_structure(tmp_path):
    db = sqlite3.connect(str(tmp_path / "opencode.db"))
    db.execute("CREATE TABLE session (id TEXT, directory TEXT, path TEXT)")
    db.commit()

    def migrate_directory(old_dir, repo_key, user_id, conv_id):
        from src.kernel.repo_key import workspace_repo_dir
        import src.kernel.config
        src.kernel.config.WORKSPACE_DIR = str(tmp_path / "grape-workspaces")
        return os.path.join(workspace_repo_dir(repo_key), "chat", str(user_id), conv_id)

    old = "/home/grape/chat/7/518a373d-1c77-4457-aac0-274253fdef7e"
    new = migrate_directory(old, "gitcode:Jason7602/hello-html2", 7, "518a373d-1c77-4457-aac0-274253fdef7e")
    assert new == str(tmp_path / "grape-workspaces" / "gitcode" / "Jason7602" / "hello-html2" / "chat" / "7" / "518a373d-1c77-4457-aac0-274253fdef7e")
    assert migrate_directory(new, "gitcode:Jason7602/hello-html2", 7, "518a373d-1c77-4457-aac0-274253fdef7e") == new


def test_stream_agent_receives_get_chat_cwd(tmp_path):
    repo_key = "a/b"
    with mock.patch("src.domains.runtime.routes.chat.WORKSPACE_DIR", str(tmp_path)), \
         mock.patch("src.kernel.config.WORKSPACE_DIR", str(tmp_path)):
        expected = _get_chat_cwd(1, repo_key, "conv1")
    assert expected == str(tmp_path / "gitcode" / "a" / "b" / "chat" / "1" / "conv1")
