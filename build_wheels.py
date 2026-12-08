#
# SPDX-FileCopyrightText: 2023-2024 Espressif Systems (Shanghai) CO LTD
#
# SPDX-License-Identifier: Apache-2.0
#
import json
import os
import platform
import re
import sys

from typing import Dict
from typing import List
from typing import Optional
from typing import Set
from typing import Tuple
from typing import Union
from urllib.parse import urlsplit

import requests

try:
    import tomllib
except ImportError:  # Python < 3.11 does not have tomllib built-in module
    import tomli as tomllib

from colorama import Fore
from packaging.markers import UndefinedComparison
from packaging.markers import UndefinedEnvironmentName
from packaging.requirements import InvalidRequirement
from packaging.requirements import Requirement
from packaging.utils import InvalidWheelFilename
from packaging.utils import canonicalize_name
from packaging.utils import parse_wheel_filename
from packaging.version import InvalidVersion
from packaging.version import Version

from _helper_functions import armv7_force_no_binary_package
from _helper_functions import armv7_pip_wheel_subprocess_env
from _helper_functions import armv7_rebuild_instead_of_find_links_skip
from _helper_functions import bounded_pin_without_find_links_skip
from _helper_functions import filter_requirements_by_pypi_requires_python
from _helper_functions import find_links_has_reusable_wheel
from _helper_functions import find_links_wheel_build_skip
from _helper_functions import force_interpreter_skip_package
from _helper_functions import get_cryptography_macos_intel_pip_wheel_args
from _helper_functions import get_current_platform
from _helper_functions import get_no_binary_args
from _helper_functions import get_pip_wheel_extra_args
from _helper_functions import is_linux_armv7_runner
from _helper_functions import macos_intel_cryptography_rebuild_instead_of_find_links_skip
from _helper_functions import merge_requirements
from _helper_functions import parse_requirement_lines
from _helper_functions import print_color
from _helper_functions import pypi_pinned_release_is_pure_python
from _helper_functions import pypi_requires_python_preflight_skip
from _helper_functions import remove_find_links_wheels_for_package
from emit_sdist_requirements import SDIST_REQUIREMENTS_FILE
from emit_sdist_requirements import compute_sdist_requirements
from emit_sdist_requirements import write_sdist_requirements_file
from idf_branch_resolve import branch_targets_current_interpreter
from idf_branch_resolve import resolve_branches
from wheel_compat_policy import mirror_pypi_manylinux228_wheel
from wheel_compat_policy import pip_wheel_or_mirror_success
from wheel_compat_policy import prune_ci_macos_newer_than_pypi_mirror
from wheel_compat_policy import run_pip_wheel
from yaml_list_adapter import YAMLListAdapter
from yaml_list_adapter import applicable_exclusion_rules
from yaml_list_adapter import is_excluded
from yaml_list_adapter import load_exclude_rules
from yaml_list_adapter import wholly_excluded_names

# GLOBAL VARIABLES
# URL to fetch IDF branches from
IDF_BRANCHES_URL = "https://api.github.com/repos/espressif/esp-idf/branches?protected=true&per_page=100"
# URL to download constraints file from (vX.Y.txt part is auto-completed)
IDF_CONSTRAINTS_URL = "https://dl.espressif.com/dl/esp-idf/espidf.constraints."
# URL for IDF 'resources' root directory for requirements paths
IDF_RESOURCES_URL = "https://raw.githubusercontent.com/espressif/esp-idf/"
# URL for IDF master CMAKE version file
IDF_MASTER_VERSION_URL = f"{IDF_RESOURCES_URL}master/tools/cmake/version.cmake"
# URL for esptool pyproject.toml file
ESPTOOL_PYPROJECT_URL = "https://raw.githubusercontent.com/espressif/esptool/master/pyproject.toml"

# Minimal IDF release version to take requirements from (v{MAJOR}.{MINOR})
# Requirements from all release branches and master equal or above this will be considered
# Specified in Github variables
MIN_IDF_MAJOR_VERSION: int = int(os.environ.get("MIN_IDF_MAJOR_VERSION", "5"))
MIN_IDF_MINOR_VERSION: int = int(os.environ.get("MIN_IDF_MINOR_VERSION", "0"))

# GH token for the authenticated requests to extend the limit
GH_TOKEN: str = os.environ.get("GH_TOKEN", "")

# Authentication header
AUTH_HEADER: Dict[str, str] = {"content-type": "application/json"}

# Network timeouts for GitHub raw/API and CDN fetches (seconds); override in CI if needed
REQUEST_TIMEOUT = float(os.environ.get("REQUEST_TIMEOUT", "60"))
REQUEST_RETRIES = int(os.environ.get("REQUEST_RETRIES", "3"))


def _requests_get(url: str, *, context: str = "") -> requests.Response:
    """GET with configurable timeout and retries for flaky remote hosts."""
    last_exc: Optional[requests.RequestException] = None
    for attempt in range(1, REQUEST_RETRIES + 1):
        try:
            headers = dict(AUTH_HEADER)
            if urlsplit(url).hostname == "api.github.com" and GH_TOKEN:
                headers["authorization"] = f"Bearer {GH_TOKEN}"
            return requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < REQUEST_RETRIES:
                label = context or url
                print_color(f"{label}: {exc} — retry {attempt}/{REQUEST_RETRIES}", Fore.YELLOW)
    assert last_exc is not None
    raise last_exc


print(
    f"ENV variables: IDF v{MIN_IDF_MAJOR_VERSION}.{MIN_IDF_MINOR_VERSION}"
    f" -- grater or equal release and master branches will be considered"
)


def check_response(response: requests.Response, warning: str, exit_on_wrong: bool = False) -> bool:
    """Print warning or exit the script when response code is not correct"""
    if response.status_code == 200:
        return True
    if exit_on_wrong:
        raise SystemExit(f"{warning}\n{response.text}")
    print_color(f"{warning}\n", Fore.LIGHTRED_EX)
    return False


# ESP-IDF branches list
def fetch_idf_branches() -> List[str]:
    """Fetch IDF branches from URL specified in global variables"""
    try:
        res = _requests_get(IDF_BRANCHES_URL, context="Failed to fetch ESP-IDF branches")
    except requests.RequestException as exc:
        raise SystemExit(f"Failed to fetch ESP-IDF branches.\n{exc}") from exc
    if check_response(res, "Failed to fetch ESP-IDF branches.", True):
        return [branch["name"] for branch in res.json()]
    return []


def get_used_idf_branches(idf_repo_branches: List[str]) -> List[str]:
    """Take only IDF master and release branches, only equal or grater version specified in Github variables"""
    idf_branches: List[str] = []
    for branch in idf_repo_branches:
        idf_release = re.match(r"release/v(\d+)\.(\d+)", branch)

        if not idf_release:
            continue

        idf_major, idf_minor = map(int, idf_release.groups())

        if (idf_major, idf_minor) < (MIN_IDF_MAJOR_VERSION, MIN_IDF_MINOR_VERSION):
            continue

        idf_branches.append(branch)

    idf_branches.append("master")
    return idf_branches


# Constraints files versions list
def _idf_version_from_cmake() -> Optional[dict]:
    """Get IDF master branch version from version.cmake"""
    res = _requests_get(IDF_MASTER_VERSION_URL, context="Failed to get master version of IDF from CMAKE")
    if check_response(res, "Failed to get master version of IDF from CMAKE."):
        regex = re.compile(r"^\s*set\s*\(\s*IDF_VERSION_([A-Z]{5})\s+(\d+)")
        lines = res.text.splitlines()

        idf_master_ver: dict = {}
        for line in lines:
            ver = regex.match(line)
            if ver:
                idf_master_ver[ver.group(1)] = ver.group(2)
        return idf_master_ver
    return None


def get_constraints_versions(idf_branches: List[str]) -> List[Optional[str]]:
    """From desired branches passed in get constraints files versions list
    - when branch is not 'release' (without version) it is supposed to be 'master'
    and auto version mechanism is applied if not specified in Github variables or manual workflow not to
    """
    idf_constraints: List[Optional[str]] = []

    for branch in idf_branches:
        # Handle release branches
        if "release/" in branch:
            idf_constraints.append(branch.split("release/")[1])
            continue

        # Handle master branch
        idf_master_ver = _idf_version_from_cmake()

        # when IDF version not set correctly and CMAKE version for master is not downloaded
        if idf_master_ver is None:
            idf_constraints.append(None)
            continue

        if idf_master_ver is not None:
            next_master_version = f"v{idf_master_ver['MAJOR']}.{idf_master_ver['MINOR']}"
            idf_constraints.append(next_master_version)

    return idf_constraints


# Constraint lines, including the generated UPPER BOUNDS block, are inputs to the
# per-release pip solve. They are not packages to build. The wheel list is the
# exact pins from that solve. Pip CLI options in downloaded files are ignored
# for both dry-run resolution and wheel building.


# --- Download all requirements from all the branches requirements and constraints files --- #
def _download_branch_requirements(branch: str, idf_requirements_json: dict) -> List[str]:
    """Download requirements files for all groups specified in IDF requirements.JSON"""
    print_color(f"---------- ESP-IDF BRANCH {branch} ----------")
    requirements_txt: List[str] = []

    for feature in idf_requirements_json["features"]:
        res = _requests_get(
            f"{IDF_RESOURCES_URL}{branch}/{feature['requirement_path']}",
            context=f"Failed to download feature (requirement group) '{feature['name']}'",
        )
        if check_response(res, f"Failed to download feature (requirement group) '{feature['name']}'"):
            requirements_txt += res.text.splitlines()
            print(f"Added ESP-IDF {feature['name']} requirements")

    return requirements_txt


def _download_esptool_requirements() -> List[str]:
    """Download esptool requirements from pyproject.toml file"""
    requirements_txt: List[str] = []
    res = _requests_get(ESPTOOL_PYPROJECT_URL, context="Failed to download esptool pyproject.toml file")
    if check_response(res, "Failed to download esptool pyproject.toml file"):
        pyproject_content = tomllib.loads(res.text)
        esptool_deps = pyproject_content.get("project", {}).get("dependencies", [])
        requirements_txt += [dep for dep in esptool_deps if dep not in requirements_txt]
        print("Added esptool requirements")
    return requirements_txt


def _download_branch_constraints(constraint_file_url: str, branch, idf_constraint: Optional[str]) -> List[str]:
    """Download constraints file for specific branch.

    A release branch with a known constraint version fails the job when the file
    is missing. Master (and any other non-release branch) resolves without
    constraints instead, including when the version is ``None``.
    """
    if not idf_constraint:
        return []
    res = _requests_get(
        constraint_file_url,
        context=f"Failed to download ESP-IDF constraints file {idf_constraint} for branch {branch}",
    )
    warning = f"Failed to download ESP-IDF constraints file {idf_constraint} for branch {branch}"
    if check_response(res, warning):
        print(f"Added ESP-IDF constraints file {idf_constraint} for branch {branch}")
        return res.text.splitlines()
    if "release/" in branch:
        raise SystemExit(warning)
    print_color(
        f"Skipping constraints for {branch} ({idf_constraint}); resolving that branch without them",
        Fore.YELLOW,
    )
    return []


def _add_into_requirements(requirements_txt: List[str]) -> Set[Requirement]:
    """Create set of requirements from downloaded lines of requirements
    - set is used to prevent duplicates
    """
    return set(parse_requirement_lines(requirements_txt, source="ESP-IDF requirements"))


def _with_esptool_group(branches: List[dict], esptool_lines: List[str]) -> List[dict]:
    """Solve esptool once, against no ESP-IDF constraint file."""
    records = [
        {
            "branch": item["branch"],
            "idf_major": item.get("idf_major"),
            "requirements": list(item["requirements"]),
            "constraints": list(item["constraints"]),
        }
        for item in branches
    ]
    if esptool_lines and records:
        records.append(
            {
                "branch": "esptool",
                "idf_major": None,
                "requirements": list(esptool_lines),
                "constraints": [],
                "external_dependency_group": True,
            }
        )
    return records


def collect_idf_inputs(
    idf_branches: List[str], idf_constraints: List[Optional[str]], make_txt_file: bool = False
) -> Tuple[Set[Requirement], List[dict]]:
    """Download each release and return ``(requirement set, branch records)``.

    The set is requirement lines only, for the sdist listing. Constraint lines,
    including the generated UPPER BOUNDS block, stay on the branch record and are
    passed to pip with ``-c``. Esptool is one extra record, not copied onto every release.
    """
    branches: List[dict] = []
    requirements_txt: List[str] = []
    esptool_lines = _download_esptool_requirements()

    for i, branch in enumerate(idf_branches):
        idf_requirements_json_url = f"{IDF_RESOURCES_URL}{branch}/tools/requirements.json"
        constraint_version = idf_constraints[i]
        constraint_file_url = (
            f"https://dl.espressif.com/dl/esp-idf/espidf.constraints.{constraint_version}.txt"
            if constraint_version
            else ""
        )

        res = _requests_get(
            idf_requirements_json_url,
            context=f"Failed to download requirements JSON for branch {branch}",
        )
        if not check_response(res, f"\nFailed to download requirements JSON for branch {branch}"):
            continue

        idf_requirements_json = json.loads(res.content)

        requirement_lines = _download_branch_requirements(branch, idf_requirements_json)
        constraint_lines = _download_branch_constraints(constraint_file_url, branch, constraint_version)
        branches.append(
            {
                "branch": branch,
                "idf_major": int(constraint_version.lstrip("v").split(".", 1)[0])
                if constraint_version and constraint_version.lstrip("v").split(".", 1)[0].isdigit()
                else None,
                "requirements": requirement_lines,
                "constraints": constraint_lines,
            }
        )
        requirements_txt += requirement_lines
    requirements_txt += esptool_lines
    branches = _with_esptool_group(branches, esptool_lines)

    if make_txt_file:
        # Requirement lines only. Constraint caps are applied during the solve.
        with open("requirements.txt", "w") as f:
            f.write("\n".join(requirements_txt))

    return _add_into_requirements(requirements_txt), branches


def assemble_requirements(
    idf_branches: List[str], idf_constraints: List[Optional[str]], make_txt_file: bool = False
) -> Set[Requirement]:
    """Requirement set for the sdist listing. Does not include constraint caps."""
    requirements, _branches = collect_idf_inputs(idf_branches, idf_constraints, make_txt_file)
    return requirements


def exclude_from_requirements(
    assembled_requirements: set, exclude_list: Union[set, tuple], print_requirements: bool = True
) -> set:
    """Exclude packages defined in exclude_list from assembled requirements
    - print_requirements = true will print the changes
    """
    new_assembled_requirements = set()
    not_in_exclude = []
    if print_requirements:
        print_color("---------- REQUIREMENTS ----------")

    for requirement in assembled_requirements:
        printed = False
        for req_to_exclude in exclude_list:
            # Use canonical name comparison to handle dots vs underscores (ruamel.yaml.clib vs ruamel_yaml_clib)
            if canonicalize_name(req_to_exclude.name) != canonicalize_name(requirement.name):
                not_in_exclude.append(True)
            else:
                if not req_to_exclude.specifier and not req_to_exclude.marker:
                    # Delete requirement
                    if print_requirements:
                        print_color(f"-- {requirement}", Fore.RED)
                    continue

                # Merge requirement and requirement_from_exclude list
                new_requirement = merge_requirements(requirement, req_to_exclude)
                new_assembled_requirements.add(new_requirement)

                if print_requirements:
                    if not printed:
                        print_color(f"-- {requirement}", Fore.RED)
                        printed = True
                    print_color(f"++ {new_requirement}", Fore.GREEN)

        # Add back unchanged requirement
        if len(not_in_exclude) == len(exclude_list):
            if print_requirements:
                print(str(requirement))
            new_assembled_requirements.add(requirement)

        not_in_exclude.clear()

    if print_requirements:
        print_color("---------- END OF REQUIREMENTS ----------")

    return new_assembled_requirements


def _exact_version(requirement: Requirement) -> Optional[str]:
    """Return the version of a concrete ``name==version`` requirement.

    A PEP 440 wildcard such as ``==0.13.*`` is not a concrete pin. It has to be
    solved to a real version before exclusion checks or ``--no-deps`` builds.
    """
    specs = list(requirement.specifier)
    if len(specs) != 1 or specs[0].operator != "==":
        return None
    version = str(specs[0].version)
    try:
        Version(version)
    except InvalidVersion:
        return None
    return version


def _marker_applies(marker, env) -> bool:
    if marker is None:
        return True
    if env is None:
        return bool(marker.evaluate())
    return bool(marker.evaluate(env))


def _merged_allows_exact_version(merged: set, version: str, env) -> bool:
    """True when the exclude merge still accepts ``version`` on this interpreter."""
    for requirement in merged:
        if not _marker_applies(requirement.marker, env):
            continue
        if not requirement.specifier or requirement.specifier.contains(version):
            return True
    return False


def retain_exact_pins(pins: set, exclude_list: Union[set, tuple], print_requirements: bool = True, env=None) -> set:
    """Drop pins the exclude list rejects. Survivors stay ``name==version``.

    Exact pins are checked directly against the source YAML rules. The legacy
    Requirement-set path remains for callers outside the wheel pipeline.
    """
    kept: Set[Requirement] = set()
    if print_requirements:
        print_color("---------- REQUIREMENTS ----------")
    direct_rules = exclude_list if getattr(exclude_list, "by_platform", None) is not None else ()
    platform = (
        str(env.get("sys_platform")) if isinstance(env, dict) and env.get("sys_platform") else get_current_platform()
    )
    python_version = (
        str(env.get("python_version"))
        if isinstance(env, dict) and env.get("python_version")
        else f"{sys.version_info.major}.{sys.version_info.minor}"
    )
    for pin in pins:
        version = _exact_version(pin)
        if direct_rules and version is not None:
            if is_excluded(pin.name, version, platform, python_version, direct_rules):
                if print_requirements:
                    print_color(f"-- {pin}", Fore.RED)
                continue
            kept_pin = Requirement(f"{pin.name}=={version}")
            kept.add(kept_pin)
            if print_requirements:
                print(str(kept_pin))
            continue
        if version is None:
            kept.update(exclude_from_requirements({pin}, exclude_list, print_requirements=False))
            continue
        merged = exclude_from_requirements({pin}, exclude_list, print_requirements=False)
        if _merged_allows_exact_version(merged, version, env):
            kept_pin = Requirement(f"{pin.name}=={version}")
            kept.add(kept_pin)
            if print_requirements:
                print(str(kept_pin))
        elif print_requirements:
            print_color(f"-- {pin}", Fore.RED)
    if print_requirements:
        print_color("---------- END OF REQUIREMENTS ----------")
    return kept


def _force_interpreter_no_binary_args(requirement: Requirement, force_interpreter: bool) -> List[str]:
    if not force_interpreter or platform.system() != "Linux":
        return []
    if force_interpreter_skip_package(canonicalize_name(requirement.name)):
        return []
    # abi3 / older cp wheels are the reason to rebuild. A pure-Python release is already
    # the right artifact for this interpreter, and its sdist often needs a backend that
    # ``--no-build-isolation`` does not have installed.
    version = _exact_version(requirement)
    if version and pypi_pinned_release_is_pure_python(requirement.name, version):
        print_color(
            f"-- keep PyPI wheel for {requirement.name}=={version} (pure Python release)",
            Fore.YELLOW,
        )
        return []
    return ["--no-binary", requirement.name]


def build_one(requirement_line: str, *, force_interpreter: bool = False, no_deps: bool = False) -> str:
    """Build one requirement and return ``succeeded``, ``failed``, or ``skipped``."""
    try:
        parsed = parse_requirement_lines([requirement_line], source="build_one")
        if len(parsed) != 1:
            return "failed"
        requirement = parsed[0]
    except (InvalidRequirement, ValueError):
        return "failed"

    skip, reason = pypi_requires_python_preflight_skip(requirement)
    if skip:
        print_color(f"-- skip {requirement_line} ({reason})", Fore.YELLOW)
        return "skipped"

    skip, reason = bounded_pin_without_find_links_skip(requirement)
    if skip:
        print_color(f"-- skip {requirement_line} ({reason})", Fore.YELLOW)
        return "skipped"

    if (
        not force_interpreter
        or force_interpreter_skip_package(canonicalize_name(requirement.name))
        or find_links_has_reusable_wheel(requirement)
    ):
        skip, reason = find_links_wheel_build_skip(requirement)
        if skip and not armv7_rebuild_instead_of_find_links_skip(requirement.name, reason):
            if macos_intel_cryptography_rebuild_instead_of_find_links_skip(requirement, reason):
                print_color(
                    f"-- rebuild {requirement} on macOS Intel ({reason}; newer PyPI sdist needed)",
                    Fore.CYAN,
                )
            else:
                print_color(f"-- skip {requirement} ({reason})", Fore.YELLOW)
                prune_ci_macos_newer_than_pypi_mirror()
                return "skipped"

    if is_linux_armv7_runner() and armv7_force_no_binary_package(requirement.name):
        removed = remove_find_links_wheels_for_package(requirement.name, requirement=requirement)
        if removed:
            print_color(
                f"-- removed {removed} find-links wheel(s) for {requirement.name} (ARMv7 sdist rebuild)",
                Fore.YELLOW,
            )

    # A PyPI manylinux wheel for an older glibc is the published artifact. Downloading it
    # first skips the Ubuntu source build whose linux_/manylinux_2_34 wheel would be discarded.
    # Stage 2 passes no_deps for exact pins; their dependencies are separate lines.
    if no_deps and mirror_pypi_manylinux228_wheel(str(requirement)):
        prune_ci_macos_newer_than_pypi_mirror()
        return "succeeded"

    extra = (
        get_no_binary_args(requirement)
        + get_cryptography_macos_intel_pip_wheel_args(str(requirement))
        + get_pip_wheel_extra_args(str(requirement))
        + _force_interpreter_no_binary_args(requirement, force_interpreter)
    )
    if no_deps:
        extra.append("--no-deps")
    out = run_pip_wheel(str(requirement), extra, env=armv7_pip_wheel_subprocess_env(str(requirement)))
    print(out.stdout.decode("utf-8", errors="replace"))
    if out.stderr:
        print_color(out.stderr.decode("utf-8", errors="replace"), Fore.RED)
    # With no_deps the mirror was already attempted above. Otherwise pip wheel builds the
    # dependency closure first, and the mirror then replaces the requirement's own CI wheel.
    return (
        "succeeded" if pip_wheel_or_mirror_success(str(requirement), out.returncode, mirror=not no_deps) else "failed"
    )


def build_wheels(requirements: set, no_deps: bool = False) -> dict:
    """Build Python wheels
    - 'failed' - failed wheels counter
    - 'succeeded' - succeeded wheels counter
    """
    stats = {"failed": 0, "succeeded": 0, "skipped": 0}
    for requirement in requirements:
        stats[build_one(str(requirement), no_deps=no_deps)] += 1
    return stats


def get_python_dependent_wheels(wheel_dir: str, requirements: Optional[Set]) -> set:
    """Record CPython wheels whose name and version ``requirements`` allows.

    The result is ``name==version`` from the filename. A ``python_version`` marker
    is not copied. A wheel left from another run is ignored unless one of
    ``requirements`` allows that version. ``requirements=None`` records every
    CPython wheel in the directory.
    """
    by_name: Dict[str, List[Requirement]] = {}
    for requirement in requirements or set():
        by_name.setdefault(canonicalize_name(requirement.name), []).append(requirement)

    dependent_requirements_set: Set[Requirement] = set()
    if not os.path.isdir(wheel_dir):
        return dependent_requirements_set

    for wheel in os.listdir(wheel_dir):
        if not wheel.endswith(".whl"):
            continue
        try:
            raw_name, version, _build, tags = parse_wheel_filename(wheel)
        except InvalidWheelFilename:
            continue
        if not any(tag.interpreter.startswith("cp") for tag in tags):
            continue
        name = canonicalize_name(str(raw_name))
        allowed = by_name.get(name, [])
        version_ok = requirements is None or any(
            not requirement.specifier or requirement.specifier.contains(str(version), prereleases=True)
            for requirement in allowed
        )
        if not version_ok:
            continue
        dependent_requirements_set.add(Requirement(f"{name}=={version}"))

    return dependent_requirements_set


def _without_wholly_excluded(
    requirements: Set[Requirement],
    exclude_rules: Union[set, tuple],
) -> Set[Requirement]:
    """Drop packages that ``exclude_list.yaml`` excludes with no version or marker."""
    blocked = wholly_excluded_names(exclude_rules)
    return {requirement for requirement in requirements if canonicalize_name(requirement.name) not in blocked}


def _pin_markers_for_other_interpreters(pins: Set[Requirement], branches: List[dict]) -> Set[Requirement]:
    """Keep newer-Python constraint markers attached to deferred exact pins."""
    constraints_by_name: Dict[str, List[Requirement]] = {}
    for branch in branches:
        for constraint in parse_requirement_lines(
            branch.get("constraints", []),
            source=f"{branch['branch']} deferred constraints",
        ):
            if constraint.marker is not None:
                constraints_by_name.setdefault(canonicalize_name(constraint.name), []).append(constraint)

    marked: Set[Requirement] = set()
    for pin in pins:
        version = _exact_version(pin)
        if version is None:
            marked.add(pin)
            continue
        markers = [
            str(constraint.marker)
            for constraint in constraints_by_name.get(canonicalize_name(pin.name), [])
            if constraint.specifier.contains(version, prereleases=True)
        ]
        if markers:
            marker = " or ".join(f"({item})" for item in sorted(set(markers)))
            marked.add(Requirement(f"{pin.name}=={version}; {marker}"))
        else:
            marked.add(Requirement(f"{pin.name}=={version}"))
    return marked


def requirements_for_other_interpreters(
    branches: List[dict],
    exclude_rules: Union[set, tuple] = (),
) -> Set[str]:
    """Lines this interpreter did not solve, for a later Python to resolve.

    An unsolved branch contributes every requirement line. A solved branch
    contributes requirement and marker-bearing constraint lines whose marker
    does not match this interpreter. Unversioned constraints are supplied to
    the resolver through ``idf_inputs.json`` instead of becoming build targets.
    A package excluded with no version or marker is not forwarded.
    """
    blocked = wholly_excluded_names(exclude_rules)
    platform = get_current_platform()
    python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    lines: Set[str] = set()
    for branch in branches:
        parsed = parse_requirement_lines(
            branch["requirements"],
            source=f"{branch['branch']} dependent requirements",
        )
        parsed = [requirement for requirement in parsed if canonicalize_name(requirement.name) not in blocked]
        if not branch_targets_current_interpreter(branch["branch"], branch.get("idf_major")):
            lines.update(str(requirement) for requirement in parsed)
        else:
            for requirement in parsed:
                if requirement.marker is not None:
                    try:
                        applies = _marker_applies(requirement.marker, None)
                    except (UndefinedComparison, UndefinedEnvironmentName):
                        applies = False
                    if not applies:
                        lines.add(str(requirement))
                        continue
                applicable = applicable_exclusion_rules(
                    requirement.name,
                    platform,
                    python_version,
                    exclude_rules,
                )
                if not applicable:
                    continue
                version = _exact_version(requirement)
                if version is None:
                    lines.add(str(requirement))
                elif any(
                    not rule.specifier or rule.specifier.contains(version, prereleases=True) for rule in applicable
                ):
                    lines.add(requirement.name)
        for constraint in parse_requirement_lines(
            branch.get("constraints", []),
            source=f"{branch['branch']} dependent constraints",
        ):
            if constraint.marker is None:
                continue
            if canonicalize_name(constraint.name) not in blocked:
                lines.add(str(constraint))
    return lines


def constraint_requirements_for_sdist(
    branches: List[dict],
    exclude_rules: Union[set, tuple] = (),
) -> Set[Requirement]:
    """Expose branch constraint names to the index sdist policy."""
    requirements: Set[Requirement] = set()
    for branch in branches:
        requirements.update(
            parse_requirement_lines(
                branch.get("constraints", []),
                source=f"{branch['branch']} sdist constraints",
            )
        )
    return _without_wholly_excluded(requirements, exclude_rules)


def main() -> int:
    """Builds Python wheels for ESP-IDF dependencies for master and release branches
    grater or equal to specified"""

    idf_repo_branches = fetch_idf_branches()
    idf_branches = get_used_idf_branches(idf_repo_branches)
    print(f"ESP-IDF branches to be downloaded requirements for:\n{idf_branches}\n")

    idf_constraints = get_constraints_versions(idf_branches)
    print(f"ESP-IDF constrains files versions to be downloaded requirements for:\n{idf_constraints}\n")

    requirements, branches = collect_idf_inputs(idf_branches, idf_constraints, True)
    if get_current_platform() == "linux_x86_64":
        with open("idf_inputs.json", "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "branches": branches,
                    "supported_python": os.environ.get("SUPPORTED_PYTHON", ""),
                },
                handle,
                indent=2,
            )

    exclude_list = load_exclude_rules("exclude_list.yaml", current_platform=get_current_platform())
    pins = resolve_branches(branches, exclude_rules=exclude_list)
    with open("resolved_pins.txt", "w", encoding="utf-8") as handle:
        handle.write("\n".join(sorted(str(pin) for pin in pins)) + "\n")

    # Include the solved dependency closure so constrained transitive packages
    # and exact versions excluded on one platform still get index sdists.
    if get_current_platform() == "linux_x86_64":
        sdist_inputs = _without_wholly_excluded(
            requirements | pins | constraint_requirements_for_sdist(branches, exclude_list),
            exclude_list,
        )
        sdist_reqs = compute_sdist_requirements(sdist_inputs)
        sdist_count = write_sdist_requirements_file(SDIST_REQUIREMENTS_FILE, sdist_reqs)
        print_color("---------- SDIST REQUIREMENTS (index fallback) ----------")
        print_color(f"Packages needing sdist on index: {sdist_count}", Fore.CYAN)
        print_color("---------- END SDIST REQUIREMENTS ----------")

    after_exclude_requirements = retain_exact_pins(pins, exclude_list)
    after_exclude_requirements = filter_requirements_by_pypi_requires_python(after_exclude_requirements)

    include_list = YAMLListAdapter("include_list.yaml").requirements
    include_list = filter_requirements_by_pypi_requires_python(include_list)
    print_color("---------- ADDITIONAL REQUIREMENTS ----------")
    for req in include_list:
        print(req)
    print_color("---------- END OF ADDITIONAL REQUIREMENTS ----------")

    # Pinned wheels first, so a later include-list build can reuse them from find-links
    # instead of resolving a second version of the same dependency.
    print_color("---------- BUILD WHEELS ----------")
    standard_whl = build_wheels(after_exclude_requirements, no_deps=True)
    failed_wheels = standard_whl["failed"]
    succeeded_wheels = standard_whl["succeeded"]
    skipped_wheels = standard_whl.get("skipped", 0)

    print_color("---------- BUILD ADDITIONAL WHEELS ----------")
    additional_whl = build_wheels(include_list)
    failed_wheels += additional_whl["failed"]
    succeeded_wheels += additional_whl["succeeded"]
    skipped_wheels += additional_whl.get("skipped", 0)

    print_color("---------- STATISTICS ----------")
    print_color(f"Succeeded {succeeded_wheels} wheels", Fore.GREEN)
    print_color(f"Failed {failed_wheels} wheels", Fore.RED)
    if skipped_wheels:
        print_color(f"Skipped {skipped_wheels} wheels (find-links)", Fore.YELLOW)

    if failed_wheels != 0:
        raise SystemExit("One or more wheels failed to build")

    print_color("---------- PYTHON VERSION DEPENDENT ----------")
    dependent_wheels = get_python_dependent_wheels(
        f"{os.path.curdir}{(os.sep)}downloaded_wheels",
        after_exclude_requirements | include_list,
    )
    dependent_wheels.update(
        get_python_dependent_wheels(
            f"{os.path.curdir}{(os.sep)}downloaded_wheels",
            None,
        )
    )
    dependent_wheels = _without_wholly_excluded(retain_exact_pins(dependent_wheels, exclude_list), exclude_list)
    dependent_wheels = _pin_markers_for_other_interpreters(dependent_wheels, branches)
    dependent_lines = {str(wheel) for wheel in dependent_wheels}
    dependent_lines.update(requirements_for_other_interpreters(branches, exclude_list))
    with open("dependent_requirements.txt", "w", encoding="utf-8") as f:
        for line in sorted(dependent_lines, key=str.lower):
            f.write(f"{line}\n")

    return 0


if __name__ == "__main__":
    main()
