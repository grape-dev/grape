CREATE TABLE backup_das_token_20261023 AS
  SELECT * FROM devops_agent_session WHERE repo_gitcode_token != '' OR repo_github_token != '';
UPDATE devops_agent_session d
SET d.repo_gitcode_token = ''
WHERE d.repo_gitcode_token != ''
  AND (
    d.repo_gitcode_token = (SELECT value FROM meta WHERE `key`='global_bot_gitcode_token')
    OR d.repo_gitcode_token IN (SELECT bot_gitcode_token FROM managed_repos WHERE bot_gitcode_token != '')
  );
UPDATE devops_agent_session d
SET d.repo_github_token = ''
WHERE d.repo_github_token != ''
  AND (
    d.repo_github_token = (SELECT value FROM meta WHERE `key`='global_bot_gitcode_token')
    OR d.repo_github_token IN (SELECT bot_gitcode_token FROM managed_repos WHERE bot_gitcode_token != '')
  );
SELECT repo_key, agent_type, repo_gitcode_token != '' AS has_gc, repo_github_token != '' AS has_gh
FROM devops_agent_session
WHERE repo_gitcode_token != '' OR repo_github_token != '';
