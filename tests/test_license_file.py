"""WU-P P6 -- the repo ships the licence text it declares.

``pyproject.toml`` declares ``license = {text = "AGPL-3.0"}``; the repository
must carry the matching GNU AGPL v3 text. The pinned digest is the canonical
text (34523 bytes), byte-for-byte; a one-byte change turns this red.
"""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LICENSE = ROOT / "LICENSE"
LICENSE_SHA256 = "8486a10c4393cee1c25392769ddd3b2d6c242d6ec7928e1414efff7dfb2f07ef"
LICENSE_BYTES = 34523


def test_license_file_is_the_canonical_agpl_v3_text() -> None:
    data = LICENSE.read_bytes()
    assert len(data) == LICENSE_BYTES
    assert hashlib.sha256(data).hexdigest() == LICENSE_SHA256
    assert data.lstrip().startswith(b"GNU AFFERO GENERAL PUBLIC LICENSE")


def test_the_declared_licence_matches_the_file() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["license"] == {"text": "AGPL-3.0"}
    assert b"Version 3, 19 November 2007" in LICENSE.read_bytes()
