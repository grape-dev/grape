import os, sys, json

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))



def test_split_owner_repo_basic():
    from src.kernel.repo_key import split_owner_repo
    assert split_owner_repo("grape-dev/grape") == ("grape-dev", "grape")
    assert split_owner_repo("gitcode:grape-dev/grape") == ("grape-dev", "grape")
    assert split_owner_repo("github:org/repo") == ("org", "repo")
    assert split_owner_repo("") == ("", "")


def test_split_owner_repo_no_slash():
    from src.kernel.repo_key import split_owner_repo
    owner, repo = split_owner_repo("justname")
    assert owner == "justname" and repo == ""



def _env_from_execute_inner(actor="jason7602"):
    from src.kernel.repo_key import split_owner_repo
    repository = "grape-dev/grape"
    owner, rn = split_owner_repo(repository)
    env = {
        "REPO_FULL_NAME": repository,
        "REPO_OWNER": owner,
        "REPO_NAME": rn,
        "ACCOUNT": actor,
    }
    return env


def test_env_extra_repo_owner_and_account_actor():
    env = _env_from_execute_inner(actor="jason7602")
    assert env["REPO_FULL_NAME"] == "grape-dev/grape"
    assert env["REPO_OWNER"] == "grape-dev"
    assert env["ACCOUNT"] == "jason7602"
    assert env["REPO_NAME"] == "grape"
    assert env["ACCOUNT"] != env["REPO_OWNER"]


def test_env_extra_owner_from_gitcode_prefix():
    from src.kernel.repo_key import split_owner_repo
    repository = "gitcode:org/www"
    owner, rn = split_owner_repo(repository)
    env = {
        "REPO_FULL_NAME": "org/www",
        "REPO_OWNER": owner,
        "REPO_NAME": rn,
        "ACCOUNT": "someone",
    }
    assert env["REPO_OWNER"] == "org"
    assert env["REPO_NAME"] == "www"
    assert env["ACCOUNT"] == "someone"


def test_direct_branch_env_parts():
    repository = "Jason7602/hello-x"
    exec_account = "Jason7602/hello-x"
    env = {
        "REPO_FULL_NAME": repository,
        "REPO_OWNER": (exec_account or repository).split("/", 1)[0],
        "REPO_NAME": (exec_account or repository).rsplit("/", 1)[-1],
        "ACCOUNT": "dev_act",
    }
    assert env["REPO_OWNER"] == "Jason7602"
    assert env["REPO_NAME"] == "hello-x"
    assert env["ACCOUNT"] == "dev_act"
    assert env["REPO_NAME"] == "hello-x"


def _direct_env(exec_account, repository, actor="dev_act"):
    from src.kernel.repo_key import split_owner_repo
    _repo_owner, _repo_name = split_owner_repo(exec_account)
    return {
        "REPO_FULL_NAME": repository,
        "REPO_OWNER": _repo_owner,
        "REPO_NAME": _repo_name,
        "ACCOUNT": actor or exec_account or "",
    }


def test_direct_branch_env_parts_prefixed_account_red():
    exec_account = "gitcode:Jason7602/hello-x"
    naive_owner = (exec_account).split("/", 1)[0]
    assert naive_owner != "Jason7602"
    assert naive_owner == "gitcode:Jason7602"


def test_direct_branch_env_parts_prefixed_account():
    env = _direct_env(exec_account="gitcode:Jason7602/hello-x",
                      repository="Jason7602/hello-x")
    assert env["REPO_OWNER"] == "Jason7602"
    assert env["REPO_NAME"] == "hello-x"
    assert env["ACCOUNT"] == "dev_act"


def test_direct_branch_env_parts_unprefixed_account():
    env = _direct_env(exec_account="Jason7602/hello-x",
                      repository="Jason7602/hello-x")
    assert env["REPO_OWNER"] == "Jason7602"
    assert env["REPO_NAME"] == "hello-x"


def test_direct_branch_env_parts_owner_repo_no_prefix():
    from src.kernel.repo_key import split_owner_repo
    assert split_owner_repo("Jason7602/hello-x") == ("Jason7602", "hello-x")
    again = split_owner_repo("Jason7602/hello-x")
    assert again == ("Jason7602", "hello-x")
