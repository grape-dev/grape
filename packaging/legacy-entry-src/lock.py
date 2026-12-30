import sys

from src.kernel import lock as _lock

sys.modules[__name__] = _lock
