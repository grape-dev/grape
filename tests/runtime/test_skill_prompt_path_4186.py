import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.domains.runtime.engine.agent import (
    _normalize_prompt_skill_path,
    _resolve_prompt_skill_root,
    _prompt_referenced_skill_roots,
)


def _build_prompt(skill_dir: str, skill_name: str) -> str:
    return (
        f"## Skill: {skill_name}\n"
        f"Skill file: {skill_dir}/{skill_name}/SKILL.md\n"
        f"Skill content location: DEVOPS_SKILLS_DIR environment variable points to the "
        f"same directory as {skill_dir}; layout: {skill_name}/SKILL.md (main) plus "
        f"{skill_name}/references/ files under the same directory.\n"
        f"**MANDATORY**: Read this SKILL.md with the read tool and strictly follow its "
        f"instructions (do not skip reading or guess from the name).\n"
    )


def _mk_skill(root: str, skill_name: str) -> str:
    d = os.path.join(root, skill_name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write(f"---\nname: {skill_name}\n---\nbody\n")
    return d


class TestPromptSkillPathNormalization(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sk4186-")
        self.base = self._tmp.name
        self.issue_ws = os.path.join(self.base, "issues", "263", "issue")
        self.sre_ws = os.path.join(self.base, "issues", "263", "sre")
        os.makedirs(self.issue_ws, exist_ok=True)
        os.makedirs(self.sre_ws, exist_ok=True)
        self.skill = "issue-cli"
        self.env = {}

    def tearDown(self):
        self._tmp.cleanup()

    def test_route_name_differs_from_agent_type(self):
        _mk_skill(os.path.join(self.sre_ws, ".skills"), self.skill)
        self.env["DEVOPS_SKILLS_DIR"] = os.path.join(self.sre_ws, ".skills")
        stale_dir = os.path.join(self.issue_ws, ".skills")
        prompt = _build_prompt(stale_dir, self.skill)

        out = _normalize_prompt_skill_path(
            {"skill": self.skill}, self.env, prompt,
            os.path.join(self.sre_ws, ".skills"))

        auth = os.path.join(self.sre_ws, ".skills")
        self.assertIn(f"Skill file: {auth}/{self.skill}/SKILL.md", out)
        self.assertIn(f"same directory as {auth}", out)
        self.assertNotIn(stale_dir, out)
        self.assertIn("(aligned)", out)
        self.assertTrue(os.path.isfile(os.path.join(auth, self.skill, "SKILL.md")))

    def test_devops_skills_dir_takes_priority(self):
        cwd_skills = _mk_skill(os.path.join(self.sre_ws, ".skills"), self.skill)
        env_skills_root = os.path.join(self.base, "envskills")
        _mk_skill(env_skills_root, self.skill)
        self.env["DEVOPS_SKILLS_DIR"] = env_skills_root

        auth = _resolve_prompt_skill_root(
            self.env, os.path.join(self.sre_ws, ".skills"), self.skill)
        self.assertEqual(auth, env_skills_root)
        out = _normalize_prompt_skill_path(
            {"skill": self.skill}, self.env,
            _build_prompt(os.path.dirname(cwd_skills), self.skill),
            os.path.join(self.sre_ws, ".skills"))
        self.assertNotIn("(aligned)", out)
        self.assertNotIn("(degraded)", out)

    def test_degraded_when_no_readable_skill(self):
        self.env["DEVOPS_SKILLS_DIR"] = os.path.join(self.sre_ws, ".skills")
        stale_dir = os.path.join(self.issue_ws, ".skills")
        prompt = _build_prompt(stale_dir, self.skill)

        out = _normalize_prompt_skill_path(
            {"skill": self.skill}, self.env, prompt,
            os.path.join(self.sre_ws, ".skills"))
        self.assertIn("(degraded)", out)
        self.assertIn("grape skills detail", out)
        self.assertIn(os.path.join(self.sre_ws, ".skills"), out)

    def test_degraded_without_devops_env(self):
        prompt = _build_prompt(os.path.join(self.issue_ws, ".skills"), self.skill)
        out = _normalize_prompt_skill_path(
            {"skill": self.skill}, {}, prompt,
            os.path.join(self.sre_ws, ".skills"))
        self.assertIn("(degraded)", out)
        self.assertIn("grape skills detail", out)

    def test_same_source_path_idempotent(self):
        skills = os.path.join(self.sre_ws, ".skills")
        _mk_skill(skills, self.skill)
        self.env["DEVOPS_SKILLS_DIR"] = skills
        prompt = _build_prompt(skills, self.skill)
        out = _normalize_prompt_skill_path({"skill": self.skill}, self.env, prompt, skills)
        self.assertEqual(out, prompt)

    def test_fallback_checker_skill_name_used(self):
        skills = os.path.join(self.sre_ws, ".skills")
        _mk_skill(skills, "issue-checker")
        self.env["DEVOPS_SKILLS_DIR"] = skills
        prompt = _build_prompt(skills, self.skill)
        out = _normalize_prompt_skill_path(
            {"skill": self.skill,
             "skill_fallback": {"skill_name": "issue-checker", "skill_id": 7}},
            self.env, prompt, skills)
        self.assertIn(f"Skill file: {skills}/issue-checker/SKILL.md", out)
        self.assertIn(f"same directory as {skills}", out)
        self.assertNotIn(f"{self.skill}/SKILL.md", out)
        self.assertNotIn("(degraded)", out)
        self.assertTrue(os.path.isfile(os.path.join(skills, "issue-checker", "SKILL.md")))

    def test_fallback_single_notice_outlet(self):
        skills = os.path.join(self.sre_ws, ".skills")
        _mk_skill(skills, "issue-checker")
        self.env["DEVOPS_SKILLS_DIR"] = skills
        prompt = _build_prompt(skills, self.skill)
        prompt += (f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skills} "
                   f"(fallback): skill 'issue-cli' not found; materialized official "
                   f"checker 'issue-checker'.")
        out = _normalize_prompt_skill_path(
            {"skill": self.skill,
             "skill_fallback": {"skill_name": "issue-checker", "skill_id": 7}},
            self.env, prompt, skills)
        self.assertEqual(out.count("[Skill Materialization Notice]"), 1)
        self.assertNotIn("(aligned)", out)

    def test_same_dir_replace_respects_boundary(self):
        skills = os.path.join(self.sre_ws, ".skills")
        _mk_skill(skills, self.skill)
        self.env["DEVOPS_SKILLS_DIR"] = skills
        stale = os.path.join(self.issue_ws, ".skills")
        prefix_trap = stale + "2"
        _mk_skill(prefix_trap, self.skill)
        prompt = (
            f"Skill file: {stale}/{self.skill}/SKILL.md\n"
            f"same directory as {stale}; layout: {self.skill}/SKILL.md\n"
            f"other ref: same directory as {prefix_trap} stays\n")
        out = _normalize_prompt_skill_path(
            {"skill": self.skill}, self.env, prompt, skills)
        self.assertIn(f"same directory as {skills};", out)
        self.assertIn(f"same directory as {prefix_trap} stays", out)

    def test_normalize_exception_appends_degraded(self):

        class _Boom:
            def get(self, *_a, **_k):
                raise RuntimeError("boom")

        prompt = _build_prompt(os.path.join(self.issue_ws, ".skills"), self.skill)
        out = _normalize_prompt_skill_path(
            _Boom(), self.env, prompt, os.path.join(self.sre_ws, ".skills"))
        self.assertIn("(degraded)", out)
        self.assertIn("grape skills detail", out)

    def test_no_skill_or_empty_prompt_noop(self):
        self.assertEqual(_normalize_prompt_skill_path({}, self.env, "", "/x"), "")
        self.assertEqual(
            _normalize_prompt_skill_path({"skill": ""}, self.env, "p", "/x"), "p")

    def test_referenced_roots_extraction(self):
        prompt = (
            "Skill file: /a/.skills/issue-cli/SKILL.md\n"
            "same directory as /a/.skills; layout: issue-cli/SKILL.md\n"
            "Skill file: /b/.skills/other/SKILL.md\n")
        roots = _prompt_referenced_skill_roots(prompt)
        self.assertIn("/a/.skills", roots)
        self.assertIn("/b/.skills", roots)


if __name__ == "__main__":
    unittest.main()
