"""Dependency-lock guard: nothing installs unlocked, and the locks match pyproject.

Two permanent guards:

1. Install paths (``tests/_dep_lock_scan.py``). Every command that can
   install or download a package, in any workflow (``*.yml`` and ``*.yaml``),
   composite action, Makefile, Dockerfile or script, is either hash-locked
   (``--require-hashes -r requirements/<name>.lock`` and nothing else) or a
   ``--no-deps --no-build-isolation`` install of exactly one target: ``.`` or
   ``-e .``. Every other ``-r``/``-c``
   spelling, pip environment setting, installer or build front-end is refused.
2. ``requirements/*.lock`` is not stale: the set of directly-required packages
   recorded in each lock equals the set declared in ``pyproject.toml`` (and
   ``requirements/*.in``); every pin satisfies its specifier and carries at
   least one hash; the build backend named by ``[build-system].requires`` is
   itself locked.

Falsifiability: every form below that must be refused is applied IN MEMORY to
the real tree (``red``), and the baseline is asserted clean first, so a guard
that is removed turns exactly its test red. The filesystem walk is exercised on
a real temporary tree. The scanner asserts it saw a non-zero number of files.
"""

from __future__ import annotations

import functools
import re
import tomllib
from pathlib import Path

import pytest
import yaml
from _dep_lock_scan import decoded_runs, logical_lines, scan_files, violations
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
LOCKS = {
    "build": ROOT / "requirements" / "build.lock",
    "runtime": ROOT / "requirements" / "runtime.lock",
    "dev": ROOT / "requirements" / "dev.lock",
}
LOCK_NAMES = frozenset(p.name for p in (ROOT / "requirements").glob("*.lock"))
INSTALL_SCRIPT = ROOT / "scripts" / "install-locked.sh"
INSTALL_SCRIPT_REL = "scripts/install-locked.sh"
_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+?)(?:\s+\\)?$")
_VIA_PROJECT = "audittrace-object-storage"
_SHA = "a" * 40


def judge(files: dict[str, str]) -> list[str]:
    return violations(files, locks=LOCK_NAMES)


@functools.cache
def real_files() -> dict[str, str]:
    return scan_files(ROOT)


def red(path: str, text: str, *, append: bool = True) -> list[str]:
    """Violations after adding ``text`` to (or creating) ``path`` of the real tree."""
    assert judge(real_files()) == [], (
        "the baseline must be clean for a delta to mean anything"
    )
    files = dict(real_files())
    files[path] = (files.get(path, "") + "\n" + text) if append else text
    return judge(files)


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


def read_in(path: Path) -> list[Requirement]:
    return [
        Requirement(ln)
        for ln in path.read_text().splitlines()
        if ln.strip() and not ln.startswith("#")
    ]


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


# ── guard 1: install paths, on the real tree ───────────────────────────


def test_the_real_tree_has_no_unlocked_install() -> None:
    assert judge(real_files()) == []


def test_the_scan_reaches_every_installing_file() -> None:
    files = real_files()
    assert len(files) >= 5, sorted(files)
    for rel in (
        "Makefile",
        INSTALL_SCRIPT_REL,
        "scripts/lock.sh",
        ".github/workflows/ci.yml",
    ):
        assert rel in files, rel
    judged = sum(1 for text in files.values() for _ in logical_lines(text))
    assert judged > 50, "the scan must have read real content"


# A workflow step whose command is not spelled out in the file's raw text: the
# YAML decodes it to ``echo x && pip install requests`` (reviewer B8, B9, B10).
_YAML_HEAD = "jobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n"
YAML_ESCAPED = _YAML_HEAD + '      - run: "echo x && pip \\x69nstall requests"'
YAML_ESCAPED_UNICODE = (
    _YAML_HEAD + '      - run: "echo x && \\u0070ip install requests"'
)
YAML_FOLDED = (
    _YAML_HEAD + "      - run: >-\n          echo x && pip\n          install requests"
)
YAML_PLAIN = _YAML_HEAD + "      - run: echo x && pip\n          install requests"
_PY_LIST = "subprocess.check_call([sys.executable, '-m', 'pip', 'install', 'requests'])"
_PY_LIST_SPREAD = (
    'subprocess.check_call(\n    [\n        sys.executable,\n        "-m",\n'
    '        "pip",\n        "install",\n        "requests",\n    ]\n)'
)

#: (id, file, text): each must introduce a violation. Reviewer neuters G1-G18.
RED_CASES: list[tuple[str, str, str]] = [
    ("G1-new-yml-workflow", ".github/workflows/zz.yml", "- run: pip install requests"),
    (
        "G2-new-yaml-workflow",
        ".github/workflows/zz.yaml",
        "- run: pip install requests",
    ),
    (
        "G3-composite-action",
        ".github/actions/zz/action.yml",
        "- run: pip install requests",
    ),
    (
        "G3b-action-yaml",
        ".github/actions/zz/action.yaml",
        "- run: pip install requests",
    ),
    ("G4-continuation", "scripts/zz.sh", "pip install \\\n  requests"),
    ("G5-uv-pip", "scripts/zz.sh", "uv pip install requests"),
    ("G6-pip3", "scripts/zz.sh", "pip3 install requests"),
    ("G6b-pip3.12", "scripts/zz.sh", "pip3.12 install requests"),
    ("G6c-python3-m-pip", "scripts/zz.sh", "python3 -m pip install requests"),
    (
        "G6d-python-m-pip-upgrade",
        "scripts/zz.sh",
        "python -m pip install --upgrade pip",
    ),
    ("N7-python-mpip-attached", "scripts/zz.sh", "python -mpip install requests"),
    (
        "N8-python-m-pip-main",
        "scripts/zz.sh",
        "python -m pip.__main__ install requests",
    ),
    ("N7b-python-m-two-spaces", "scripts/zz.sh", "python -m  pip install requests"),
    (
        "N7c-python-mpip-internal",
        "scripts/zz.sh",
        "python -mpip._internal install requests",
    ),
    ("N9-python-cluster-Impip", "scripts/zz.sh", "python -Impip install requests"),
    ("N9b-python-cluster-Esmpip", "scripts/zz.sh", "python -Esmpip install requests"),
    (
        "N10-python-valued-W-mpip",
        "scripts/zz.sh",
        "python -W ignore -mpip install requests",
    ),
    (
        "N10b-python-valued-X-mpip",
        "scripts/zz.sh",
        "python -X utf8 -mpip install requests",
    ),
    ("N11-python-m-single-quoted", "scripts/zz.sh", "python -m 'pip' install requests"),
    (
        "N11b-python-m-double-quoted",
        "scripts/zz.sh",
        'python -m "pip" install requests',
    ),
    (
        "G6e-venv-path-pip",
        "scripts/zz.sh",
        "./.venv/bin/pip install pre-commit || true",
    ),
    ("G6f-absolute-pip", "Dockerfile", "RUN /opt/venv/bin/pip install requests"),
    ("G6g-make-variable", "Makefile", "zz:\n\t$(PIP) install requests"),
    ("G9-no-deps-unpinned", "scripts/zz.sh", "pip install --no-deps requests"),
    (
        "G10-requirement-equals",
        "scripts/zz.sh",
        "pip install --no-deps --requirement=extra.txt .",
    ),
    ("G11-attached-r", "scripts/zz.sh", "pip install --no-deps -rextra.txt ."),
    ("G11b-requirement-space", "scripts/zz.sh", "pip install --requirement extra.txt"),
    ("G11c-clustered-qr", "scripts/zz.sh", "pip install -qr extra.txt"),
    ("G11d-r-space", "scripts/zz.sh", "pip install -r extra.txt"),
    ("G11e-constraint", "scripts/zz.sh", "pip install --no-deps -c cons.txt ."),
    ("G11f-constraint-equals", "scripts/zz.sh", "pip install --constraint=cons.txt ."),
    ("G11g-attached-c", "scripts/zz.sh", "pip install -ccons.txt ."),
    (
        "G12-the-incident-pair-unhashed",
        "scripts/zz.sh",
        "pip install --no-deps pytest==9.2.0 pytest-asyncio==1.5.0",
    ),
    (
        "G13-variable-pip",
        INSTALL_SCRIPT_REL,
        'PIP_BIN="$PIP"; "$PIP_BIN" install requests',
    ),
    ("G13b-braced-variable", "scripts/zz.sh", '"${PIP}" install requests'),
    (
        "G16-PIP_REQUIREMENT",
        "scripts/zz.sh",
        "PIP_REQUIREMENT=extra.txt pip install --no-deps .",
    ),
    ("G16b-PIP_CONSTRAINT", "scripts/zz.sh", "export PIP_CONSTRAINT=cons.txt"),
    (
        "G16c-PIP_INDEX_URL-yaml",
        ".github/workflows/ci.yml",
        "      PIP_INDEX_URL: https://x.invalid/s",
    ),
    (
        "G16d-PIP_EXTRA_INDEX_URL",
        "Dockerfile",
        "ENV PIP_EXTRA_INDEX_URL=https://x.invalid/s",
    ),
    ("G16e-PIP_FIND_LINKS", "scripts/zz.sh", "export PIP_FIND_LINKS=/tmp/w"),
    ("pip-config-file", "scripts/pip.conf", "[global]"),
    (
        "lock-without-require-hashes",
        "scripts/zz.sh",
        "pip install -r requirements/dev.lock",
    ),
    (
        "lock-plus-positional",
        "scripts/zz.sh",
        "pip install --require-hashes -r requirements/dev.lock requests",
    ),
    (
        "hashes-but-not-a-lock",
        "scripts/zz.sh",
        "pip install --require-hashes -r requirements/extra.txt",
    ),
    (
        "hashes-lock-outside-requirements",
        "scripts/zz.sh",
        "pip install --require-hashes -r extra.lock",
    ),
    (
        "hashes-lock-that-does-not-exist",
        "scripts/zz.sh",
        "pip install --require-hashes -r requirements/ghost.lock",
    ),
    (
        "extra-index",
        "scripts/zz.sh",
        "pip install --index-url https://x.invalid/s --require-hashes -r requirements/dev.lock",
    ),
    ("project-without-no-build-isolation", "scripts/zz.sh", "pip install --no-deps ."),
    (
        "editable-without-no-build-isolation",
        "scripts/zz.sh",
        "pip install --no-deps -e .",
    ),
    (
        "extras-target",
        "scripts/zz.sh",
        'pip install --no-deps --no-build-isolation ".[dev]"',
    ),
    (
        "editable-extras",
        "scripts/zz.sh",
        'pip install --no-deps --no-build-isolation -e ".[dev]"',
    ),
    (
        "vcs-on-a-branch",
        "scripts/zz.sh",
        "pip install --no-deps --no-build-isolation "
        '"audittrace-object-storage @ git+https://github.com/lfdesousa/audittrace-object-storage.git@main"',
    ),
    (
        "vcs-other-repo",
        "scripts/zz.sh",
        "pip install --no-deps --no-build-isolation "
        f'"audittrace-object-storage @ git+https://github.com/someone/else.git@{_SHA}"',
    ),
    (
        "two-targets",
        "scripts/zz.sh",
        "pip install --no-deps --no-build-isolation . requests",
    ),
    (
        "target-variable-outside-the-script",
        "scripts/zz.sh",
        'pip install --no-deps --no-build-isolation "$OBJ_STORE"',
    ),
    (
        "other-variable-in-the-script",
        INSTALL_SCRIPT_REL,
        'pip install --no-deps --no-build-isolation "$EVIL"',
    ),
    ("download-unlocked", "scripts/zz.sh", "pip download requests"),
    ("wheel-unlocked", "scripts/zz.sh", "pip wheel requests"),
    ("dockerfile-run", "Dockerfile", "RUN pip install requests"),
    ("dockerfile-variant", "Dockerfile.dev", "RUN pip install requests"),
    ("makefile-variant-mk", "build/rules.mk", "x:\n\tpip install requests"),
    (
        "prose-naming-an-install-is-refused-by-design",
        "scripts/zz.sh",
        "echo see pip install in the docs",
    ),
    ("pipx", "scripts/zz.sh", "pipx install semgrep"),
    ("poetry", "scripts/zz.sh", "poetry install"),
    ("uv-sync", "scripts/zz.sh", "uv sync"),
    ("python-m-build", "scripts/zz.sh", "python -m build"),
    ("setup-py", "scripts/zz.sh", "python setup.py install"),
    ("mypy-install-types", "Makefile", "\tmypy --install-types --non-interactive src/"),
    (
        "unterminated-quote",
        "scripts/zz.sh",
        'pip install --no-deps --no-build-isolation "',
    ),
    # round 3 (L1-r2): every spelling the reviewer found green, one case each.
    (
        "B7-heredoc-python-list-form",
        "scripts/zz.sh",
        f"python - <<'EOF'\n{_PY_LIST}\nEOF",
    ),
    ("B8-yaml-escaped-scalar", ".github/workflows/zz.yml", YAML_ESCAPED),
    ("B8b-yaml-escaped-unicode", ".github/workflows/zz.yml", YAML_ESCAPED_UNICODE),
    ("B8c-yaml-escaped-in-an-action", ".github/actions/zz/action.yaml", YAML_ESCAPED),
    ("B9-yaml-folded-scalar", ".github/workflows/zz.yml", YAML_FOLDED),
    ("B10-yaml-plain-multiline-scalar", ".github/workflows/zz.yaml", YAML_PLAIN),
    (
        "B13-setup-py-option-before-develop",
        "scripts/zz.sh",
        "python setup.py -q develop",
    ),
    ("B13b-setup-py-bare-install", "scripts/zz.sh", "./setup.py --quiet install"),
    (
        "B15-python-c-list-form",
        "scripts/zz.sh",
        f'python -c "import subprocess, sys; {_PY_LIST}"',
    ),
    ("B15b-list-form-spread-over-lines", "scripts/zz.py", _PY_LIST_SPREAD),
    (
        "B15c-list-form-pip-install",
        "scripts/zz.py",
        'subprocess.run(["pip", "install", "requests"])',
    ),
    (
        "B16-pip-main",
        "scripts/zz.sh",
        "python -c \"import pip; pip.main(['install', 'requests'])\"",
    ),
    ("B16b-pip-internal", "scripts/zz.py", "from pip._internal.cli.main import main"),
    ("B16c-runpy-pip", "scripts/zz.py", 'runpy.run_module("pip", run_name="__main__")'),
    (
        "B16d-importlib-pip",
        "scripts/zz.py",
        'importlib.import_module("pip._internal.cli.main")',
    ),
    ("B16e-ensurepip-bootstrap", "scripts/zz.py", "ensurepip.bootstrap(upgrade=True)"),
    ("B17-easy_install", "scripts/zz.sh", "easy_install requests"),
    ("B17b-python-m-easy_install", "scripts/zz.sh", "python -m easy_install requests"),
    ("B18-uvx", "scripts/zz.sh", "uvx ruff check src/"),
    ("B18b-uv-tool-run", "scripts/zz.sh", "uv tool run ruff check src/"),
    ("B18c-python-m-uv", "scripts/zz.sh", "python -m uv pip install requests"),
    ("B21-boot-script-list-form", "scripts/zz_boot.py", _PY_LIST),
    ("B21b-python-outside-scripts", "tools/zz_boot.py", _PY_LIST),
    ("dockerfile-exec-form", "Dockerfile", 'RUN ["pip", "install", "requests"]'),
    (
        "L3c-make-ignore-prefix",
        "Makefile",
        "zz:\n\t-bash scripts/install-locked.sh ./.venv/bin/pip dev",
    ),
    (
        "L3c-make-ignore-prefix-after-at",
        "Makefile",
        "zz:\n\t@-bash scripts/install-locked.sh ./.venv/bin/pip dev",
    ),
]


@pytest.mark.parametrize(
    ("path", "text"), [(p, t) for _, p, t in RED_CASES], ids=[c[0] for c in RED_CASES]
)
def test_each_unlocked_form_is_refused(path: str, text: str) -> None:
    assert red(path, text), path


GREEN_FORMS = [
    "pip install --require-hashes --force-reinstall -r requirements/dev.lock",
    "pip install --require-hashes -r requirements/dev.lock",
    '"$PIP" install --require-hashes --force-reinstall -r "requirements/${KIND}.lock"',
    "pip install --require-hashes -r requirements/build.lock",
    "pip install --no-deps --no-build-isolation .",
    "pip install --no-deps --no-build-isolation -e .",
    "pip download --require-hashes -r requirements/runtime.lock --only-binary=:all: "
    "--no-deps --python-version 3.12 --abi cp312 --platform any --dest /tmp/w",
    "ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1",
]


@pytest.mark.parametrize("good", GREEN_FORMS)
def test_the_accepted_forms_stay_green(good: str) -> None:
    files = {"scripts/zz.sh": good}
    result = judge(files)
    assert result == [], result


def test_a_comment_naming_an_install_is_exempt() -> None:
    assert judge({"scripts/zz.sh": "# pip install requests\n"}) == []


def test_the_walk_finds_every_kind_of_file_and_skips_the_environment(
    tmp_path: Path,
) -> None:
    """G2/G3 at the filesystem level: the discovery, not only the judge."""
    for rel in (
        ".github/workflows/a.yml",
        ".github/workflows/b.yaml",
        ".github/actions/x/action.yml",
        ".github/actions/x/run.sh",
        "Dockerfile",
        "Dockerfile.dev",
        "svc.Dockerfile",
        "Makefile",
        "tools/rules.mk",
        "scripts/deep/er/x.sh",
        "pip.conf",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"pip install requests \xff\n")
    for rel in (
        ".venv/scripts/skip.sh",
        "node_modules/scripts/skip.sh",
        "README.md",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("pip install requests\n")
    # Application source is scanned too, but only for Python-level pip calls.
    app = tmp_path / "src" / "x.py"
    app.parent.mkdir(parents=True)
    app.write_text('"""Run pip install requests first."""\n')
    found = scan_files(tmp_path)
    assert not [v for v in judge(found) if v.startswith("src/x.py")], "docstring prose"
    assert sorted(found) == sorted(
        [
            "src/x.py",
            ".github/actions/x/action.yml",
            ".github/actions/x/run.sh",
            ".github/workflows/a.yml",
            ".github/workflows/b.yaml",
            "Dockerfile",
            "Dockerfile.dev",
            "Makefile",
            "pip.conf",
            "scripts/deep/er/x.sh",
            "svc.Dockerfile",
            "tools/rules.mk",
        ]
    )
    assert all("pip install requests" in text for text in found.values()), (
        "non-UTF-8 kept"
    )
    assert len(judge(found)) >= 11


def test_a_new_workflow_on_disk_is_refused_in_every_spelling(tmp_path: Path) -> None:
    for rel in (".github/workflows/zz.yml", ".github/workflows/zz.yaml"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("jobs:\n  a:\n    steps:\n      - run: pip3 install requests\n")
    assert len(judge(scan_files(tmp_path))) == 2


# ── the single install path ────────────────────────────────────────────


def _install_workflows() -> dict[str, str]:
    return {
        rel: text
        for rel, text in real_files().items()
        if rel.startswith(".github/workflows/")
    }


def python_workflows_without_the_locked_script(files: dict[str, str]) -> list[str]:
    return [
        rel
        for rel, text in files.items()
        if rel.startswith((".github/workflows/", ".github/actions/"))
        and "actions/setup-python" in text
        and "scripts/install-locked.sh" not in text
    ]


def test_every_workflow_that_sets_up_python_installs_via_the_locked_script() -> None:
    files = _install_workflows()
    assert any("actions/setup-python" in t for t in files.values())
    assert python_workflows_without_the_locked_script(real_files()) == []
    for text in files.values():
        for kind in re.findall(r"install-locked\.sh\s+\S+\s+(\w+)", text):
            assert kind in LOCKS, kind


def test_neuter_a_python_workflow_that_skips_the_locked_script() -> None:
    files = dict(real_files())
    files[".github/workflows/zz.yaml"] = "steps:\n  - uses: actions/setup-python@v5\n"
    assert python_workflows_without_the_locked_script(files) == [
        ".github/workflows/zz.yaml"
    ]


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


def _pip_commands(text: str) -> list[str]:
    return [ln for ln in logical_lines(text) if re.search(r'"\$PIP" install', ln)]


def test_the_install_script_installs_the_locked_backend_first() -> None:
    cmds = _pip_commands(INSTALL_SCRIPT.read_text())
    assert (
        cmds[0]
        == '"$PIP" install --require-hashes --force-reinstall -r requirements/build.lock'
    ), cmds
    assert cmds[1].startswith(
        '"$PIP" install --require-hashes --force-reinstall -r "requirements/${KIND}.lock"'
    )
    later = cmds[2:]
    assert len(later) == 1, later  # the editable project
    assert all("--no-deps --no-build-isolation" in c for c in later), later


def test_neuter_the_script_drops_the_locked_backend_step() -> None:
    text = INSTALL_SCRIPT.read_text()
    broken = text.replace(
        '"$PIP" install --require-hashes --force-reinstall -r requirements/build.lock\n',
        "",
    )
    assert (
        _pip_commands(broken)[0]
        != '"$PIP" install --require-hashes --force-reinstall -r requirements/build.lock'
    )


def test_the_makefile_installs_through_the_script_and_swallows_nothing() -> None:
    makefile = real_files()["Makefile"]
    install_recipe = re.search(r"^install:.*?\n((?:\t.*\n)+)", makefile + "\n", re.M)
    assert install_recipe is not None
    recipe = install_recipe.group(1)
    assert "bash scripts/install-locked.sh .venv/bin/pip dev" in recipe
    assert "|| true" not in recipe


def test_neuter_the_makefile_installs_an_unlocked_tool() -> None:
    assert red("Makefile", "\t@.venv/bin/pip install pre-commit || true")


# ── guard 2: lock vs pyproject, and the locked build backend ───────────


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
    build = read_in(ROOT / "requirements" / "build.in")
    assert staleness_problems(LOCKS["build"].read_text(), build, "build") == []


def test_the_build_backend_and_pip_are_hash_locked() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    requires = [Requirement(r) for r in pyproject["build-system"]["requires"]]
    lock = parse_lock(LOCKS["build"].read_text())
    assert {"setuptools", "wheel", "pip"} <= set(lock), sorted(lock)
    for req in requires:
        meta = lock[canonicalize_name(req.name)]
        assert req.specifier.contains(
            Version(str(meta["version"])), prereleases=True
        ), req
    # build.in repeats [build-system].requires, so the two cannot drift apart.
    in_names = {
        canonicalize_name(r.name): str(r.specifier)
        for r in read_in(ROOT / "requirements" / "build.in")
    }
    for req in requires:
        assert in_names[canonicalize_name(req.name)] == str(req.specifier), req


def test_neuter_a_build_requirement_the_lock_does_not_satisfy() -> None:
    lock = parse_lock(LOCKS["build"].read_text())
    meta = lock["setuptools"]
    assert not Requirement("setuptools>=999").specifier.contains(
        Version(str(meta["version"]))
    )


# ── neuters of the lock-staleness guard ────────────────────────────────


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
    reqs = [Requirement("pytest>=99")] + [
        r for r in _dev_reqs() if canonicalize_name(r.name) != "pytest"
    ]
    assert any("violates" in p for p in staleness_problems(_lock_text(), reqs, "dev"))


def test_neuter_stripped_hashes_are_detected() -> None:
    stripped = re.sub(r"\n\s+--hash=sha256:\S+( \\)?", "", _lock_text(), count=0)
    assert any("no hash" in p for p in staleness_problems(stripped, _dev_reqs(), "dev"))


def test_neuter_empty_lock_is_detected() -> None:
    assert any("zero packages" in p for p in staleness_problems("", [], "dev"))


# ── round 3: decoded YAML, Python-level pip, make "-", declared residuals ──


@pytest.mark.parametrize(
    "text",
    [YAML_ESCAPED, YAML_ESCAPED_UNICODE, YAML_FOLDED, YAML_PLAIN],
    ids=["x", "u", ">-", "plain"],
)
def test_a_yaml_escaped_folded_or_plain_run_decodes_to_the_command_it_runs(
    text: str,
) -> None:
    """Positive control for B8-B10: the raw text hides the command, the decode shows it."""
    assert decoded_runs(".github/workflows/zz.yml", text) == [
        "echo x && pip install requests"
    ]
    assert "pip install" not in text


def test_text_that_is_not_yaml_decodes_to_nothing_and_a_non_workflow_is_not_decoded() -> (
    None
):
    assert decoded_runs(".github/workflows/zz.yml", "a: [unclosed") == []
    assert decoded_runs("scripts/zz.sh", YAML_PLAIN) == []


def test_the_real_workflows_decode_to_run_strings() -> None:
    decoded = [
        run for rel, text in real_files().items() for run in decoded_runs(rel, text)
    ]
    assert len(decoded) >= 3, "the decode must reach the real workflows"


def test_the_declared_residuals_are_named_in_the_readme_and_are_not_refused() -> None:
    readme = " ".join((ROOT / "README.md").read_text().split())
    for named in ("`curl ... | sh`", "`with:` inputs"):
        assert named in readme, named
    assert judge({"scripts/zz.sh": "curl -fsSL https://x.invalid/i.sh | sh"}) == []
