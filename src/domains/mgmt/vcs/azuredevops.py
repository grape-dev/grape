
import urllib.parse as _up

from src.kernel.config import log

from .base import GenericVcsProvider, _require_card


_API_VERSION = "7.1"

# Service Hooks 的 publisher/consumer 是 ADO 的固定四元组，与"哪个事件"无关；
# 拉不起来通常是因为 repository 参数没给 id（ADO 只认 GUID，不认仓库名）。
_HOOK_PUBLISHER = "tfs"
_HOOK_CONSUMER_ID = "webHooks"
_HOOK_CONSUMER_ACTION = "httpRequest"

# 托管一路要订阅的事件。ADO 用 publisherId=tfs + eventType 逐条建订阅（一个订阅一个
# 事件类型，没有 GitHub 那种 events 数组），所以这里是"要建几条"的清单。
_HOOK_EVENT_TYPES = (
    "git.push",
    "git.pullrequest.created",
    "git.pullrequest.updated",
    "ms.vss-code.git.pullrequestcomment.created",
)

# Service Hooks 的 Basic 用户名由我们随手填：平台上只校验"密码"这一栏，
# 但 ADO 的 UI/校验要求两栏都不能空。
_HOOK_BASIC_USERNAME = "grape"


class AzureDevOpsProvider(GenericVcsProvider):
    """Azure DevOps 方言（REST 7.1）。

    与 GitHub 族的差别集中在三处，全部由平台卡声明后落到这里：
    - 路径是 ``{org}/{project}/_apis/git/repositories/{repo}``：org 在卡上的 api_base 里，
      project 是 repo_key 的 owner 段（``azuredevops:<project>/<repo>``）；
    - 鉴权是 HTTP Basic + PAT（``api_auth=basic_pat``），用户名位必须留空；
    - webhook 走 Service Hooks 订阅（``webhook_create_form=azure_devops_service_hooks``），
      不签名、只支持 Basic 口令（``webhook_verify=basic_auth``）。

    刻意不做的事：ADO 没有"仓库协作者"概念（权限是项目级 ACL/组）也没有 bot 账号，
    所以协作者相关方法一律返回失败/空，由 mgmt 侧的方言白名单先行拦下并报错。
    """

    def __init__(self, card=None):
        super().__init__(card or _require_card("azuredevops"))

    @property
    def _org(self) -> str:
        from urllib.parse import urlsplit

        return urlsplit(str(self._card.api_base or "")).path.strip("/").split("/")[0]

    def _repo_path(self, owner: str, repo: str) -> str:
        # owner = project；仓库名要 URL 编码（ADO 允许空格等字符）
        return (f"/{_up.quote(owner, safe='')}/_apis/git/repositories/"
                f"{_up.quote(repo, safe='')}?api-version={_API_VERSION}")

    def verify_token_with_headers(self, token: str) -> "tuple[dict, dict]":
        info, headers = self._http_with_headers(
            "GET", f"/_apis/connectionData?api-version={_API_VERSION}", token)
        if not isinstance(info, dict) or not info:
            raise RuntimeError("Azure DevOps token verify: empty connectionData")
        user = info.get("authenticatedUser") if isinstance(
            info.get("authenticatedUser"), dict) else {}
        props = user.get("properties") if isinstance(user.get("properties"), dict) else {}
        account = props.get("Account") if isinstance(props.get("Account"), dict) else {}
        login = (str(account.get("$value") or "") or str(user.get("providerDisplayName") or "")
                 or str(account.get("value") or ""))
        if not login:
            raise RuntimeError(
                "Azure DevOps token verify: connectionData 里没有 authenticatedUser"
                "（PAT 无效或已过期）")
        return {"login": login, "name": str(user.get("providerDisplayName") or login),
                "id": str(user.get("id") or ""), "descriptor": str(user.get("descriptor") or "")}, headers

    def get_user_login(self, token: str) -> str:
        return str(self.verify_token(token).get("login", ""))

    def fetch_repos_with_role(self, api_token) -> "list[dict]":
        """组织内全部可读仓库（ADO 的列表接口一次给全组织，不分页）。"""
        payload = self._http("GET", f"/_apis/git/repositories?api-version={_API_VERSION}",
                             api_token)
        rows = payload.get("value") if isinstance(payload, dict) else payload
        out = []
        for r in rows if isinstance(rows, list) else []:
            if not isinstance(r, dict):
                continue
            name = str(r.get("name") or "")
            proj = r.get("project") if isinstance(r.get("project"), dict) else {}
            project = str(proj.get("name") or "")
            if not name or not project:
                continue
            out.append({
                "full_name": f"{project}/{name}",
                "owner": project,
                "name": name,
                # ADO 的仓库列表不带"我在这个仓库是什么角色"（权限是项目级 ACL），
                # 用 PAT 能不能看到这个仓库就是唯一可用信号：真正的写权限在调用上游时暴露。
                "is_admin": True,
                "html_url": str(r.get("webUrl") or r.get("remoteUrl") or ""),
                "created_at": "",
                "repo_id": str(r.get("id") or ""),
            })
        return out

    def list_create_spaces(self, api_token: str) -> "list[dict]":
        try:
            payload = self._http("GET", f"/_apis/projects?api-version={_API_VERSION}", api_token)
        except Exception as e:
            log.warning(f"azuredevops list_create_spaces failed: {e}")
            return []
        rows = payload.get("value") if isinstance(payload, dict) else payload
        out = []
        for p in rows if isinstance(rows, list) else []:
            if isinstance(p, dict) and p.get("name"):
                out.append({"path": str(p["name"]), "name": str(p["name"]), "kind": "project"})
        return out

    def resolve_namespace(self, api_token: str, owner: str) -> "dict | None":
        if not owner:
            return None
        try:
            project = self._http(
                "GET", f"/_apis/projects/{_up.quote(owner, safe='')}?api-version={_API_VERSION}",
                api_token)
        except Exception as e:
            log.warning(f"azuredevops resolve_namespace failed ({owner}): {e}")
            return None
        if not isinstance(project, dict) or not project.get("id"):
            return None
        return {"id": str(project.get("id")), "path": str(project.get("name") or owner)}

    def create_repo(self, api_token, name, description="", private=False,
                    owner="", path="", auto_init: bool = False,
                    default_branch: str = "") -> dict:
        if not owner:
            return {"error": "Azure DevOps 建仓必须指定项目（owner=项目名）"}
        body = {"name": name}
        try:
            info = self._http(
                "POST", f"/{_up.quote(owner, safe='')}/_apis/git/repositories"
                        f"?api-version={_API_VERSION}", api_token, body)
        except Exception as e:
            return {"error": f"上游拒绝建仓: {e}"}
        return self.normalize_created_repo(info or {})

    def normalize_created_repo(self, raw: dict) -> dict:
        from src.kernel.vcs.repo_ref import normalize_repo_payload

        if not isinstance(raw, dict):
            return {"error": "上游返回空仓库信息"}
        _proj = raw.get("project") if isinstance(raw.get("project"), dict) else {}
        _project = str(_proj.get("name") or "")
        _name = str(raw.get("name") or "")
        _norm = normalize_repo_payload(self.provider_name, raw, "azuredevops")
        if not _norm.get("full_name") and _project and _name:
            _norm["full_name"] = f"{_project}/{_name}"
        _norm.setdefault("owner", _project)
        _norm.setdefault("name", _name)
        if not _norm.get("html_url"):
            _norm["html_url"] = str(raw.get("webUrl") or raw.get("remoteUrl") or "")
        if raw.get("id"):
            _norm["repo_id"] = str(raw.get("id"))
        return _norm

    def _repo_id(self, api_token, owner: str, repo: str) -> str:
        info = self._http("GET", self._repo_path(owner, repo), api_token)
        return str((info or {}).get("id") or "") if isinstance(info, dict) else ""

    def _subscriptions(self, api_token) -> "list[dict]":
        payload = self._http("GET", f"/_apis/hooks/subscriptions?api-version={_API_VERSION}",
                             api_token)
        rows = payload.get("value") if isinstance(payload, dict) else payload
        return [h for h in rows if isinstance(h, dict)] if isinstance(rows, list) else []

    def find_existing_webhook(self, api_token, owner, repo, webhook_url):
        if not webhook_url:
            return None
        repo_id = self._repo_id(api_token, owner, repo)
        for hook in self._subscriptions(api_token):
            consumer = hook.get("consumerInputs") if isinstance(
                hook.get("consumerInputs"), dict) else {}
            publisher = hook.get("publisherInputs") if isinstance(
                hook.get("publisherInputs"), dict) else {}
            if str(consumer.get("url") or "").strip() != webhook_url:
                continue
            if repo_id and str(publisher.get("repository") or "") not in ("", repo_id):
                continue
            try:
                return int(hook.get("id") or 0)
            except (TypeError, ValueError):
                continue
        return None

    def setup_webhook(self, api_token, owner, repo, webhook_url, webhook_secret=""):
        repo_id = self._repo_id(api_token, owner, repo)
        if not repo_id:
            raise RuntimeError(f"Azure DevOps 建钩子前取不到仓库 id: {owner}/{repo}")
        consumer_inputs = {"url": webhook_url}
        if webhook_secret:
            consumer_inputs["basicAuthUsername"] = _HOOK_BASIC_USERNAME
            consumer_inputs["basicAuthPassword"] = webhook_secret
        created = 0
        created_ids: list[int] = []
        try:
            for event_type in _HOOK_EVENT_TYPES:
                body = {
                    "publisherId": _HOOK_PUBLISHER,
                    "eventType": event_type,
                    "consumerId": _HOOK_CONSUMER_ID,
                    "consumerActionId": _HOOK_CONSUMER_ACTION,
                    "publisherInputs": {"repository": repo_id},
                    "consumerInputs": dict(consumer_inputs),
                }
                resp = self._http("POST", f"/_apis/hooks/subscriptions?api-version={_API_VERSION}",
                                  api_token, body)
                _id = int((resp or {}).get("id") or 0) if isinstance(resp, dict) else 0
                if not _id:
                    raise RuntimeError(
                        f"Azure DevOps 建订阅 {event_type} 未返回 id: {str(resp)[:200]}")
                created_ids.append(_id)
                created = _id
        except Exception:
            for _id in created_ids:
                try:
                    self.remove_webhook(api_token, owner, repo, _id)
                except Exception as _re:
                    log.warning(f"azuredevops setup_webhook 回滚订阅 {_id} 失败: {_re}")
            raise
        # 返回最后一条订阅 id：ADO 一次建多条（一个事件类型一条），
        # 托管侧只需要一个可回滚的句柄；重名订阅由 find_existing_webhook 先行去重。
        return created

    def remove_webhook(self, api_token, owner, repo, hook_id):
        try:
            self._http("DELETE",
                       f"/_apis/hooks/subscriptions/{int(hook_id)}?api-version={_API_VERSION}",
                       api_token)
            return True
        except Exception as e:
            log.warning(f"azuredevops remove_webhook failed {owner}/{repo} hook={hook_id}: {e}")
            return False

    def add_collaborator(self, api_token, owner, repo, username, permission="maintainer"):
        log.warning("azuredevops: 不支持仓库级协作者（权限在项目级 ACL），add_collaborator 已忽略")
        return False

    def remove_collaborator(self, api_token, owner, repo, username):
        log.warning("azuredevops: 不支持仓库级协作者（权限在项目级 ACL），remove_collaborator 已忽略")
        return False

    def list_collaborators(self, api_token, owner, repo):
        return []

    def get_collaborator_permission(self, api_token, owner, repo, username):
        return None
