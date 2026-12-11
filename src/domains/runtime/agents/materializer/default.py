
import logging

log = logging.getLogger(__name__)


class DefaultMaterializer:

    def __init__(self, sink, env: dict, progress=None, client=None, tid: str = "", log_tag: str = ""):
        from .skill import SkillMaterializer
        from .knowledge import KnowledgeMaterializer

        self._skill = SkillMaterializer(sink, env, progress, log_tag)
        self._knowledge = KnowledgeMaterializer(sink, client, tid, progress, log_tag)
        self._log_tag = log_tag

    async def materialize(self, task: dict, prompt: str) -> str:
        from .skill import SkillMaterializeError

        try:
            prompt = await self._skill.materialize(task, prompt)
        except SkillMaterializeError:
            raise

        try:
            prompt = await self._knowledge.materialize(task, prompt)
        except Exception as e:
            log.warning(f"{self._log_tag}knowledge materialize failed (best-effort, continuing): {e}")

        return prompt
