"""Dependency-lock guard: nothing installs unlocked, and the locks match pyproject.

Two permanent guards:

1. Every ``pip install`` in a GitHub workflow or ``scripts/``
   is either hash-locked (``--require-hashes -r requirements/<x>.lock``) or a
   ``--no-deps`` install of the project itself. Any other form (an unlocked range, ``-e
   ".[dev]"``, an unpinned tool) is a failure. Every workflow that sets up
   Python must install through ``scripts/install-locked.sh``.
2. ``requirements/*.lock`` is not stale: the set of directly-required packages
   recorded in each lock equals the set declared in ``pyproject.toml`` ; every pin satisfies its specifier and
   carries at least one hash.

Falsifiability: each checker is exercised on mutated text below (the "neuter"
tests), so removing a guard turns a test red. The checkers also assert they
scanned a non-zero number of items, so an emptied scan cannot pass silently.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
LOCKS = {
    "runtime": ROOT / "requirements" / "runtime.lock",
    "dev": ROOT / "requirements" / "dev.lock",
}
INSTALL_SCRIPT = ROOT / "scripts" / "install-locked.sh"

_PIP_INSTALL = re.compile(
    r"""(?:\bpipx?\b(?:\s+-\S+)*|"?\$\{?PIP\}?"?)\s+install\b""",
)
_LOCK_ARG = re.compile(r"-r\s+\S*requirements/\S*\.lock")
_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+?)(?:\s+\\)?$")
_VIA_PROJECT = "audittrace-object-storage"


def _logical_lines(text: str) -> list[str]:
    """Join backslash continuations and drop comment lines."""
    joined = re.sub(r"\\\n\s*", " ", text)
    return [
        ln.strip()
        for ln in joined.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]


def _install_commands(text: str) -> list[str]:
    return [ln for ln in _logical_lines(text) if _PIP_INSTALL.search(ln)]


def _is_locked(cmd: str) -> bool:
    """A pip install is acceptable only if hash-locked or a --no-deps single requirement."""
    if "--require-hashes" in cmd and _LOCK_ARG.search(cmd):
        return True
    return "--no-deps" in cmd and not re.search(r"\s-[rc]\s", cmd)


def _workflow_run_text(path: Path) -> str:
    doc = yaml.safe_load(path.read_text())
    runs = [
        step["run"]
        for job in (doc.get("jobs") or {}).values()
        for step in job.get("steps", [])
        if isinstance(step.get("run"), str)
    ]
    return "\n".join(runs)


def unlocked_installs(text: str) -> list[str]:
    return [cmd for cmd in _install_commands(text) if not _is_locked(cmd)]


# ── lock parsing ───────────────────────────────────────────────────────


def parse_lock(text: str) -> dict[str, dict[str, object]]:
    """Return {canonical name: {version, hashes, via}} for a uv-compiled lock."""
    out: dict[str, dict[str, object]] = {}
    current: dict[str, object] | None = None
    in_via = False
    for raw in text.splitlines():
        line = raw.rstrip()
        match = _PIN.match(line)
        if match and not line.startswith((" ", "#")):
            current = {"version": match.group(2), "hashes": 0, "via": []}
            out[canonicalize_name(match.group(1))] = current
            in_via = False
        elif current is not None and "--hash=sha256:" in line:
            current["hashes"] = int(current["hashes"]) + 1  # type: ignore[call-overload]
        elif current is not None and line.strip().startswith("# via"):
            in_via = True
            rest = line.strip()[len("# via") :].strip()
            if rest:
                current["via"].append(rest)  # type: ignore[attr-defined]
        elif current is not None and in_via and line.strip().startswith("#"):
            current["via"].append(line.strip().lstrip("# ").strip())  # type: ignore[attr-defined]
    return out


def direct_names(lock: dict[str, dict[str, object]]) -> set[str]:
    return {
        name
        for name, meta in lock.items()
        if any(
            v.startswith((_VIA_PROJECT, "-r requirements/"))
            for v in meta["via"]  # type: ignore[attr-defined]
        )
    }


def declared(pyproject: dict[str, object], extra: str | None) -> list[Requirement]:
    project = pyproject["project"]
    assert isinstance(project, dict)
    specs = list(project["dependencies"])
    if extra:
        specs += project["optional-dependencies"][extra]
    return [Requirement(s) for s in specs]


def staleness_problems(
    lock_text: str, requirements: list[Requirement], label: str
) -> list[str]:
    """Problems that mean the lock no longer matches what pyproject declares."""
    lock = parse_lock(lock_text)
    problems: list[str] = []
    want = {canonicalize_name(r.name) for r in requirements}
    have = direct_names(lock)
    if want != have:
        problems.append(
            f"{label}: declared-not-locked={sorted(want - have)} locked-not-declared={sorted(have - want)}"
        )
    for req in requirements:
        meta = lock.get(canonicalize_name(req.name))
        if meta is None:
            continue
        if not req.specifier.contains(Version(str(meta["version"])), prereleases=True):
            problems.append(
                f"{label}: {req.name}=={meta['version']} violates {req.specifier}"
            )
    problems += [
        f"{label}: {n} has no hash" for n, m in lock.items() if not m["hashes"]
    ]
    if not lock:
        problems.append(f"{label}: lock parsed to zero packages")
    return problems


# ── guard 1: install paths ─────────────────────────────────────────────


def test_scan_is_not_vacuous() -> None:
    assert len(WORKFLOWS) >= 1, WORKFLOWS
    assert INSTALL_SCRIPT.is_file()
    assert _install_commands(INSTALL_SCRIPT.read_text()), (
        "install script has no pip install"
    )


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_has_no_unlocked_install(path: Path) -> None:
    assert unlocked_installs(_workflow_run_text(path)) == []


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_with_python_installs_via_locked_script(path: Path) -> None:
    text = path.read_text()
    if "actions/setup-python" in text:
        assert "scripts/install-locked.sh" in _workflow_run_text(path), path.name
    for kind in re.findall(
        r"install-locked\.sh\s+\S+\s+(\w+)", _workflow_run_text(path)
    ):
        assert kind in LOCKS, f"{path.name}: unknown lock kind {kind}"


def test_ci_install_steps_cover_every_python_job() -> None:
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    jobs = [
        name
        for name, job in doc["jobs"].items()
        if any("setup-python" in str(s.get("uses", "")) for s in job["steps"])
    ]
    assert len(jobs) >= 1
    for name in jobs:
        runs = "\n".join(s.get("run", "") for s in doc["jobs"][name]["steps"])
        assert "install-locked.sh pip dev" in runs, name


def test_install_script_installs_are_locked() -> None:
    assert unlocked_installs(INSTALL_SCRIPT.read_text()) == []
    script = INSTALL_SCRIPT.read_text()
    assert "--require-hashes" in script
    assert re.search(r"--require-hashes -r \"requirements/", script)


# ── guard 2: lock vs pyproject ─────────────────────────────────────────


def test_locks_match_pyproject() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert (
        staleness_problems(
            LOCKS["runtime"].read_text(), declared(pyproject, None), "runtime"
        )
        == []
    )
    assert (
        staleness_problems(LOCKS["dev"].read_text(), declared(pyproject, "dev"), "dev")
        == []
    )


# ── neuters: the guards must fail on the broken shape ──────────────────


@pytest.mark.parametrize(
    "bad",
    [
        'pip install -e ".[dev]"',
        "python -m pip install --upgrade pip",
        "pip install pika==1.3.2 minio==7.2.10",
        "pip install --require-hashes pytest",
        "pip install --no-deps -r requirements.txt",
        "pip install -r requirements/dev.lock",
        '"$PIP" install -e ".[dev]"',
        "run: |\n  pip install \\\n    foo",
    ],
)
def test_neuter_unlocked_install_forms_are_detected(bad: str) -> None:
    assert unlocked_installs(bad) != []


@pytest.mark.parametrize(
    "good",
    [
        "pip install --require-hashes -r requirements/dev.lock",
        '"$PIP" install --require-hashes -r "requirements/${KIND}.lock"',
        "pip install --no-deps -e .",
        '/opt/venv/bin/pip install --no-deps "pkg @ git+https://example.org/p.git@'
        + "a" * 40
        + '"',
    ],
)
def test_neuter_locked_forms_are_accepted(good: str) -> None:
    assert unlocked_installs(good) == []


def _lock_text() -> str:
    return LOCKS["dev"].read_text()


def _dev_reqs() -> list[Requirement]:
    return declared(tomllib.loads((ROOT / "pyproject.toml").read_text()), "dev")


def test_neuter_added_dependency_makes_lock_stale() -> None:
    reqs = [*_dev_reqs(), Requirement("somenewpkg>=1.0")]
    assert any("somenewpkg" in p for p in staleness_problems(_lock_text(), reqs, "dev"))


def test_neuter_removed_dependency_makes_lock_stale() -> None:
    reqs = _dev_reqs()[1:]
    assert staleness_problems(_lock_text(), reqs, "dev") != []


def test_neuter_version_outside_specifier_is_detected() -> None:
    reqs = [Requirement("pytest-mock>=99")] + [
        r for r in _dev_reqs() if canonicalize_name(r.name) != "pytest-mock"
    ]
    assert any("violates" in p for p in staleness_problems(_lock_text(), reqs, "dev"))


def test_neuter_stripped_hashes_are_detected() -> None:
    stripped = re.sub(r"\n\s+--hash=sha256:\S+( \\)?", "", _lock_text(), count=0)
    assert any("no hash" in p for p in staleness_problems(stripped, _dev_reqs(), "dev"))


def test_neuter_empty_lock_is_detected() -> None:
    assert any("zero packages" in p for p in staleness_problems("", [], "dev"))
