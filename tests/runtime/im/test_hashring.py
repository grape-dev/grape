from src.domains.runtime.im.engine.hashring import build_ring, owner, owners


def test_owner_empty_ring_returns_empty():
    assert owner([], "app1") == ""


def test_owner_is_stable_and_total():
    ring = build_ring(["r1", "r2"], vnodes=50)
    apps = [f"app_{i}" for i in range(200)]
    o = owners(ring, apps)
    assert set(o.values()) == {"r1", "r2"}
    assert owners(ring, apps) == o


def test_ring_scale_moves_only_neighbors():
    apps = [f"app_{i}" for i in range(500)]
    before = owners(build_ring(["r1", "r2"]), apps)
    after = owners(build_ring(["r1", "r2", "r3"]), apps)
    moved = sum(1 for a in apps if before[a] != after[a])
    assert moved / len(apps) < 0.6


def test_ring_only_owner_acquires_predicate():
    ring = build_ring(["r1", "r2"])
    app = "app_zhong"
    tried = {}
    for replica in ("r1", "r2"):
        tried[replica] = (owner(ring, app) == replica)
    assert sum(tried.values()) == 1
