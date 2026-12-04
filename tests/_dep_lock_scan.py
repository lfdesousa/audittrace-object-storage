"""Install-path scanner for the dependency-lock guard (denies by token, not by intent).

One chokepoint rule: every command that can install or download a Python
package, in any file that can run in CI or build the image, must be one of two
forms, and anything else is a violation:

* hash-locked: ``--require-hashes -r requirements/<name>.lock`` and nothing
  positional (so a stray requirement cannot ride along);
* a ``--no-deps --no-build-isolation`` install of exactly ONE target that is
  ``.``, ``-e .`` or the single commit-pinned git package. The backend that
  builds it is the hash-locked one installed before it.

Every ``-r``/``-c`` spelling (attached ``-rFILE``, ``--requirement=FILE``,
clustered ``-qr``, ``-c``, ``--constraint=FILE``), every pip configuration
environment variable except two benign ones, and every other installer or build
front-end (uv, pipx, poetry, ``python -m build`` ...) is refused outright.

Workflow and composite-action ``run:`` strings are judged DECODED (yaml.safe_load:
escaped, folded and plain multi-line scalars), and every scanned file is also
searched for Python-level calls into pip (list form ``["pip", "install"]``,
``-m pip`` as list items, ``pip.main``, ``runpy``/``importlib`` on pip); a ``.py`` outside ``scripts/`` is searched for those calls only.

This catches DRIFT (an edit that adds an unlocked install), not a determined
adversary. Declared residuals, named in the README: ``curl ... | sh`` (a
program fetched and run, not a pip command), a pre-commit hook's
``additional_dependencies`` (pre-commit does not run in CI), and a third-party
action that installs through its ``with:`` inputs. Pure functions: ``scan_files`` reads the tree,
``violations`` judges a ``{relative path: text}`` mapping, so a test can edit the
mapping in memory and prove each guard turns red.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import yaml

#: Directories never scanned (not part of the shipped tree).
_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        "build",
        "dist",
        "htmlcov",
    }
)

#: Verbs that fetch or install packages.
_VERBS = ("install", "download", "wheel")

#: The two pip environment settings that cannot change what is installed.
BENIGN_PIP_ENV = frozenset({"PIP_NO_CACHE_DIR", "PIP_DISABLE_PIP_VERSION_CHECK"})

_FLAGS = frozenset(
    {
        "--require-hashes",
        "--no-deps",
        "--no-build-isolation",
        "--force-reinstall",
        "--no-cache-dir",
        "--disable-pip-version-check",
        "--user",
        "-q",
        "--quiet",
    }
)
_VALUE_FLAGS = frozenset(
    {
        "--only-binary",
        "--platform",
        "--python-version",
        "--abi",
        "--implementation",
        "--dest",
        "-d",
    }
)

_PIP_TOKEN = re.compile(r"^(?:.*/)?pip[\d.]*$")
_LOCK_TARGET = re.compile(
    r"^requirements/(?P<name>[a-z][a-z0-9_-]*|\$\{?[A-Za-z_]+\}?)\.lock$"
)

# A pip-shaped invocation: a pip path, ``python -m pip``, ``uv pip``, or ANY
# shell/make variable standing where pip would, followed (within four words)
# by an install verb.
# After ``python``/``py`` the rule is the AuditTrace-AI one (tests/_g4_scan.py
# PIP_RX): ANY word that carries ``pip`` not followed by e or i, so option clusters
# (``-Impip``, ``-Esmpip``), valued options (``-W ignore -mpip``) and quoted names
# (``-m 'pip'``) are all found; ``pipeline``/``ensurepip`` are not pip.
_INVOCATION = re.compile(
    r"""(?<![\w.$-])
    (?:
        (?:[\w./~${}()-]*/)?pipx?[\d.]*
      | (?:[\w./~-]*/)?(?:python|py)[\d.]*(?:\s+\S+)*?\s+\S*?pip(?![ei])[\w.]*["']?
      | uv\s+pip
      | "?\$\{?\w+\}?"?
      | \$\(\w+\)
    )
    (?:\s+\S+){0,4}?\s+(?:install|download|wheel)\b""",
    re.VERBOSE,
)

# Installers and build front-ends that have no place here at all.
_FORBIDDEN = re.compile(
    r"""(?<![\w.-])(?:
        (?:poetry|pdm|pipenv|conda|mamba|micromamba|pipx)\s+(?:install|add|run|sync|update)
      | uv\s+(?:add|sync|run|tool|venv|pip\s+sync)
      | uvx\b
      | easy_install[\d.]*\b
      | python[\d.]*\s+-m\s+(?:build|ensurepip|easy_install|uv\b|venv\s+\S*\s*--upgrade-deps)
      | \S*setup\.py\b[^\n;&|]*?\s(?:install|develop|easy_install)\b
      | pyproject-build
      | virtualenv\s+--(?:download|upgrade-embed-wheels)
      | --install-types
      | --upgrade-deps
    )""",
    re.VERBOSE,
)

#: Python-level ways to run pip without a shell word "pip install": the list
#: form (``["pip", "install"]``, ``[sys.executable, "-m", "pip", ...]``), the
#: in-process entry points, and an import of pip by name. Matched on the whole
#: text so a list spread over several lines is still seen.
_PYTHON_PIP_CALLS = re.compile(
    r"""(?:
        ["']pip[\d.]*["']\s*,\s*["'](?:install|download|wheel)["']
      | ["']-m["']\s*,\s*["']pip
      | \bpip\s*\.\s*(?:main|_internal)\b
      | \bensurepip\s*\.\s*bootstrap\b
      | \b(?:runpy\.run_module|importlib\.import_module|__import__)\s*\(\s*["']pip\b
    )""",
    re.VERBOSE,
)

#: A make recipe line that ignores its own failure (``-`` prefix) and installs.
_MAKE_IGNORED_INSTALL = re.compile(
    r"^\t[@+]*-[@+-]*\s*\S.*\b(?:install|download|wheel)\b", re.MULTILINE
)
_PIP_ENV = re.compile(r"(?<![\w$])(PIP_[A-Z0-9_]+)\s*[:=]")
_SEPARATORS = re.compile(r"\s*(?:&&|\|\||;|\||\)|`)\s*")
_CONFIG_NAMES = frozenset({"pip.conf", "pip.ini"})


#: The guard's own files name every forbidden spelling on purpose.
_GUARD_FILES = frozenset({"_dep_lock_scan.py", "test_dependency_lock.py"})


def _relevant(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    if rel.startswith(".github/workflows/") and name.endswith((".yml", ".yaml")):
        return True
    if rel.startswith(".github/actions/"):
        return True
    if rel.startswith("scripts/"):
        return True
    lowered = name.lower()
    if lowered.endswith(".sh") or (
        lowered.endswith(".py") and name not in _GUARD_FILES
    ):
        return True
    return (
        lowered in {"makefile", "gnumakefile"}
        or lowered.endswith(".mk")
        or lowered.startswith("dockerfile")
        or lowered.endswith(".dockerfile")
        or name in _CONFIG_NAMES
    )


def scan_files(root: Path) -> dict[str, str]:
    """Every installer-relevant file under ``root`` as text (bytes that are not
    UTF-8 are replaced, never dropped, so a file cannot hide by encoding)."""
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel_parts = path.relative_to(root).parts
        if any(p in _SKIP_DIRS or p.endswith(".egg-info") for p in rel_parts):
            continue
        if not path.is_file():
            continue
        rel = "/".join(rel_parts)
        if _relevant(rel):
            found[rel] = path.read_bytes().decode("utf-8", errors="replace")
    return found


def logical_lines(text: str) -> list[str]:
    """Join backslash continuations, drop comment lines and trailing comments."""
    joined = re.sub(r"\\\r?\n\s*", " ", text)
    out: list[str] = []
    for raw in joined.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out.append(re.sub(r"\s+#\s.*$", "", line))
    return out


@dataclass
class _Args:
    """What the words after the install verb amount to."""

    flags: set[str] = field(default_factory=set)
    reqs: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)


def _consume(into: _Args, arg: str, nxt: str) -> int | str:  # noqa: PLR0911
    """Take one word (and its value word if it has one); return how many words
    were used, or the reason the word is refused. Flat on purpose: one branch
    per spelling, so a reader can check each spelling against the table."""
    if arg in ("-r", "--requirement"):
        into.reqs.append(nxt)
        return 2
    if arg.startswith("--requirement="):
        into.reqs.append(arg.split("=", 1)[1])
        return 1
    if arg.startswith("-r") and not arg.startswith("--"):
        into.reqs.append(arg[2:])  # -rFILE; a cluster such as -qr fails the lock check
        return 1
    if arg.startswith("--constraint") or (
        arg.startswith("-c") and not arg.startswith("--")
    ):
        return "constraint files are refused"
    if arg in ("-e", "--editable"):
        into.targets.append(nxt)
        return 2
    if arg.startswith("--editable="):
        into.targets.append(arg.split("=", 1)[1])
        return 1
    if arg in _FLAGS:
        into.flags.add(arg)
        return 1
    if arg.split("=", 1)[0] in _VALUE_FLAGS:
        return 1 if "=" in arg else 2
    if arg.startswith("-"):
        return f"option not allowed: {arg}"
    into.targets.append(arg)
    return 1


def _parse_args(args: list[str]) -> _Args | str:
    parsed = _Args()
    i = 0
    while i < len(args):
        step = _consume(parsed, args[i], args[i + 1] if i + 1 < len(args) else "")
        if isinstance(step, str):
            return step
        i += step
    return parsed


def _split(cmd: str) -> tuple[str, list[str]] | str:
    """The install verb and the words after it, or why the command is refused."""
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return "unparseable quoting"
    verb_at = next((i for i, t in enumerate(tokens) if t in _VERBS), None)
    if verb_at is None:
        return "no install verb found"
    pre = tokens[:verb_at]
    tool_at = max(
        (i for i, t in enumerate(pre) if _PIP_TOKEN.match(t) or t == "pip"),
        default=0,
    )
    for tok in pre[tool_at + 1 :]:
        if tok not in _FLAGS:
            return f"unexpected option before the verb: {tok}"
    return tokens[verb_at], tokens[verb_at + 1 :]


def _judge(
    cmd: str,
    locks: frozenset[str],
    vcs: re.Pattern[str] | None,
    var_targets: frozenset[str],
) -> str | None:
    """Return a reason the command is not an allowed form, or None."""
    split = _split(cmd)
    if isinstance(split, str):
        return split
    verb, words = split
    parsed = _parse_args(words)
    if isinstance(parsed, str):
        return parsed
    if parsed.reqs:
        return _judge_locked(parsed, locks)
    if verb != "install":
        return f"{verb} is allowed only from a hash-locked requirements file"
    return _judge_local(parsed, vcs, var_targets)


def _judge_locked(parsed: _Args, locks: frozenset[str]) -> str | None:
    if "--require-hashes" not in parsed.flags:
        return "a requirements file without --require-hashes"
    if parsed.targets:
        return f"a positional requirement beside the lock: {parsed.targets[0]}"
    for req in parsed.reqs:
        match = _LOCK_TARGET.match(req)
        if match is None:
            return f"requirements file is not requirements/<name>.lock: {req}"
        name = match.group("name")
        if not name.startswith("$") and f"{name}.lock" not in locks:
            return f"no such lock file: {req}"
    return None


def _judge_local(
    parsed: _Args, vcs: re.Pattern[str] | None, var_targets: frozenset[str]
) -> str | None:
    if "--no-deps" not in parsed.flags:
        return "an install that is neither hash-locked nor --no-deps"
    if "--no-build-isolation" not in parsed.flags:
        return "--no-deps install without --no-build-isolation (unlocked backend)"
    if len(parsed.targets) != 1:
        return f"expected exactly one install target, got {parsed.targets}"
    target = parsed.targets[0]
    if target == "." or target in var_targets:
        return None
    if vcs is not None and vcs.fullmatch(target):
        return None
    return f"install target is not '.', -e '.' or the pinned git package: {target}"


def decoded_runs(rel: str, text: str) -> list[str]:
    """Every ``run:`` string of a workflow or composite action, as YAML decodes it
    (escapes resolved, folded and plain multi-line scalars joined), so a command
    that is not spelled out in the file's raw text is still seen. Text that is
    not valid YAML is not a workflow GitHub can run: nothing to decode."""
    if not (rel.startswith(".github/") and rel.endswith((".yml", ".yaml"))):
        return []
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return []
    runs: list[str] = []
    stack: list[object] = [document]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "run" and isinstance(value, str):
                    runs.append(value)
                else:
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    return runs


def _is_make(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1].lower()
    return name in {"makefile", "gnumakefile"} or name.endswith(".mk")


def _scan_text(
    rel: str,
    text: str,
    lockset: frozenset[str],
    vcs: re.Pattern[str] | None,
    var_targets: frozenset[str],
    *,
    python_only: bool = False,
) -> list[str]:
    found: list[str] = []
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    for match in _PYTHON_PIP_CALLS.finditer(code):
        found.append(f"{rel}: a Python-level call into pip: {match.group(0)[:80]}")
    if python_only:
        return found
    if _is_make(rel):
        joined = re.sub(r"\\\r?\n\s*", " ", text)
        for match in _MAKE_IGNORED_INSTALL.finditer(joined):
            found.append(
                f"{rel}: make ignores a failing install line: {match.group(0)[:80]}"
            )
    for line in logical_lines(text):
        for env in _PIP_ENV.findall(line):
            if env not in BENIGN_PIP_ENV:
                found.append(f"{rel}: pip environment setting {env}: {line[:80]}")
        if _FORBIDDEN.search(line):
            found.append(f"{rel}: forbidden installer or build front-end: {line[:80]}")
        # Make's $(VAR) is a plain variable, not a command substitution.
        plain = re.sub(r"\$\((\w+)\)", r"${\1}", line)
        for segment in _SEPARATORS.split(plain):
            for match in _INVOCATION.finditer(segment):
                reason = _judge(segment[match.start() :], lockset, vcs, var_targets)
                if reason:
                    found.append(f"{rel}: {reason}: {segment[match.start() :][:80]}")
    return found


def violations(
    files: Mapping[str, str],
    *,
    locks: Iterable[str],
    vcs: re.Pattern[str] | None = None,
    var_targets: Mapping[str, frozenset[str]] | None = None,
) -> list[str]:
    """Every violation in ``files``; an empty list means the tree is clean.

    ``locks`` names the files in ``requirements/`` (``dev.lock`` ...). ``vcs``
    matches the one allowed commit-pinned git requirement. ``var_targets`` maps
    a file to the shell variables it may pass as the single install target.
    Each workflow ``run:`` string is judged twice: raw text and decoded YAML.
    """
    lockset = frozenset(locks)
    var_targets = var_targets or {}
    found: list[str] = []
    for rel, text in sorted(files.items()):
        if rel.rsplit("/", 1)[-1] in _CONFIG_NAMES:
            found.append(f"{rel}: pip configuration file")
        allowed = var_targets.get(rel, frozenset())
        # Application source (a .py outside scripts/) is searched only for
        # Python-level calls into pip: its docstrings may say "pip install".
        python_only = rel.endswith(".py") and not rel.startswith("scripts/")
        for body in (text, *decoded_runs(rel, text)):
            found.extend(
                _scan_text(rel, body, lockset, vcs, allowed, python_only=python_only)
            )
    return list(dict.fromkeys(found))
