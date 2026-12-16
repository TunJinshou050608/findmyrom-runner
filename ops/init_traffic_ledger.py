"""Create a first-time empty ledger offline. Never resets or replaces an existing file."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from fmr_core.traffic import TRAFFIC_SCHEMA
from ops.traffic_report import LEDGER, inspect


def initialize(directory: Path) -> str:
    report = inspect("preflight", directory)
    if report["errors"] != ["ledger_missing_or_symlink"]:
        raise ValueError("Require a prepared directory, complete budgets and no existing ledger")
    for key in ("FMR_STAGING_V4_DIR", "FMR_PIPELINE_STATE_DIR", "FMR_TG_STATE_DIR"):
        if os.getenv(key) and os.path.lexists(Path(os.environ[key]) / LEDGER):
            raise ValueError("Existing ledger in another state directory")
    path = directory / LEDGER
    if any(os.path.lexists(str(path)+suffix) for suffix in ("", "-journal", "-wal", "-shm")):
        raise FileExistsError("Existing ledger or sidecar")
    # Publish a fully committed database on the same filesystem, with no overwrite
    # even if another operator was preparing the same ledger concurrently.
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        candidate = Path(temp) / LEDGER
        candidate.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(candidate)) as db:
            db.execute(TRAFFIC_SCHEMA)
            db.commit()
        os.link(candidate, path)
    result = inspect("preflight", directory)
    if result["errors"]:
        raise ValueError("New ledger failed preflight; inspect in place")
    return result["configuration_fingerprint"]


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps({"configuration_fingerprint": initialize(args.ledger_dir)}))
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(2, f"Ledger initialization refused ({type(exc).__name__}). Check preflight and existing files.\n")
