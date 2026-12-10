from __future__ import annotations

#: 官方技能 → 二级分类 slug 映射（76 条）。
#: 口径：76 = 映射表基数；74 = 生产注册表内 official 基数。差值 2 条
#: （cce-terrapilot / egress-test）为 QA B2 dev-only 补录、生产注册表未发布，
#: 启动时仅聚合告警不阻断盖章（去留需产品决策，另单跟踪，不在此删条目）。
#: 归属口径 = 用户逐条拍板的《官方技能分类清单》（2026-11-22）：组织仓库 AI 分析
#: → 测试与质量；分布：工程29 / AI应用14 / 基础设施10 / 内容商品7 / grape平台6 /
#: 运维观测4 / 个人生活3 / 安全1 / 测试质量2。
#: 单一真源在本模块（tests/api/test_skill_category_cutover.py 直接 import 断言，
#: 不再从 db_setup.py 正则提取）。
OFFICIAL_SKILL_L2_MAP = [
    ("_template", "it-rd-ai-app"),
    ("ai-blog-generation", "ops-content-goods"),
    ("auto-review-pr", "it-rd-engineering"),
    ("blog-issue", "ops-content-goods"),
    ("blog-manager", "ops-content-goods"),
    ("blog-publish", "ops-content-goods"),
    ("blog-vod", "ops-content-goods"),
    ("build-debug", "it-rd-engineering"),
    ("cce-terrapilot", "it-rd-infra"),
    ("changelog-gen", "it-rd-ops-observability"),
    ("chat", "it-rd-grape-platform"),
    ("chat-cli", "it-rd-engineering"),
    ("cloud-deploy", "it-rd-infra"),
    ("coding-cli", "it-rd-engineering"),
    ("coding-mattpocock", "it-rd-engineering"),
    ("common-skill-creator", "it-rd-ai-app"),
    ("common-skill-tester", "it-rd-ai-app"),
    ("deploy-cli", "it-rd-infra"),
    ("deploy-guard", "it-rd-security-compliance"),
    ("devbridge-deploy", "it-rd-infra"),
    ("domain-coding", "it-rd-engineering"),
    ("domain-deploy", "it-rd-infra"),
    ("domain-issue", "it-rd-ai-app"),
    ("domain-qa", "it-rd-ai-app"),
    ("domain-vod", "it-rd-ai-app"),
    ("egress-test", "it-rd-test-quality"),
    ("event-dialogue", "it-rd-engineering"),
    ("grape-skill-generator", "it-rd-grape-platform"),
    ("grape-skill-issue", "it-rd-grape-platform"),
    ("grape-skill-uploader", "it-rd-grape-platform"),
    ("grape-skill-validator", "it-rd-grape-platform"),
    ("grape-vod-cli", "it-rd-engineering"),
    ("huawei-cloud", "it-rd-ai-app"),
    ("huawei-cloud-devbridge-deploy", "it-rd-infra"),
    ("iac-coding", "it-rd-infra"),
    ("iac-issue", "it-rd-engineering"),
    ("iac-qa", "it-rd-infra"),
    ("iac-sre", "it-rd-infra"),
    ("iac-vod", "it-rd-infra"),
    ("im-notify", "it-rd-grape-platform"),
    ("impact-analysis", "it-rd-engineering"),
    ("implementation", "it-rd-engineering"),
    ("incident-triage", "it-rd-ops-observability"),
    ("issue", "it-rd-engineering"),
    ("issue-advance", "it-rd-engineering"),
    ("issue-cli", "it-rd-engineering"),
    ("issue-mattpocock", "it-rd-engineering"),
    ("issue-multitask", "it-rd-engineering"),
    ("narrated-explainer-video", "other-personal-life"),
    ("nine-grid-storyboard", "other-personal-life"),
    ("novel-to-manga", "other-personal-life"),
    ("org-repo-analyzer", "it-rd-test-quality"),
    ("os-disk-list", "it-rd-ops-observability"),
    ("plugin-creator", "it-rd-engineering"),
    ("plugin-publish", "it-rd-engineering"),
    ("plugin-tester", "it-rd-engineering"),
    ("pr", "it-rd-engineering"),
    ("qa", "it-rd-engineering"),
    ("qa-cli", "it-rd-engineering"),
    ("qa-mattpocock", "it-rd-engineering"),
    ("qwen-image-generation", "ops-content-goods"),
    ("repo-onboarding", "it-rd-engineering"),
    ("rest-api-skill-creator", "it-rd-ai-app"),
    ("rest-api-skill-tester", "it-rd-ai-app"),
    ("runtime-install", "it-rd-ops-observability"),
    ("skill-creator", "it-rd-ai-app"),
    ("skill-issue", "it-rd-ai-app"),
    ("skill-pr", "it-rd-ai-app"),
    ("skill-publish", "it-rd-ai-app"),
    ("skill-tester", "it-rd-ai-app"),
    ("vod", "it-rd-engineering"),
    ("vod-advance", "it-rd-engineering"),
    ("vod-cli", "it-rd-engineering"),
    ("vod-mattpocock", "it-rd-engineering"),
    ("vod-strict", "it-rd-engineering"),
    ("wan-video-generation", "ops-content-goods"),
]

#: 挂靠分布钉子（用户拍板口径；tests 断言用，勿随手改）。
EXPECTED_DISTRIBUTION = {
    "it-rd-engineering": 29,
    "it-rd-ai-app": 14,
    "it-rd-infra": 10,
    "ops-content-goods": 7,
    "it-rd-grape-platform": 6,
    "it-rd-ops-observability": 4,
    "other-personal-life": 3,
    "it-rd-security-compliance": 1,
    "it-rd-test-quality": 2,
}


def _resolve_ids() -> tuple[dict, dict]:
    from src.kernel.category import (
        CATEGORY_DICT_SEED,
        category_dict_seed_id,
    )

    id_by_slug: dict = {}
    l1_of_l2: dict = {}
    for idx, row in enumerate(CATEGORY_DICT_SEED):
        id_by_slug[row[3]] = category_dict_seed_id(CATEGORY_DICT_SEED, idx)
        if int(row[1]) == 2:
            l1_of_l2[row[3]] = id_by_slug.get(row[0], 0)
    missing = sorted({slug for _, slug in OFFICIAL_SKILL_L2_MAP} - set(id_by_slug))
    if missing:
        raise RuntimeError(
            f"202611230002 挂靠失败：种子字典缺二级 slug {missing}"
            "——先核对 kernel CATEGORY_DICT_SEED 再重试")
    return id_by_slug, l1_of_l2


def cutover_official_skills(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    map_names = {name for name, _ in OFFICIAL_SKILL_L2_MAP}
    with db_lock:
        c = conn.cursor()
        db_official = {
            r[0] for r in c.execute(
                "SELECT skill_name FROM skill WHERE scope='official'").fetchall()
        }
    if not db_official:
        raise RuntimeError(
            "202611230002 官方技能尚未入库（skill sync 未跑或远程为空）："
            "不做任何写操作、不盖章，等 sync 拉到技能后下次启动重试")

    # 库内有、映射表无 = 真漏配：任何写之前 raise，拒绝部分挂靠盖章（拦截力不降级）。
    unmapped = sorted(db_official - map_names)
    if unmapped:
        raise RuntimeError(
            f"202611230002 库内 official 技能未被映射表覆盖（{len(unmapped)} 条："
            f"{unmapped}）——skill 名单与映射表已漂移，不做任何写操作、不盖章，"
            "请把缺失技能补进 OFFICIAL_SKILL_L2_MAP 后重试（幂等）")

    # 映射表有、库内无 = 死条目残留：聚合为 1 条 WARNING 后跳过，不阻断盖章。
    residual = sorted(map_names - db_official)
    if residual:
        log.warning(
            f"202611230002 映射表残留 {len(residual)} 条 official 条目未入库"
            f"（跳过、不阻断盖章，去留待产品决策）：{residual}")

    id_by_slug, l1_of_l2 = _resolve_ids()
    mapped = 0
    with db_lock:
        c = conn.cursor()
        for skill_name, l2_slug in OFFICIAL_SKILL_L2_MAP:
            if skill_name not in db_official:
                continue
            # QA B1（PR #1955 原子回归）：MySQL 下值未变的 UPDATE rowcount=0（sqlite
            # 为 1），用 rowcount 判「命中」会在二次运行时把全部挂靠行误判成未命中
            # → 永久 raise 不盖章。改为「先读终值、不等才写、命中=行存在且终值正确」，
            # 两种方言幂等语义一致。
            row = c.execute(
                "SELECT cat_l1_id, cat_l2_id FROM skill WHERE skill_name=? AND scope='official'",
                (skill_name,)).fetchone()
            if row is None:
                continue
            want = (int(l1_of_l2.get(l2_slug, 0)), int(id_by_slug[l2_slug]))
            if (int(row[0] or 0), int(row[1] or 0)) != want:
                c.execute(
                    "UPDATE skill SET cat_l1_id=?, cat_l2_id=? "
                    "WHERE skill_name=? AND scope='official'",
                    (want[0], want[1], skill_name))
            mapped += 1
        # 老 category_id 清零与上游 202611210003 幂等重申（存量库可能已清）。
        c.execute("UPDATE skill SET category_id=0 WHERE category_id<>0")
        conn.commit()
    log.info(
        f"202611230002 官方技能挂靠完成：{mapped}/{len(db_official)}"
        f"（映射表 {len(map_names)} 条，残留 {len(residual)} 条未入库）")


def verify_official_skill_cutover(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    unmapped = c.execute(
        "SELECT skill_name FROM skill WHERE scope='official' AND cat_l1_id=0"
    ).fetchall()
    stale = int(c.execute(
        "SELECT COUNT(*) FROM skill WHERE category_id<>0").fetchone()[0] or 0)
    problems: list = []
    if unmapped:
        problems.append(f"官方技能仍有 {len(unmapped)} 个 cat_l1_id=0: "
                        f"{[r[0] for r in unmapped][:5]}…")
    if stale:
        problems.append(f"仍有 {stale} 行 skill.category_id<>0（老分类未清零）")
    if problems:
        raise RuntimeError(
            "202611230002 post_check 未收敛: " + "; ".join(problems))
    log.info("202611230002 post_check 通过：官方技能全挂靠、老 category_id 清零")


MIGRATION = {
    "version": "202611230002",
    "name": "skill-category-cutover-official-map",
    "kind": "backfill",
    "fn": cutover_official_skills,
    "domains": ("runtime",),
    "post_check": verify_official_skill_cutover,
}
