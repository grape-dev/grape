import os
import sys
import inspect

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.mgmt.routes.scenes import EXPERIENCE_TEMPLATE_CREATE_TIMEOUT
from src.domains.mgmt.routes import scenes as scenes_routes


class TestExperienceTimeoutGate:
    def test_timeout_constant_value(self):
        assert EXPERIENCE_TEMPLATE_CREATE_TIMEOUT == 45

    def test_timeout_constant_not_regressed_to_30(self):
        assert EXPERIENCE_TEMPLATE_CREATE_TIMEOUT != 30

    def test_route_uses_named_constant(self):
        src = inspect.getsource(scenes_routes.experience_market_scene)
        assert "EXPERIENCE_TEMPLATE_CREATE_TIMEOUT" in src
        assert "timeout=30" not in src.replace("timeout=EXPERIENCE_TEMPLATE_CREATE_TIMEOUT", "")

    def test_timeout_below_outer_limits(self):
        assert EXPERIENCE_TEMPLATE_CREATE_TIMEOUT < 300
