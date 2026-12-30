"""The CI test job gives the real-store tests of ``staged_put`` their store.

The store is our private MinIO mirror, pinned by digest; its credentials are made in
the job, so the workflow holds none.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
MIRROR = re.compile(
    r"^ghcr\.io/lfdesousa/audittrace-minio:[\w.-]+@sha256:[0-9a-f]{64}$"
)


def _test_job() -> dict[str, Any]:
    job: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test"]
    return job


def _steps() -> tuple[int, dict[str, Any], int]:
    """(index of the store step, the store step, index of the pytest step)."""
    steps = _test_job()["steps"]
    (store,) = [i for i, s in enumerate(steps) if "docker run" in s.get("run", "")]
    (tests,) = [i for i, s in enumerate(steps) if "pytest tests/" in s.get("run", "")]
    return store, steps[store], tests


def test_the_store_is_the_mirror_pinned_by_digest_and_starts_before_the_tests() -> None:
    store, step, tests = _steps()
    assert store < tests
    assert MIRROR.match(step["env"]["STORE_IMAGE"])
    assert '"$STORE_IMAGE" server /data' in step["run"]


def test_the_job_may_read_the_private_package_and_only_read() -> None:
    assert _test_job()["permissions"] == {"contents": "read", "packages": "read"}


def test_the_store_credentials_are_made_in_the_job() -> None:
    _, step, _ = _steps()
    run = step["run"]
    assert 'MINIO_ROOT_USER="ci$(openssl rand -hex 8)"' in run
    assert 'MINIO_ROOT_PASSWORD="$(openssl rand -hex 24)"' in run
    for name in ("ENDPOINT", "USER", "PASSWORD"):
        assert f"STAGED_PUT_TEST_{name}=" in run
    assert step["env"]["REGISTRY_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
