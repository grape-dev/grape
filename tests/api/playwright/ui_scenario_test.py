import sys, os, time
from src.domains.mgmt.auth import grape_account_db
import pytest, requests

pytestmark = pytest.mark.e2e_ui

BASE = "http://203.0.113.2"
TOKEN = None
TEST_REPO = "Jason7602/grape"


class TestFirstLoginNoRepos:

    @pytest.fixture(scope="module")
    def browser(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            yield b

    def _setup(self):
        import paramiko, hashlib
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        c.connect('203.0.113.2', 22, 'root', 'YOUR_SSH_PASSWORD', timeout=10)
        c.exec_command("python3 -c \"import sqlite3;db=sqlite3.connect('/opt/grape/data/sessions.db');"
                       "db.execute('DELETE FROM managed_repos WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'');db.commit();print('OK')\"", timeout=5)
        pw = hashlib.sha256(b"testpass123").hexdigest()
        c.exec_command(f'python3 -c "import sqlite3,hashlib;db=sqlite3.connect(\\\"/opt/grape/data/sessions.db\\\");'
                       f'db.execute(\\\"UPDATE user_accounts SET password_hash=?,password=? WHERE username=?\\\",'
                       f"(\\\"{pw}\\\",\\\"testpass123\\\",\\\"Jason7602\\\"));db.commit();print(\\\"OK\\\")\"", timeout=5)
        c.close()
        r = requests.post(f"{BASE}/api/auth/login",
            json={"username": "Jason7602", "password": "testpass123"}, timeout=10)
        assert r.status_code == 200, f"Jason7602 login failed: {r.text[:100]}"
        return r.json()["token"]

    def test_first_login_shows_repo_selection(self, browser):
        token = self._setup()
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        logs, errors = [], []
        page.on("console", lambda msg: logs.append(f"[{msg.type}] {msg.text[:200]}"))
        page.on("pageerror", lambda e: errors.append(str(e)))
        
        context.add_init_script(f"""
        localStorage.setItem('token', '{token}');
        localStorage.setItem('app_cache_ver', '3');
        localStorage.removeItem('currentRepo');
        """)
        page.goto(BASE)
        page.wait_for_load_state("networkidle")
        time.sleep(3)

        on_selection = page.locator("text=选择你要加入的").is_visible()
        on_dashboard = page.locator("#pageTitle:has-text('Dashboard')").is_visible()
        repo_cards = page.locator(".rc").count()

        for l in logs:
            if any(k in l for k in ["init", "loadRepos", "error"]):
                print(f"  LOG: {l}")
        for e in errors:
            print(f"  ERR: {e}")

        assert on_selection, f"Expected selection page, got dash={on_dashboard} repo_cards={repo_cards}"
        assert not on_dashboard, "Should NOT be on Dashboard"
        assert repo_cards > 0, f"No repo cards rendered"
        assert len(errors) == 0, f"JS errors: {errors}"

        btn = page.locator(".bt:has-text('+ Join')").first
        if btn.is_visible():
            btn.click()
            time.sleep(3)
            assert page.locator("#pageTitle:has-text('Dashboard')").is_visible(), "Dashboard after join"
            print("  -> Dashboard after join: OK")

        page.close()

    def test_selection_page_only_shows_joinable_repos(self, browser):
        token = self._setup()
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        context.add_init_script(f"""
        localStorage.setItem('token', '{token}');
        localStorage.setItem('app_cache_ver', '3');
        localStorage.removeItem('currentRepo');
        """)
        page.goto(BASE)
        page.wait_for_load_state("networkidle")
        time.sleep(3)

        cards = page.locator(".rc")
        count = cards.count()
        print(f"  Repo cards: {count}")

        for i in range(1, count):
            card_text = cards.nth(i).inner_text()
            has_host_btn = "加入并托管" in card_text
            has_join_btn = "加入" in card_text and "加入并托管" not in card_text
            has_joined = "已加入" in card_text or "已托管" in card_text
            assert has_host_btn or has_join_btn or has_joined, \
                f"Card {i} has no valid action button: {card_text[:60]}"

        for i in range(1, count):
            role_tag = cards.nth(i).locator(".tg-d")
            if role_tag.is_visible() and "Member" in role_tag.inner_text():
                card_text = cards.nth(i).inner_text()
                assert "加入" in card_text or "已加入" in card_text, \
                    f"Member card {i} has no join option: {card_text[:60]}"

        page.close()

    def test_join_host_and_dashboard(self, browser):
        token = self._setup()
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        logs, errors = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        context.add_init_script(f"""
        localStorage.setItem('token', '{token}');
        localStorage.setItem('app_cache_ver', '3');
        localStorage.removeItem('currentRepo');
        """)
        page.goto(BASE)
        page.wait_for_load_state("networkidle")
        time.sleep(2)

        host_btn = page.locator("button:has-text('加入并托管')").first
        if host_btn.is_visible():
            host_name = page.locator(".rc").nth(1).locator(".rn").inner_text()
            print(f"  Hosting: {host_name}")
            host_btn.click()
            time.sleep(4)

            toast = page.locator("text=加入并托管成功")
            assert toast.is_visible() or page.locator("#pageTitle:has-text('Dashboard')").is_visible(), \
                "No success toast or Dashboard after host"

            assert page.locator("#pageTitle").inner_text() == "Dashboard", \
                f"Title should be Dashboard, got: {page.locator('#pageTitle').inner_text()}"

            assert len(errors) == 0, f"JS errors after host: {errors}"
            print("  [OK] Host success, Dashboard loaded")
        else:
            print("  [SKIP] No host button found (no Admin/Maintainer repos)")

        page.close()

    def test_host_permission_rejects_non_owner(self, browser):
        import paramiko, hashlib
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        c.connect('203.0.113.2', 22, 'root', 'YOUR_SSH_PASSWORD', timeout=10)
        c.exec_command("python3 -c \"import sqlite3;db=sqlite3.connect('/opt/grape/data/sessions.db');"
                       "db.execute('DELETE FROM managed_repos WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'');db.commit();print('OK')\"", timeout=5)
        pw = hashlib.sha256(b"testpass123").hexdigest()
        c.exec_command(f'python3 -c "import sqlite3,hashlib;db=sqlite3.connect(\\\"/opt/grape/data/sessions.db\\\");'
                       f'db.execute(\\\"UPDATE user_accounts SET password_hash=?,password=? WHERE username=?\\\",'
                       f"(\\\"{pw}\\\",\\\"testpass123\\\",\\\"Jason7602\\\"));db.commit();print(\\\"OK\\\")\"", timeout=5)
        c.close()

        from src.domains.mgmt.user import db as user_db
        uid = grape_account_db.create_grape_account("normal_user", email=None, password="test123")
        if not uid:
            uid = grape_account_db.get_grape_account_by_username("normal_user")
        r = requests.post(f"{BASE}/api/auth/login",
            json={"username": "normal_user", "password": "test123"}, timeout=10)
        if r.status_code != 200:
            print("  [SKIP] Cannot login as normal_user")
            return
        normal_token = r.json()["token"]

        r = requests.post(f"{BASE}/api/repos/host",
            json={"full_name": "Jason7602/grape"},
            headers={"Authorization": f"Bearer {normal_token}"}, timeout=15)
        print(f"  Host by non-admin: {r.status_code} {r.json().get('detail',{}).get('message','')[:80]}")
        assert r.status_code == 403, f"Expected 403, got {r.status_code}: {r.text[:100]}"
        assert "权限不够" in r.json()["detail"]["message"]
        print("  [OK] Non-admin correctly rejected with 403")

        if uid:
            grape_account_db.soft_delete_account(uid["id"])

@pytest.fixture(scope="session", autouse=True)
def _backup_and_restore_managed_repos():
    import os as _os
    if _os.environ.get("DEVOPS_UI_TEST") != "1":
        raise RuntimeError(
            "Refusing to run destructive UI scenario tests against production DB. "
            "Set DEVOPS_UI_TEST=1 to explicitly allow.")
    import paramiko
    backup_sql = ("python3 -c \"import sqlite3;db=sqlite3.connect('/opt/grape/data/sessions.db');"
                  "db.execute('DROP TABLE IF EXISTS managed_repos_backup');"
                  "db.execute('CREATE TABLE managed_repos_backup AS SELECT * FROM managed_repos');"
                  "n=db.execute('SELECT COUNT(*) FROM managed_repos_backup').fetchone()[0];"
                  "assert n>0, 'managed_repos empty before destructive test, aborting';"
                  "db.commit();print('BACKED UP', n)\"")
    restore_sql = ("python3 -c \"import sqlite3;db=sqlite3.connect('/opt/grape/data/sessions.db');"
                   "db.execute('DELETE FROM managed_repos WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'');"
                   "db.execute('INSERT INTO managed_repos SELECT * FROM managed_repos_backup');"
                   "db.commit();print('RESTORED', db.execute('SELECT COUNT(*) FROM managed_repos').fetchone()[0])\"")
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect('203.0.113.2', 22, 'root', 'YOUR_SSH_PASSWORD', timeout=10)
    _stdin, _stdout, _stderr = c.exec_command(backup_sql, timeout=5)
    print("BACKUP:", _stdout.read().decode().strip(), _stderr.read().decode().strip())
    c.close()
    yield
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect('203.0.113.2', 22, 'root', 'YOUR_SSH_PASSWORD', timeout=10)
    _stdin, _stdout, _stderr = c.exec_command(restore_sql, timeout=5)
    print("RESTORE:", _stdout.read().decode().strip(), _stderr.read().decode().strip())
    c.close()


@pytest.fixture(scope="session", autouse=True)
def setup():
    global TOKEN
    r = requests.post(f"{BASE}/api/auth/login",
        json={"username": "test", "password": "test123"}, timeout=10)
    if r.status_code != 200:
        raise RuntimeError(f"Login failed: {r.text[:100]}")
    TOKEN = r.json()["token"]

@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b

@pytest.fixture
def page(browser):
    p = browser.new_page(viewport={"width": 1440, "height": 900})
    yield p

def _login(page):
    page.add_init_script(f"""
    localStorage.setItem('token','{TOKEN}');
    localStorage.setItem('app_cache_ver','2');
    localStorage.setItem('currentRepo', JSON.stringify({{fullName:'{TEST_REPO}',owner:'Jason7602',name:'devops-bot'}}));
    """)
    page.goto(BASE)
    page.wait_for_load_state('networkidle')
    time.sleep(2)

def _nav(page, view, param=None):
    if param is not None:
        page.evaluate(f"app.nav('{view}',{param})")
    else:
        page.evaluate(f"app.nav('{view}')")
    time.sleep(1.5)


class TestScenario1FirstLogin:
    def test_s1_login_page(self, page):
        page.goto(BASE)
        page.wait_for_load_state('networkidle')
        assert page.locator('#gitBtn').is_visible()
        assert page.locator('.lbox h1').inner_text() == "Agentic DevOps"
        page.locator('#loginLinks a').first.click()
        time.sleep(0.5)
        assert page.locator('#gitBtn').is_hidden()
        assert page.locator('#loginUser').is_visible()

    def test_s1_join_and_dashboard(self, page):
        _login(page)
        assert page.locator('#pageTitle').inner_text() == "Dashboard", "Should reach Dashboard"
        assert page.locator('#sidebar').is_visible(), "Sidebar visible"


class TestScenario2Dashboard:
    def test_s2_dashboard(self, page):
        _login(page)
        _nav(page, 'dash')
        assert page.locator('#pageTitle').inner_text() == "Dashboard"
        page.wait_for_selector('.af .nd', timeout=15000)
        assert page.locator('.af .nd').count() == 5, "5 agent cards"


class TestScenario3Pipeline:
    def test_s3_pipeline(self, page):
        _login(page)
        _nav(page, 'pipe')
        assert page.locator('#pageTitle').inner_text() == "Pipeline"
        page.wait_for_selector('.af .nd', timeout=15000)
        assert page.locator('.af .nd').count() == 5, "5 agent cards"
        rows = page.locator('.pipe-row')
        if rows.count() > 1:
            rows.nth(1).click()
            time.sleep(0.5)
            assert 'sel' in (rows.nth(1).get_attribute('class') or '')


class TestScenario4Agents:
    @pytest.mark.parametrize("agent_id,name", [
        ("vod","VOD Agent"),("issue","Issue Agent"),("coding","Coding Agent"),
        ("qa","QA Agent"),("sre","SRE Agent")])
    def test_s4_agent(self, page, agent_id, name):
        _login(page)
        _nav(page, agent_id)
        assert page.locator('#pageTitle').inner_text() == name
        cfg = page.locator('button:has-text("Configure")')
        assert cfg.is_visible()
        cfg.click()
        time.sleep(0.3)
        assert page.locator('#agentCfgPanel').is_visible()
        assert page.locator('#agentCfgPanel select').count() >= 1


class TestScenario5EventDetail:
    def test_s5_event(self, page):
        _login(page)
        _nav(page, 'vod')
        ev = page.locator('.ai')
        if ev.count() > 0:
            ev.first.click()
            time.sleep(1)
            assert page.locator('#pageTitle').inner_text() == "Event Detail"
            assert page.locator('button:has-text("返回")').is_visible()


class TestScenario6Chat:
    def test_s6_chat(self, page):
        _login(page)
        _nav(page, 'chat')
        assert page.locator('#pageTitle').inner_text() == "Chat Agent"
        assert page.locator('.chat-side .agc').count() == 5


class TestScenario7Settings:
    def test_s7_settings(self, page):
        _login(page)
        _nav(page, 'settings', "'credentials'")
        assert page.locator('#pageTitle').inner_text() == "General Settings"
        assert page.locator('.stabs a').count() == 3


class TestScenario9Skills:
    def test_s9_skills(self, page):
        _login(page)
        _nav(page, 'skills')
        assert page.locator('#pageTitle').inner_text() == "DevOps Skills"


class TestScenario10Backends:
    def test_s10_runtimes(self, page):
        _login(page)
        _nav(page, 'runtimes')
        assert page.locator('#pageTitle').inner_text() == "Agent Runtimes"


class TestScenario11Navigation:
    def test_s11_nav(self, page):
        _login(page)
        checks = [
            ("dash","Dashboard"),("pipe","Pipeline"),("vod","VOD Agent"),
            ("skills","DevOps Skills"),("chat","Chat Agent"),
            ("settings","General Settings"),("runtimes","Agent Runtimes"),
        ]
        for view, expected in checks:
            _nav(page, view)
            assert page.locator('#pageTitle').inner_text() == expected


class TestScenario12DailyWorkflow:
    def test_s12_daily(self, page):
        _login(page)
        _nav(page, 'dash')
        assert page.locator('#pageTitle').inner_text() == "Dashboard"
        for aid in ["vod","issue","coding","qa","sre","chat"]:
            _nav(page, aid)
            assert page.locator('#pageTitle').inner_text() != ""


class TestMobileResponsive:
    def test_mobile(self, page):
        page.set_viewport_size({"width": 375, "height": 812})
        _login(page)
        assert page.locator('#sidebar').is_hidden()
