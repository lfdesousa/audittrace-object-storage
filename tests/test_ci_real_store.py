"""The CI test job gives the real-store tests of ``staged_put`` their store.

The store is RustFS (MinIO is for the laptop only), pinned by digest; it is a public
image, so the job needs no registry login, and its credentials are made in the job.
Upgrades are deliberate: a new digest in a reviewed commit.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
PINNED = (
    "rustfs/rustfs:1.0.6@sha256:"
    "ee717072290bec9b11abfc0365f8310b00df1cd9b3639943edae47bdef05044a"
)


def _workflow() -> dict[str, Any]:
    workflow: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text())
    return workflow


def _steps() -> tuple[int, dict[str, Any], int]:
    """(index of the store step, the store step, index of the pytest step)."""
    steps = _workflow()["jobs"]["test"]["steps"]
    (store,) = [i for i, s in enumerate(steps) if "docker run" in s.get("run", "")]
    (tests,) = [i for i, s in enumerate(steps) if "pytest tests/" in s.get("run", "")]
    return store, steps[store], tests


def test_the_store_is_the_pinned_rustfs_and_starts_before_the_tests() -> None:
    store, step, tests = _steps()
    assert store < tests
    assert step["env"] == {"STORE_IMAGE": PINNED}
    assert '"$STORE_IMAGE"' in step["run"]
    assert "minio/minio" not in WORKFLOW.read_text()
    assert "audittrace-minio" not in WORKFLOW.read_text()


def test_the_workflow_reads_no_registry_and_holds_no_secret() -> None:
    assert _workflow()["permissions"] == {"contents": "read"}
    assert "permissions" not in _workflow()["jobs"]["test"]
    text = WORKFLOW.read_text()
    assert "docker login" not in text
    assert "secrets." not in text


def test_the_store_credentials_are_made_in_the_job() -> None:
    _, step, _ = _steps()
    run = step["run"]
    assert 'RUSTFS_ACCESS_KEY="ci$(openssl rand -hex 8)"' in run
    assert 'RUSTFS_SECRET_KEY="$(openssl rand -hex 24)"' in run
    for name in ("ENDPOINT", "USER", "PASSWORD"):
        assert f"STAGED_PUT_TEST_{name}=" in run
