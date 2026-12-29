import inspect


def test_mine_endpoint_accepts_paging():
    from src.domains.runtime.routes import issues as rt

    sig = inspect.signature(rt.my_issues)
    assert "per_page" in sig.parameters, "my_issues 缺 per_page"
    assert "page" in sig.parameters, "my_issues 缺 page"


def test_mine_paging_metadata_in_response():
    from src.domains.runtime.routes import issues as rt

    src = inspect.getsource(rt.my_issues)
    assert '"has_more"' in src, "分页模式未回传 has_more"
    assert '"total"' in src, "分页模式未回传 total"


def test_frontend_mine_branch_is_paged():
    from pathlib import Path

    vue = Path("src/api/frontend/app/src/views/IssuesView.vue").read_text(
        encoding="utf-8")
    assert "'/issues/mine?status=&repo_key='" in vue
    assert "'&mode=time&per_page='" in vue, "mine 分支未带 per_page"
    assert "const usePaging = true" in vue, "usePaging 未对 mine 启用（全量拉取 → 4MB/3.6s）"
    assert "const repoAll = viewMode.value === 'repo_all' && !!repo" in vue, (
        "URL 分支未按 viewMode 区分（mine 会被打到仓库列表接口）")


def test_mine_supports_multi_status_filter():
    from src.domains.runtime.routes import issues as rt

    sig = inspect.signature(rt.my_issues)
    assert "statuses" in sig.parameters, "my_issues 缺多状态 statuses"
    src = inspect.getsource(rt.my_issues)
    assert "status IN (" in src, "多状态未下推为 IN 子句"


def test_frontend_mine_pushes_status_filter():
    from pathlib import Path

    vue = Path("src/api/frontend/app/src/views/IssuesView.vue").read_text(
        encoding="utf-8")
    assert "mineStatuses" in vue, "mine 分支未把状态过滤下推服务端"
    assert "'&statuses=' + encodeURIComponent(mineStatuses)" in vue
    assert "if (repoOf()) resetAndLoad()" in vue, (
        "toggleFilterStatus 仍只对 repo_all 重拉 → mine 分页后其余状态列显示为空")


def test_board_lazy_columns_cover_both_views():
    from pathlib import Path

    vue = Path("src/api/frontend/app/src/views/IssuesView.vue").read_text(
        encoding="utf-8")
    assert "taskView.value === 'board' && !!repoOf()" in vue, (
        "boardPagedView 仍只对 repo_all 生效 → mine 看板没有列级懒加载")
    assert "'/issues/mine?status=&repo_key='" in vue
    assert "const SERVER_PAGE = 20" in vue


def test_board_first_render_is_progressive():
    from pathlib import Path

    vue = Path("src/api/frontend/app/src/views/IssuesView.vue").read_text(
        encoding="utf-8")
    assert "round.progressive = !tasks.value.length" in vue, (
        "回合创建时未标记首屏渐进 → 无法区分首屏/刷新")
    assert "if (round.progressive && items.length)" in vue, (
        "整刷回合没有首屏例外 → 最慢的列阻塞整个看板渲染（且首列之后到达的列仍被阻塞）")


def test_board_scroll_advances_cursor_page():
    from pathlib import Path

    vue = Path("src/api/frontend/app/src/views/IssuesView.vue").read_text(
        encoding="utf-8")
    assert "if (!merge || round) cur.page = page + 1" in vue, (
        "游标推进漏了 round 分支 → 渐进首刷后滚到底永远重拉 page=1，列内翻页失效")


def test_board_round_must_be_shallow_ref():
    from pathlib import Path

    vue = Path("src/api/frontend/app/src/views/IssuesView.vue").read_text(
        encoding="utf-8")
    assert "const boardRound = shallowRef(null)" in vue, (
        "boardRound 仍用 ref() → #2649 粘合层身份比较恒 false → 看板列翻页死锁")
    assert "shallowRef" in vue.split("from 'vue'")[0], (
        "import 未引入 shallowRef（M2：此前是恒真断言，无守卫力）")


def test_board_foot_loadmore_is_clickable():
    from pathlib import Path

    vue = Path("src/api/frontend/app/src/views/IssuesView.vue").read_text(
        encoding="utf-8")
    assert 'class="isk-loadmore-btn"' in vue, "列底加载更多缺点击处理器"
    assert '@click="boardFetch(BOARD_CURSOR_OF_COL[col.k])"' in vue
    assert ":title=\"t('load_more')\"" in vue, (
        "title 写成 mustache 插值 → 编译为字面量 '{{ t(...) }}'")
    assert "title=\"{{ t('load_more') }}\"" not in vue


def test_create_task_precheck_keeps_explicit_semantics():
    from pathlib import Path

    src = Path("src/domains/runtime/issues_center.py").read_text(encoding="utf-8")
    assert "_scene_is_explicit = bool(_scene_for_precheck)" in src, (
        "explicit 语义被删 → 回落场景(仓库 dev_scene/内置 default)从告警放行变 400 拦单，"
        "用户无修复入口")
    assert "explicit=_scene_is_explicit" in src


def test_routes_keep_attach_and_repo_list_caches():
    from pathlib import Path

    src = Path("src/domains/runtime/routes/issues.py").read_text(encoding="utf-8")
    assert "_ATTACH_CACHE" in src, "附件批量缓存被删 → 看板 6 并发各自 OBS 枚举 3.2s"
    assert "_cached_repo_list" in src, "列表 TTL 缓存被删 → db_lock 串行叠加顶穿 8s 看门狗"
    assert "@_cached_repo_list(30.0)" in src, "列表缓存 TTL 应对齐看板 30s 轮询"
    assert '_PR_SUB_CACHE_TTL = _env_float("GRAPE_PR_SUB_CACHE_TTL", 30.0)' in src
    assert "_ATTACH_TTL = 30.0" in src


def test_watchdog_survives_board_changes():
    from pathlib import Path

    vue = Path("src/api/frontend/app/src/views/IssuesView.vue").read_text(
        encoding="utf-8")
    assert "function armLoadWatchdog()" in vue, "armLoadWatchdog 被删 → 静默 abort 永久加载态"
    assert "function disarmLoadWatchdog()" in vue
    assert "_silentAbortRetried" in vue


def test_mine_issues_accepts_creators_filter():
    from pathlib import Path

    src = Path("src/domains/runtime/routes/issues.py").read_text(encoding="utf-8")
    assert 'creators: str = Query("", description="按创建人过滤' in src, (
        "my_issues 缺 creators 参数 → 前端 mine 分支的创建人过滤被服务端丢弃")
    assert "_build_creator_filter(creators, clauses, params)" in src
