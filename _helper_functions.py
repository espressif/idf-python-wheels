#
# SPDX-FileCopyrightText: 2023-2024 Espressif Systems (Shanghai) CO LTD
#
# SPDX-License-Identifier: Apache-2.0
#
from __future__ import annotations

import html
import json
import os
import platform
import re
import sys
import zipfile

from pathlib import Path
from typing import Any
from typing import Dict
from typing import Iterable
from typing import List
from typing import Optional
from typing import Set
from typing import Tuple
from typing import cast
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request
from urllib.request import urlopen

from colorama import Fore
from colorama import Style
from packaging.requirements import InvalidRequirement
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import InvalidSdistFilename
from packaging.utils import InvalidWheelFilename
from packaging.utils import canonicalize_name
from packaging.utils import parse_sdist_filename as _packaging_parse_sdist_filename
from packaging.utils import parse_wheel_filename
from packaging.version import InvalidVersion
from packaging.version import Version
from packaging.version import parse as parse_version

# Linux ``--no-binary`` names: one per line in ``force_no_binary_linux.txt``
# (x86_64/aarch64 Linux only; ARMv7 uses piwheels).

_REPO_ROOT = Path(__file__).resolve().parent
FORCE_NO_BINARY_LINUX_FILE = "force_no_binary_linux.txt"

EXCLUDE_LIST_PATH = "exclude_list.yaml"
PYPI_SIMPLE_INDEX = "https://pypi.org/simple/"
DEFAULT_WHEEL_DIR = "downloaded_wheels"

# Platform names for exclude_list.yaml (YAML -> runner name)
PLATFORM_MAP = {"win32": "windows", "linux": "linux", "darwin": "macos"}
ALL_PLATFORMS = ["linux", "windows", "macos"]
LINUX_ARCHS = ["linux_x86_64", "linux_arm64", "linux_armv7"]
MACOS_ARCHS = ["macos_x86_64", "macos_arm64"]
_CPYTHON_INTERPRETER = re.compile(r"^cp(?P<major>\d)(?P<minor>\d+)(?:t)?$")


def parse_cpython_interpreter_tag(interpreter: str) -> tuple[int, int] | None:
    """Return the CPython major/minor represented by a wheel interpreter tag."""
    match = _CPYTHON_INTERPRETER.fullmatch(interpreter)
    if not match:
        return None
    return int(match.group("major")), int(match.group("minor"))


def get_current_platform() -> str:
    """Return current runner platform:
    windows, macos, linux, linux_x86_64, linux_arm64, linux_armv7, macos_x86_64, macos_arm64
    """
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system == "linux":
        if machine in ("x86_64", "amd64"):
            return "linux_x86_64"
        if machine == "aarch64":
            return "linux_arm64"
        if machine == "armv7l":
            return "linux_armv7"
        return "linux"
    if system == "darwin":
        if machine in ("x86_64", "amd64"):
            return "macos_x86_64"
        if machine == "arm64":
            return "macos_arm64"
        return "macos"
    if system == "windows":
        return "windows"
    return sys.platform


def is_linux_armv7_runner() -> bool:
    """True on Linux ARMv7 wheel builds (Docker ``armv7l`` / ``armhf``)."""
    return platform.system() == "Linux" and platform.machine().lower() in ("armv7l", "armv7", "armhf")


# Piwheels ``linux_armv7l`` / manylinux wheels for ``cffi`` and ``argon2-cffi-bindings`` may link
# against libffi/glibc newer than the lineage image. Rebuild those from sdists in-container.
# ``cryptography`` stays on piwheels (Rust/maturin sdist rebuild is impractical under ARMv7 QEMU).
# Bookworm native-import probes skip cryptography (piwheels 49+ vs image OpenSSL); see test_wheels_install.
ARMV7_FORCE_NO_BINARY_PACKAGES = frozenset(
    {
        canonicalize_name("cffi"),
        canonicalize_name("argon2-cffi-bindings"),
    }
)

# Applied in ``linux_armv7_docker_prepare.sh`` for all pip invocations (build_requirements, etc.).
# Excludes cryptography: forcing it globally breaks transitive deps on Python 3.8 (maturin sdist).
# Same set for explicit ``pip wheel`` rebuilds of cffi / argon2 on ARMv7.
ARMV7_PIP_NO_BINARY_CSV = "cffi,argon2-cffi-bindings"


def armv7_force_no_binary_package(name: str) -> bool:
    """True if ARMv7 Docker builds must compile this package from sdist (not piwheels)."""
    return canonicalize_name(name) in ARMV7_FORCE_NO_BINARY_PACKAGES


def armv7_rebuild_instead_of_find_links_skip(name: str, find_links_reason: str) -> bool:
    """True when find-links has a matching piwheels wheel that must be rebuilt in-lineage."""
    if not is_linux_armv7_runner() or not armv7_force_no_binary_package(name):
        return False
    return "already has" in find_links_reason and "matching" in find_links_reason


def _macos_x86_64_cryptography_versions_in_find_links(
    find_links_dir: Path | str,
) -> list[Version]:
    """Versions of cryptography wheels tagged macosx_*_x86_64 in find-links."""
    versions: list[Version] = []
    links = Path(find_links_dir)
    if not links.is_dir():
        return versions
    for path in links.glob("*.whl"):
        try:
            name, ver, _build, tags = parse_wheel_filename(path.name)
        except InvalidWheelFilename:
            continue
        if canonicalize_name(str(name)) != canonicalize_name("cryptography"):
            continue
        if not any("macosx" in tag.platform and "x86_64" in tag.platform for tag in tags):
            continue
        try:
            versions.append(Version(str(ver)))
        except InvalidVersion:
            continue
    return versions


# cryptography 49+ dropped official macOS x86_64 wheels and is built here against OpenSSL 4.
# Older pins still have PyPI Intel wheels; their openssl-sys does not support OpenSSL 4.
_CRYPTOGRAPHY_MACOS_INTEL_OPENSSL4_SDIST_MIN = Version("49")


def cryptography_pin_needs_macos_intel_openssl4_sdist(req: Requirement) -> bool:
    """True when this pin can resolve to cryptography 49+ (OpenSSL 4 Intel sdist)."""
    spec = req.specifier
    if not spec:
        return True
    if _CRYPTOGRAPHY_MACOS_INTEL_OPENSSL4_SDIST_MIN in spec:
        return True
    for item in spec:
        if item.operator in (">=", ">", "==", "==="):
            try:
                if Version(str(item.version)) >= _CRYPTOGRAPHY_MACOS_INTEL_OPENSSL4_SDIST_MIN:
                    return True
            except InvalidVersion:
                continue
    return False


def macos_intel_cryptography_rebuild_instead_of_find_links_skip(
    req: Requirement,
    find_links_reason: str,
    find_links_dir: Path | str = DEFAULT_WHEEL_DIR,
) -> bool:
    """Rebuild cryptography from sdist on Intel Mac when find-links is behind PyPI.

    Official 49+ wheels dropped macOS x86_64. A matching older Intel wheel (or a
    Linux/Windows wheel seeded into find-links) must not skip the OpenSSL 4 build
    for a newer PyPI release. Pins that cannot reach 49+ (``<43``, ``<45``,
    ``<49``) keep the PyPI Intel wheel: those sdists fail against OpenSSL 4.
    """
    if get_current_platform() != "macos_x86_64":
        return False
    if canonicalize_name(req.name) != canonicalize_name("cryptography"):
        return False
    if not cryptography_pin_needs_macos_intel_openssl4_sdist(req):
        return False
    if "none match" in find_links_reason:
        return False
    if "already has" not in find_links_reason:
        return False
    latest = matching_release_version_strings(req)
    if latest is None:
        return True
    if not latest:
        return False
    try:
        latest_ver = Version(latest[0])
    except InvalidVersion:
        return True
    if latest_ver < _CRYPTOGRAPHY_MACOS_INTEL_OPENSSL4_SDIST_MIN:
        return False
    local = _macos_x86_64_cryptography_versions_in_find_links(find_links_dir)
    if local and max(local) >= latest_ver:
        return False
    return True


def armv7_pip_wheel_subprocess_env(requirement_name: str) -> dict[str, str]:
    """Return env for ``pip wheel`` on ARMv7 (extends global ``PIP_NO_BINARY`` when rebuilding natives)."""
    env = os.environ.copy()
    for secret in ("GH_TOKEN", "GITHUB_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        env.pop(secret, None)
    if not is_linux_armv7_runner():
        return env
    match = re.match(r"^([a-zA-Z0-9_-]+)", str(requirement_name).strip())
    if match and armv7_force_no_binary_package(match.group(1)):
        env["PIP_NO_BINARY"] = ARMV7_PIP_NO_BINARY_CSV
    return env


def remove_find_links_wheels_for_package(
    name: str,
    find_links_dir: Path | str = "downloaded_wheels",
    requirement: Requirement | None = None,
) -> int:
    """Remove matching-version wheels before an ARMv7 sdist rebuild."""
    links = Path(find_links_dir)
    if not links.is_dir():
        return 0
    canonical = canonicalize_name(name)
    removed = 0
    for path in links.glob("*.whl"):
        parsed = parse_wheel_name(path.name)
        if (
            parsed
            and parsed[0] == canonical
            and (
                requirement is None
                or not requirement.specifier
                or requirement.specifier.contains(parsed[1], prereleases=True)
            )
        ):
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def wheel_archive_is_readable(path: Path) -> bool:
    """True if the file is a zip with a readable central directory (valid wheel container).

    ``zipfile.is_zipfile()`` only checks the leading magic; truncated or corrupt wheels can
    still fail with ``BadZipFile`` when reading the central directory (pip, delocate, etc.).
    """
    if not zipfile.is_zipfile(path):
        return False
    try:
        with zipfile.ZipFile(path, "r") as zf:
            zf.namelist()
    except zipfile.BadZipFile:
        return False
    return True


# PyPI JSON API: cache (project canonical name, version) -> requires_python or None if unset/unknown
_PYPI_REQUIRES_PYTHON_CACHE: Dict[Tuple[str, str], Optional[str]] = {}
# Full project JSON per canonical package name; None means fetch failed (cached)
_PYPI_PROJECT_JSON_CACHE: Dict[str, Optional[Dict[str, Any]]] = {}
# force_no_binary_linux.txt: resolved repo root -> (names, normalized names for lookup)
_FORCE_NO_BINARY_LINUX_CACHE: Dict[Path, Tuple[List[str], frozenset[str]]] = {}


def _pypi_user_agent() -> str:
    return "idf-python-wheels (https://github.com/espressif/idf-python-wheels)"


def current_interpreter_satisfies_requires_python(requires_python: Optional[str]) -> bool:
    """True if this interpreter satisfies PyPI ``Requires-Python`` (PEP 345 / PEP 566), or if unset."""
    if requires_python is None or not requires_python.strip():
        return True
    try:
        spec = SpecifierSet(requires_python)
    except ValueError:
        return True
    py_ver = Version(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
    return bool(spec.contains(py_ver, prereleases=True))


def fetch_pypi_release_requires_python(project_name: str, version: str, timeout: float = 20.0) -> Optional[str]:
    """Return ``info.requires_python`` for a release, or None if unknown (missing, error, or no field)."""
    key = (canonicalize_name(project_name), version)
    if key in _PYPI_REQUIRES_PYTHON_CACHE:
        return _PYPI_REQUIRES_PYTHON_CACHE[key]
    pkg = canonicalize_name(project_name)
    url = f"https://pypi.org/pypi/{quote(pkg)}/{quote(version)}/json"
    try:
        request = Request(url, headers={"User-Agent": _pypi_user_agent()})
        with urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode())
    except HTTPError as e:
        if e.code == 404:
            _PYPI_REQUIRES_PYTHON_CACHE[key] = None
            return None
        _PYPI_REQUIRES_PYTHON_CACHE[key] = None
        return None
    except (URLError, OSError, TimeoutError, ValueError, json.JSONDecodeError):
        _PYPI_REQUIRES_PYTHON_CACHE[key] = None
        return None
    rp = data.get("info", {}).get("requires_python")
    if rp is None or (isinstance(rp, str) and not rp.strip()):
        _PYPI_REQUIRES_PYTHON_CACHE[key] = None
        return None
    _PYPI_REQUIRES_PYTHON_CACHE[key] = str(rp).strip()
    return _PYPI_REQUIRES_PYTHON_CACHE[key]


def fetch_pypi_project_json(project_name: str, timeout: float = 20.0) -> Optional[Dict[str, Any]]:
    """Return PyPI ``/pypi/{name}/json`` payload, or None on error."""
    pkg = canonicalize_name(project_name)
    if pkg in _PYPI_PROJECT_JSON_CACHE:
        return _PYPI_PROJECT_JSON_CACHE[pkg]
    url = f"https://pypi.org/pypi/{quote(pkg)}/json"
    try:
        request = Request(url, headers={"User-Agent": _pypi_user_agent()})
        with urlopen(request, timeout=timeout) as response:
            # Use typing.Dict in cast(): dict[str, Any] is evaluated at runtime and breaks on Python 3.8.
            data = cast(Dict[str, Any], json.loads(response.read().decode()))
    except (HTTPError, URLError, OSError, TimeoutError, ValueError, json.JSONDecodeError):
        _PYPI_PROJECT_JSON_CACHE[pkg] = None
        return None
    _PYPI_PROJECT_JSON_CACHE[pkg] = data
    return data


def pypi_release_files(project_name: str, version: str) -> Optional[List[Dict[str, Any]]]:
    """Return PyPI file entries for this exact release, or None when unknown."""
    data = fetch_pypi_project_json(project_name)
    if not data:
        return None
    releases = data.get("releases") or {}
    files = releases.get(version)
    if files is None:
        try:
            wanted = Version(version)
        except InvalidVersion:
            return None
        for key, value in releases.items():
            try:
                if Version(key) == wanted:
                    files = value
                    break
            except InvalidVersion:
                continue
    return files


def pypi_release_is_wheel_only(project_name: str, version: str) -> bool:
    """True when PyPI lists this release with files but no source distribution.

    Unknown releases (lookup failed, no files) return False so the sdist download still runs.
    """
    files = pypi_release_files(project_name, version)
    if not files:
        return False
    return not any(str(item.get("packagetype") or "") == "sdist" for item in files)


def pypi_pinned_release_is_pure_python(project_name: str, version: str) -> bool:
    """True when this exact release publishes only ``py*-none-any`` wheels.

    Unknown or sdist-only releases return False so a source build is still attempted.
    """
    files = pypi_release_files(project_name, version)
    wheels = [item for item in files or [] if str(item.get("packagetype") or "") == "bdist_wheel"]
    if not wheels:
        return False
    for item in wheels:
        filename = str(item.get("filename") or "")
        try:
            _name, _version, _build, tags = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            return False
        if not tags or any(tag.abi != "none" or tag.platform != "any" for tag in tags):
            return False
    return True


def matching_release_version_strings(req: Requirement) -> Optional[List[str]]:
    """List PyPI release version strings that satisfy ``req.specifier``, newest first.

    Returns None if project metadata could not be fetched (caller should not skip the build).
    Returns an empty list if no published release matches the specifier.
    """
    data = fetch_pypi_project_json(req.name)
    if data is None:
        return None
    releases = data.get("releases") or {}
    candidates: List[Tuple[Version, str]] = []
    for ver_str in releases:
        try:
            parsed = parse_version(ver_str)
        except InvalidVersion:
            continue
        if req.specifier.contains(parsed, prereleases=True):
            candidates.append((parsed, ver_str))
    candidates.sort(key=lambda x: x[0], reverse=True)
    return [pair[1] for pair in candidates]


def pypi_requires_python_preflight_skip(req: Requirement) -> Tuple[bool, str]:
    """If True, skip ``pip wheel``: no PyPI release matches the specifier for this interpreter.

    Uses project index + per-release ``Requires-Python`` (covers ``==``, ``~=``, ranges, etc.).
    Set ``SKIP_PYPI_REQUIRES_PYTHON_CHECK`` to disable.
    """
    if os.environ.get("SKIP_PYPI_REQUIRES_PYTHON_CHECK", "").strip().lower() in ("1", "true", "yes"):
        return False, ""
    candidates = matching_release_version_strings(req)
    if candidates is None:
        return False, ""
    if not candidates:
        return True, "no PyPI releases match this requirement specifier"

    for ver_str in candidates:
        rp = fetch_pypi_release_requires_python(req.name, ver_str)
        if current_interpreter_satisfies_requires_python(rp):
            return False, ""

    newest = candidates[0]
    newest_rp = fetch_pypi_release_requires_python(req.name, newest)
    py_mm = f"{sys.version_info.major}.{sys.version_info.minor}"
    if newest_rp:
        return (
            True,
            f"newest matching release {newest!r} requires Python {newest_rp!r}; "
            f"no installable release for Python {py_mm} ({req.name})",
        )
    return True, f"no installable release on PyPI for Python {py_mm} ({req})"


def filter_requirements_by_pypi_requires_python(requirements: Set) -> Set:
    """Drop requirements with no PyPI release installable on this interpreter (``Requires-Python``)."""
    if os.environ.get("SKIP_PYPI_REQUIRES_PYTHON_CHECK", "").strip().lower() in ("1", "true", "yes"):
        return set(requirements)
    kept: Set = set()
    print_color("---------- PYPI Requires-Python PREFLIGHT ----------", Fore.CYAN)
    for req in requirements:
        if not isinstance(req, Requirement):
            kept.add(req)
            continue
        skip, reason = pypi_requires_python_preflight_skip(req)
        if skip:
            print_color(f"-- skip {req} ({reason})", Fore.YELLOW)
            continue
        kept.add(req)
    print_color("---------- END PYPI Requires-Python PREFLIGHT ----------", Fore.CYAN)
    return kept


def exclude_entry_applies_to_platform(entry: dict, current_platform: str) -> bool:
    """True if this exclude_list entry applies to current_platform (so we should exclude from build)."""
    platforms = entry.get("platform", [])
    platforms = [platforms] if isinstance(platforms, str) else platforms
    platforms = [PLATFORM_MAP.get(p, p) for p in platforms] or ALL_PLATFORMS
    if current_platform in platforms:
        return True
    if current_platform in LINUX_ARCHS and "linux" in platforms:
        return True
    if current_platform in MACOS_ARCHS and "macos" in platforms:
        return True
    return False


def load_force_no_binary_linux_names(repo_root: Path | None = None) -> list[str]:
    """Package names for Linux ``--no-binary`` / ``PIP_NO_BINARY`` (``force_no_binary_linux.txt``)."""
    root = (repo_root if repo_root is not None else _REPO_ROOT).resolve()
    cached = _FORCE_NO_BINARY_LINUX_CACHE.get(root)
    if cached is not None:
        return cached[0]
    path = root / FORCE_NO_BINARY_LINUX_FILE
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    if not out:
        raise ValueError(f"{path}: need at least one non-comment package name")
    normalized = frozenset(pkg.lower().replace("-", "_") for pkg in out)
    _FORCE_NO_BINARY_LINUX_CACHE[root] = (out, normalized)
    return out


_MANYLINUX_GLIBC_TAG = re.compile(r"manylinux_(\d+)_(\d+)", re.IGNORECASE)


def manylinux_glibc_tags_in_name(name: str) -> list[tuple[int, int]]:
    """Parse ``manylinux_M_N`` glibc levels from a wheel filename or plat string."""
    return [(int(major), int(minor)) for major, minor in _MANYLINUX_GLIBC_TAG.findall(name)]


def _is_linux_tag_armv7_wheel_name(wheel_name: str) -> bool:
    wn = wheel_name.lower()
    return "-linux_" in wn and "manylinux" not in wn and "musllinux" not in wn


def armv7_wheel_matches_forced_plat(
    wheel_name: str,
    plat: str,
    *,
    only_plat: bool,
    repair: bool = False,
) -> bool:
    """True if ``wheel_name`` matches ``AUDITWHEEL_PLAT`` for ARMv7 / ARMv7 Legacy splits."""
    wn = wheel_name.lower()
    if _is_linux_tag_armv7_wheel_name(wn):
        return "armv7l" in wn
    plat_tags = manylinux_glibc_tags_in_name(plat)
    wheel_tags = manylinux_glibc_tags_in_name(wn)
    if not plat_tags:
        return True
    required = plat_tags[0]
    if required not in wheel_tags:
        return False
    if not only_plat:
        return True
    # Lineage is the highest glibc tag. A Bookworm auditwheel name lists
    # manylinux_2_31 beside manylinux_2_36; the highest tag selects the lineage.
    return max(wheel_tags) == required


def _force_no_binary_linux_normalized(repo_root: Path | None = None) -> frozenset[str]:
    """
    Normalized package names from ``force_no_binary_linux.txt``
    (cached with ``load_force_no_binary_linux_names``).
    """
    root = (repo_root if repo_root is not None else _REPO_ROOT).resolve()
    cached = _FORCE_NO_BINARY_LINUX_CACHE.get(root)
    if cached is not None:
        return cached[1]
    load_force_no_binary_linux_names(root)
    return _FORCE_NO_BINARY_LINUX_CACHE[root][1]


def get_no_binary_args(requirement_name: str) -> list:
    """Get --no-binary arguments if this package should be built from source.

    This only applies on Linux platforms where pre-built wheels may link against
    different library versions. On Windows and macOS, pre-built wheels work correctly.

    Args:
        requirement_name: Package name or requirement string (e.g., "cffi" or "cffi>=1.0")

    Returns:
        List with --no-binary arguments if package should be built from source, empty list otherwise
    """
    # Only force source builds on Linux (where we have library version issues)
    if platform.system() != "Linux":
        return []

    # Extract package name from requirement string (e.g., "cffi>=1.0" -> "cffi")
    match = re.match(r"^([a-zA-Z0-9_-]+)", str(requirement_name).strip())
    if not match:
        return []

    # ARMv7 CI uses piwheels for most packages; force sdists for native stacks piwheels
    # mis-builds for Bullseye / Bookworm lineages (see ``armv7_force_no_binary_package``).
    if is_linux_armv7_runner():
        if armv7_force_no_binary_package(match.group(1)):
            return ["--no-binary", match.group(1)]
        return []

    pkg_name = match.group(1).lower().replace("-", "_")

    if pkg_name in _force_no_binary_linux_normalized(_REPO_ROOT):
        return ["--no-binary", match.group(1)]
    return []


# Do not pass ``--no-binary`` for these in ``build_wheels_from_file --force-interpreter-binary``:
# legacy sdists, PyObjC, heavy Rust/maturin stacks, and ARMv7 CFFI-backed wheels where
# forced source builds fail under QEMU (libffi / glibc in pip's isolated build env).
FORCE_INTERPRETER_BINARY_SKIP_EXACT = frozenset(
    {
        canonicalize_name("argon2-cffi-bindings"),
        canonicalize_name("cryptography"),
        canonicalize_name("protobuf"),
        canonicalize_name("psutil"),
        canonicalize_name("pycryptodome"),
        canonicalize_name("pydantic-core"),
        canonicalize_name("pynacl"),
        canonicalize_name("rpds-py"),
        canonicalize_name("ruamel.yaml.clib"),
        canonicalize_name("tibs"),
        # setuptools names the limited-API module ``_binding.abi3-<platform>.so``.
        # CPython only imports ``_binding.abi3.so``, which is what the PyPI wheel ships.
        canonicalize_name("tree-sitter-c"),
    }
)


def force_interpreter_skip_package(canonical_dist_name: str) -> bool:
    if canonical_dist_name in FORCE_INTERPRETER_BINARY_SKIP_EXACT:
        return True
    return canonical_dist_name == "pyobjc" or canonical_dist_name.startswith("pyobjc-")


def get_cryptography_macos_intel_pip_wheel_args(requirement_name: str) -> list[str]:
    """``--no-binary cryptography`` on macOS Intel for 49+ (OpenSSL 4 sdist; no PyPI x86_64)."""
    if get_current_platform() != "macos_x86_64":
        return []
    line = str(requirement_name).strip()
    if not line:
        return []
    try:
        req = Requirement(line)
    except InvalidRequirement:
        return []
    if canonicalize_name(req.name) != canonicalize_name("cryptography"):
        return []
    if not cryptography_pin_needs_macos_intel_openssl4_sdist(req):
        return []
    return ["--no-binary", "cryptography"]


def bounded_pin_without_find_links_skip(
    req: Requirement,
    find_links_dir: Path | str = "downloaded_wheels",
) -> Tuple[bool, str]:
    """Defer bounded pins on Linux for packages that must not be built from sdists.

    Merged IDF requirements list ``cryptography<46.1`` before an unconstrained
    ``cryptography`` line. Until find-links has any wheel for the package, ``pip wheel``
    with ``--no-binary`` (see ``force_no_binary_linux.txt``) downloads an old maturin sdist
    and fails with ``BackendUnavailable`` on Python 3.8+.
    """
    if platform.system() != "Linux":
        return False, ""
    if not force_interpreter_skip_package(canonicalize_name(req.name)):
        return False, ""
    links = Path(find_links_dir)
    if not links.is_dir():
        return False, ""
    canonical = canonicalize_name(req.name)
    has_pkg_wheel = False
    for path in links.glob("*.whl"):
        parsed = parse_wheel_name(path.name)
        if parsed and parsed[0] == canonical:
            has_pkg_wheel = True
            break
    if has_pkg_wheel:
        return False, ""
    if not req.specifier:
        return False, ""
    has_upper = any(s.operator in ("<", "<=") for s in req.specifier)
    has_exact = any(s.operator == "==" for s in req.specifier)
    if has_upper and not has_exact:
        return (
            True,
            f"bounded pin for {req.name} without find-links wheel (avoid maturin sdist build)",
        )
    return False, ""


def _requirement_for_pip_download(req: Requirement) -> str:
    """Return ``name`` + ``specifier`` only; ``pip download`` rejects PEP 508 markers."""
    return f"{req.name}{req.specifier}"


def _find_links_versions_too_new_for_pin(versions: list[Version], req: Requirement) -> bool:
    """True when every find-links wheel is excluded by an upper bound (obsolete pin; skip sdist)."""
    if not req.specifier:
        return False
    oldest = min(versions)
    for spec in req.specifier:
        if spec.operator not in ("<", "<="):
            continue
        try:
            bound = Version(spec.version)
        except InvalidVersion:
            continue
        if spec.operator == "<" and oldest >= bound:
            return True
        if spec.operator == "<=" and oldest > bound:
            return True
    return False


def find_links_wheel_build_skip(
    req: Requirement,
    find_links_dir: Path | str = DEFAULT_WHEEL_DIR,
) -> Tuple[bool, str]:
    """Skip ``pip wheel`` when find-links already satisfies the pin or only an sdist would work.

    Merged IDF requirements can list several cryptography pins. Stage-1 may already have
    ``cryptography-47.0.0`` in ``downloaded_wheels`` while a later line says ``cryptography<45``.
    Pip then resolves an older sdist (maturin) and fails with ``BackendUnavailable``.

    When find-links wheels are older than a lower-bound pin (e.g. ``>=49`` with only 47 present),
    do **not** skip so pip can fetch a newer wheel from PyPI.
    """
    links = Path(find_links_dir)
    if not links.is_dir():
        return False, ""
    canonical = canonicalize_name(req.name)
    versions: list[Version] = []
    current_cp = (sys.version_info.major, sys.version_info.minor)
    for path in links.glob("*.whl"):
        parsed = parse_wheel_name(path.name)
        if not parsed or parsed[0] != canonical:
            continue
        try:
            _name, _version, _build, wheel_tags = parse_wheel_filename(path.name)
        except InvalidWheelFilename:
            continue
        compatible = False
        for tag in wheel_tags:
            if tag.interpreter == "py3" and tag.abi == "none":
                compatible = True
                break
            tag_cp = parse_cpython_interpreter_tag(tag.interpreter)
            if tag_cp and tag.abi == "abi3" and tag_cp <= current_cp:
                compatible = True
                break
            if tag_cp and tag.abi == tag.interpreter and tag_cp == current_cp:
                compatible = True
                break
        if not compatible:
            continue
        try:
            versions.append(Version(parsed[1]))
        except InvalidVersion:
            continue
    if not versions:
        return False, ""
    matching = [v for v in versions if req.specifier.contains(v, prereleases=True)]
    if matching:
        best = max(matching)
        return True, f"find-links already has {req.name} {best} matching {req.specifier}"
    # A second exact pin (another ESP-IDF release) is still built when a newer
    # wheel of the same package is already present. The same version skipped above.
    if _find_links_versions_too_new_for_pin(versions, req):
        newest = max(versions)
        return (
            True,
            f"find-links has {req.name} up to {newest} but none match {req.specifier}",
        )
    return False, ""


def find_links_has_reusable_wheel(
    req: Requirement,
    find_links_dir: Path | str = DEFAULT_WHEEL_DIR,
) -> bool:
    """Return whether find-links already has a universal or stable-ABI wheel for ``req``."""
    links = Path(find_links_dir)
    if not links.is_dir():
        return False
    canonical = canonicalize_name(req.name)
    for path in links.glob("*.whl"):
        try:
            name, version, _build, tags = parse_wheel_filename(path.name)
        except InvalidWheelFilename:
            continue
        if canonicalize_name(str(name)) != canonical or not req.specifier.contains(version, prereleases=True):
            continue
        if any((tag.interpreter == "py3" and tag.abi == "none") or tag.abi == "abi3" for tag in tags):
            return True
    return False


def get_pip_wheel_extra_args(requirement_name: str) -> list[str]:
    """Extra ``pip wheel`` CLI flags for packages with known CI build quirks.

    ``bleak-winrt`` 1.2.0 uses legacy ``scikit-build``, whose MSVC probe only accepts
    the compiler version band for the generator it tries (e.g. 1930–1949 for VS 2022).
    GHA ``windows-latest`` can expose VS 2025 (MSVC 19.50) by default, which fails that
    probe when building from the sdist under PEP 517 isolation. Use the host env
    (after ``setup-msvc-dev`` on ``windows-2022`` with VS 17.x) and ``--no-build-isolation``.
    """
    match = re.match(r"^([a-zA-Z0-9_.-]+)", str(requirement_name).strip())
    if not match:
        return []
    canonical = canonicalize_name(match.group(1))
    if platform.system() == "Windows" and canonical == canonicalize_name("bleak-winrt"):
        return ["--no-build-isolation"]
    if is_linux_armv7_runner() and canonical == canonicalize_name("cryptography"):
        # piwheels ships cryptography wheels; avoid re-wheeling cffi sdists (license metadata failure).
        return ["--no-deps"]
    return []


def _safe_text_for_stdout(text: str) -> str:
    """Avoid UnicodeEncodeError when printing pip/tool output on Windows (e.g. cp1252 console)."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    if encoding.lower() in ("utf-8", "utf8"):
        return text
    try:
        text.encode(encoding)
        return text
    except UnicodeEncodeError:
        return text.encode(encoding, errors="replace").decode(encoding, errors="replace")


def print_color(text: str, color: str = Fore.BLUE):
    """Print colored text specified by color argument based on colorama
    - default color BLUE
    """
    print(f"{color}", f"{_safe_text_for_stdout(text)}", Style.RESET_ALL)


def merge_requirements(requirement: Requirement, another_req: Requirement) -> Requirement:
    """Merges two requirements into one requirement."""
    new_ver_specifier = ""
    new_markers = ""
    if requirement.specifier and another_req.specifier:
        if not another_req.marker and (
            "==" not in str(requirement.specifier) and "!=" not in str(requirement.specifier)
        ):
            new_ver_specifier = f"{requirement.specifier},{another_req.specifier}"
        else:
            new_ver_specifier = another_req.specifier
    elif requirement.specifier and not another_req.specifier:
        new_ver_specifier = requirement.specifier
    elif not requirement.specifier and another_req.specifier:
        new_ver_specifier = another_req.specifier

    if requirement.marker and another_req.marker:
        new_markers = f"({requirement.marker}) and ({another_req.marker})"
    elif requirement.marker and not another_req.marker:
        new_markers = requirement.marker
    elif not requirement.marker and another_req.marker:
        new_markers = another_req.marker

    # construct new requirement
    new_requirement = Requirement(
        f"{requirement.name}{new_ver_specifier}" + (f"; {new_markers}" if new_markers else "")
    )

    return new_requirement


def parse_wheel_name(wheel_name: str) -> tuple[str, str] | None:
    """
    Parse wheel filename to extract package name and version.

    Uses packaging.utils.parse_wheel_filename for PEP 440–compliant parsing
    (epochs, local versions, post/dev releases, etc.).

    Returns:
        tuple: (canonical distribution name, version_str) or None if parsing fails
    """
    try:
        name, version, _build, _tags = parse_wheel_filename(wheel_name)
        return canonicalize_name(str(name)), str(version)
    except InvalidWheelFilename:
        return None


SDIST_ARCHIVE_SUFFIXES: tuple[str, ...] = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tar.zst",
    ".zip",
)

SDIST_REQUIREMENTS_FILE = "sdist_requirements.txt"

# ``packaging`` only parses ``.tar.gz`` / ``.zip``; other archive suffixes use this fallback.
_SDIST_FALLBACK_RE = re.compile(
    r"^(.+?)-(.+)\.(?:tar\.(?:gz|bz2|xz|zst)|zip)$",
    re.IGNORECASE,
)


def is_sdist_filename(filename: str) -> bool:
    lower = filename.lower()
    return any(lower.endswith(suffix) for suffix in SDIST_ARCHIVE_SUFFIXES)


def parse_sdist_filename(filename: str) -> tuple[str, str] | None:
    """Parse sdist archive name to ``(canonical_name, version_str)``."""
    try:
        name, version = _packaging_parse_sdist_filename(filename)
        return canonicalize_name(str(name)), str(version)
    except InvalidSdistFilename:
        pass
    match = _SDIST_FALLBACK_RE.match(filename)
    if not match:
        return None
    name_raw, version_raw = match.group(1), match.group(2)
    try:
        version = str(parse_version(version_raw))
    except InvalidVersion:
        return None
    return canonicalize_name(name_raw.replace("_", "-")), version


def parse_distribution_filename(filename: str) -> tuple[str, str] | None:
    """Parse a wheel or sdist filename to ``(canonical_name, version_str)``."""
    if filename.lower().endswith(".whl"):
        return parse_wheel_name(filename)
    if is_sdist_filename(filename):
        return parse_sdist_filename(filename)
    return None


def pep503_file_link(
    package_dir_name: str,
    filename: str,
    requires_python: Optional[str] = None,
) -> str:
    """Artifact link for per-project ``index.html`` pages (matches ``create_index_pages.py`` layout)."""
    href = f"/pypi/{package_dir_name}/{filename}"
    rp = (requires_python or "").strip()
    if rp:
        rp_attr = html.escape(rp, quote=True)
        return f'<a href="{href}" data-requires-python="{rp_attr}">{filename}</a><br/>'
    return f'<a href="{href}">{filename}</a><br/>'


def build_requires_python_map(
    filenames: list[str],
    fetcher: Any | None = None,
) -> dict[tuple[str, str], Optional[str]]:
    """Map ``(canonical_name, version)`` → PyPI ``Requires-Python`` for index page generation."""
    lookup = fetcher if fetcher is not None else fetch_pypi_release_requires_python
    unique: dict[tuple[str, str], None] = {}
    for fn in filenames:
        if fn == "index.html":
            continue
        parsed = parse_distribution_filename(fn)
        if parsed is not None:
            unique[parsed] = None
    return {key: lookup(key[0], key[1]) for key in unique}


def parse_requirement_lines(lines: list[str], *, source: str = "requirements") -> list[Requirement]:
    """Return safe PEP 508 requirements from downloaded text.

    Pip option lines are policy for the end-user index, not wheel-build input.
    Rejecting continuations, environment expansion, and direct URLs prevents
    downloaded text from changing pip's command-line behavior implicitly.
    """
    parsed: list[Requirement] = []
    for number, raw in enumerate(lines, 1):
        content = raw.split("#", 1)[0]
        if "\\" in content:
            raise ValueError(f"{source}:{number}: line continuations are not supported")
        line = content.strip()
        if not line or line.startswith("-"):
            continue
        if "${" in line:
            raise ValueError(f"{source}:{number}: environment expansion is not supported")
        try:
            # A few legacy ESP-IDF files use pip's ``and`` spelling between
            # version clauses; PEP 508 represents the same intersection with a comma.
            requirement_text, marker_separator, marker_text = line.partition(";")
            normalized_requirement = re.sub(r"\s+and\s+(?=[<>=!~])", ",", requirement_text)
            candidate = normalized_requirement + (f";{marker_text}" if marker_separator else "")
            requirement = Requirement(candidate)
        except InvalidRequirement as exc:
            raise ValueError(f"{source}:{number}: invalid requirement {line!r}") from exc
        if requirement.url is not None:
            raise ValueError(f"{source}:{number}: direct URLs are not supported")
        parsed.append(requirement)
    return parsed


def canonical_requirement_lines(lines: list[str], *, source: str) -> list[str]:
    return [str(requirement) for requirement in parse_requirement_lines(lines, source=source)]


def load_sdist_requirement_lines(path: Path | str = SDIST_REQUIREMENTS_FILE) -> list[Requirement]:
    """Load PEP 508 requirements from ``sdist_requirements.txt`` (empty if missing)."""
    req_path = Path(path)
    if not req_path.is_file():
        return []
    requirements: list[Requirement] = []
    for line in req_path.read_text(encoding="utf-8").splitlines():
        try:
            requirements.extend(parse_requirement_lines([line], source=str(req_path)))
        except ValueError:
            continue
    return requirements


def sdist_allowed_for_upload(
    dist_name: str,
    version_str: str,
    allowlist: list[Requirement],
) -> bool:
    """True when ``(dist_name, version_str)`` matches an allowlisted sdist requirement line."""
    if not allowlist:
        return False
    canonical = canonicalize_name(dist_name)
    try:
        version = parse_version(version_str)
    except InvalidVersion:
        return False
    for req in allowlist:
        if canonicalize_name(req.name) != canonical:
            continue
        if not req.specifier:
            return True
        if req.specifier.contains(version, prereleases=True):
            return True
    return False


def requirement_satisfied_by_filenames(
    filenames: Iterable[str],
    req: Requirement,
    *,
    wheels_only: bool = False,
    sdists_only: bool = False,
) -> bool:
    """True when any wheel/sdist filename satisfies ``req``."""
    for filename in filenames:
        lower = filename.lower()
        if wheels_only and not lower.endswith(".whl"):
            continue
        if sdists_only and not is_sdist_filename(filename):
            continue
        parsed = parse_distribution_filename(filename)
        if parsed is None:
            continue
        dist_name, version_str = parsed
        if canonicalize_name(dist_name) != canonicalize_name(req.name):
            continue
        try:
            version = parse_version(version_str)
        except InvalidVersion:
            continue
        if not req.specifier:
            return True
        if req.specifier.contains(version, prereleases=True):
            return True
    return False


def should_exclude_wheel(wheel_name: str, exclude_requirements: set) -> tuple[bool, str]:
    """
    Check if a wheel should be excluded based on exclude_list.yaml rules.

    Uses the interpreter that is running this check. An ``abi3`` tag names the
    oldest compatible Python, not the only one that can install the wheel.

    Args:
        wheel_name: The wheel filename (e.g., "requests-2.31.0-py3-none-any.whl")
        exclude_requirements: Set of Requirement objects from YAMLListAdapter

    Returns:
        tuple: (should_exclude: bool, reason: str)
    """
    parsed = parse_wheel_name(wheel_name)
    if not parsed:
        return False, ""

    canonical_name, wheel_version = parsed
    from yaml_list_adapter import is_excluded

    python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    if not is_excluded(canonical_name, wheel_version, get_current_platform(), python_version, exclude_requirements):
        return False, ""
    return True, f"matches exclude rule for {canonical_name}=={wheel_version}"


def get_wheel_python_version(wheel_name: str) -> str | None:
    """
    Extract Python version from wheel filename.

    Examples:
        - "pkg-1.0-cp311-cp311-linux.whl" -> "3.11"
        - "pkg-1.0-cp39-abi3-manylinux_2_31_armv7l.whl" -> "3.9"
        - "pkg-1.0-cp314t-cp314t-linux_x86_64.whl" -> "3.14"
        - "pkg-1.0-py3-none-any.whl" -> None (universal)
    """
    match = re.search(r"-cp(\d)(\d+)(?:t)?-", wheel_name)
    if match:
        return f"{match.group(1)}.{match.group(2)}"
    return None


def get_wheel_runner_platforms(wheel_name: str) -> list[str] | None:
    """Map wheel platform tags to the concrete runner platforms they serve."""
    try:
        _name, _version, _build, tags = parse_wheel_filename(wheel_name)
    except InvalidWheelFilename:
        return None
    platforms: set[str] = set()
    for tag in tags:
        pt = tag.platform
        if pt == "any":
            platforms.update(("windows", *LINUX_ARCHS, *MACOS_ARCHS))
        elif pt == "win32" or pt.startswith("win_"):
            platforms.add("windows")
        elif pt.startswith("macosx_"):
            if pt.endswith(("universal2", "universal")):
                platforms.update(MACOS_ARCHS)
            else:
                platforms.add("macos_arm64" if pt.endswith(("arm64", "arm64e")) else "macos_x86_64")
        elif "armv7l" in pt:
            platforms.add("linux_armv7")
        elif "aarch64" in pt:
            platforms.add("linux_arm64")
        elif "x86_64" in pt or pt.startswith("linux_") or pt.startswith("manylinux"):
            platforms.add("linux_x86_64")
    return list(platforms) if platforms else None


def _python_version_key(version: str) -> tuple[int, int] | None:
    """Return ``(major, minor)`` for a ``3.10``-style version string."""
    parts = version.split(".")
    if len(parts) < 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def _python_versions_wheel_serves(wheel_name: str, supported_python_versions: list[str] | None) -> list[str]:
    """Python versions this wheel can be installed on, within the supported set.

    ``py3-none-any`` serves every supported version. ``cpXY-abi3`` serves supported
    versions at or above the tag. ``cpXY-cpXY`` serves only that version.
    """
    candidates = supported_python_versions or [f"{sys.version_info.major}.{sys.version_info.minor}"]
    try:
        _name, _version, _build, tags = parse_wheel_filename(wheel_name)
    except InvalidWheelFilename:
        tagged = get_wheel_python_version(wheel_name)
        return [tagged] if tagged else list(candidates)

    universal = False
    floors: list[tuple[int, int]] = []
    exact: list[tuple[int, int]] = []
    for tag in tags:
        if tag.abi == "none" and tag.interpreter.startswith("py"):
            universal = True
            continue
        parsed = parse_cpython_interpreter_tag(tag.interpreter)
        if parsed is None:
            continue
        if tag.abi == "abi3":
            floors.append(parsed)
        elif tag.abi == tag.interpreter or tag.abi == f"{tag.interpreter}t":
            exact.append(parsed)
    if universal or (not floors and not exact):
        return list(candidates)

    served = [
        version
        for version in candidates
        if (key := _python_version_key(version)) is not None and (key in exact or any(key >= floor for floor in floors))
    ]
    if served:
        return served
    tagged = get_wheel_python_version(wheel_name)
    return [tagged] if tagged else list(candidates)


def _clears_versioned_upper_bound(specifier: SpecifierSet, version: str) -> bool:
    """True when ``specifier`` is an upper bound that this version is past.

    ``<2.35`` does not contain 2.41: the versioned rule already allows that release.
    A sibling rule with no version is then a build skip, not an index deletion.
    """
    if not specifier or specifier.contains(version, prereleases=True):
        return False
    return any(item.operator in ("<", "<=") for item in specifier)


def _excluded_for_index(
    name: str,
    version: str,
    platform_name: str,
    python_version: str,
    rules: set,
) -> bool:
    """Index check: a version past a versioned upper bound ignores empty-specifier rules."""
    from yaml_list_adapter import applicable_exclusion_rules

    applicable = applicable_exclusion_rules(name, platform_name, python_version, rules)
    if any(_clears_versioned_upper_bound(requirement.specifier, version) for requirement in applicable):
        applicable = [requirement for requirement in applicable if requirement.specifier]
    return any(
        not requirement.specifier or requirement.specifier.contains(version, prereleases=True)
        for requirement in applicable
    )


def should_exclude_wheel_s3(
    wheel_name: str,
    exclude_requirements: set,
    supported_python_versions: list[str] | None = None,
) -> tuple[bool, str]:
    """
    Check if a wheel on the index matches an exclude rule for every interpreter it serves.

    A universal wheel or ``abi3`` wheel is a violation only when every supported
    Python it can be installed on, on each platform tag it carries, is excluded.
    An exact ``cpXY`` wheel is checked for that Python only.

    An empty-specifier rule is ignored for this check when a versioned upper bound
    for the same package and Python already allows the wheel version.

    Args:
        wheel_name: The wheel filename
        exclude_requirements: Positive exclude requirements from ``load_exclude_rules``
        supported_python_versions: Supported CPython versions. Universal and ``abi3``
            wheels are judged against this list. If None, only the running interpreter
            is considered.

    Returns:
        tuple: (should_exclude: bool, reason: str)
    """
    parsed = parse_wheel_name(wheel_name)
    if not parsed:
        return False, ""

    canonical_name, wheel_version = parsed
    wheel_platforms = get_wheel_runner_platforms(wheel_name) or [get_current_platform()]
    python_versions = [
        version for version in _python_versions_wheel_serves(wheel_name, supported_python_versions) if version
    ]
    if not python_versions:
        return False, ""
    for platform_name in wheel_platforms:
        for python_version in python_versions:
            if not _excluded_for_index(
                canonical_name,
                wheel_version,
                platform_name,
                python_version,
                exclude_requirements,
            ):
                return False, ""
    return True, f"matches exclude rule for {canonical_name}=={wheel_version}"
