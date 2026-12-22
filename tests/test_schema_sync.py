"""Test synchronization of database schema files across repository locations."""

import hashlib
import os
from pathlib import Path

CANONICAL_SCHEMA_SHA256 = "f5d10d21f18ff276efd7be657817c7c662cbb41d043956a6574a1cba4b66ec2e"


def test_schema_files_identical_hash():
    runner_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    runner_schema = os.path.join(runner_dir, "schema.sql")
    core_schema = os.path.join(runner_dir, "fmr_core", "schema.sql")

    # In standalone runner checkout, Runner and Core schema must always be present and identical
    assert os.path.exists(runner_schema), f"Missing Runner schema at {runner_schema}"
    assert os.path.exists(core_schema), f"Missing Core schema at {core_schema}"

    def get_hash(path: str) -> str:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()

    runner_hash = get_hash(runner_schema)
    core_hash = get_hash(core_schema)
    assert runner_hash == core_hash, "findmyrom-runner schema and fmr_core schema must be identical!"
    initial, separator, rest = Path(runner_schema).read_bytes().partition(b"\nCREATE TABLE IF NOT EXISTS catalog_outbox (")
    outbox = separator[1:] + rest
    assert hashlib.sha256(initial).hexdigest() == CANONICAL_SCHEMA_SHA256
    assert hashlib.sha256(outbox).hexdigest() == "c07a2d1d6d1a4db75996fa87b3b721e4bf4558451fa58456d5109ae9533ff865"

    # Cross-repo check with Web migration (when Web repository is co-located)
    parent_dir = os.path.dirname(runner_dir)
    web_schema = os.path.join(parent_dir, "findmyrom-web", "migrations", "0001_initial_schema.sql")

    if os.path.exists(web_schema):
        assert Path(web_schema).read_bytes() == initial
        assert Path(web_schema).with_name("0014_catalog_outbox.sql").read_bytes() == outbox
