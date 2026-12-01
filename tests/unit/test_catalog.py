from __future__ import annotations

from pathlib import Path

from file_analyzer.core.models import Status, ValidationResult
from file_analyzer.core.store.catalog import Catalog


def test_roundtrip_and_invalidation(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db") as cat:
        cat.store_hashes([("/x", 10, 111, "p1", None)])
        cat.store_hashes([("/x", 10, 111, None, "f1")])
        cat.store_validations([("/x", 10, 111, ValidationResult(Status.OK, "image", "fine", 7))])
        c = cat.lookup(["/x", "/missing"])["/x"]
        assert (c.partial_hash, c.full_hash) == ("p1", "f1")
        assert c.validation == ValidationResult(Status.OK, "image", "fine", 7)
        assert c.matches(10, 111) and not c.matches(10, 112)

        # File changed: stale hashes and validation must not survive.
        cat.store_hashes([("/x", 10, 222, "p2", None)])
        c = cat.lookup(["/x"])["/x"]
        assert (c.partial_hash, c.full_hash, c.validation) == ("p2", None, None)


def test_lookup_many_paths(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db") as cat:
        rows = [(f"/f{i}", i, i, f"h{i}", None) for i in range(3000)]
        cat.store_hashes(rows)
        found = cat.lookup(f"/f{i}" for i in range(3000))
        assert len(found) == 3000 and cat.count() == 3000
        cat.forget(["/f1"])
        assert cat.count() == 2999
