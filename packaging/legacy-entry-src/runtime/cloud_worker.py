
CANONICAL_MODULE = "src.domains.runtime.engine.cloud_worker"

if __name__ == "__main__":
    import runpy

    runpy.run_module(CANONICAL_MODULE, run_name="__main__")
else:
    def __getattr__(name):
        import importlib

        return getattr(importlib.import_module(CANONICAL_MODULE), name)
