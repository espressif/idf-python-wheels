#
# SPDX-FileCopyrightText: 2023-2024 Espressif Systems (Shanghai) CO LTD
#
# SPDX-License-Identifier: Apache-2.0
#
from __future__ import annotations

import argparse
import json
import platform
import re
import sys

from pathlib import Path
from typing import Dict
from typing import List
from typing import Optional
from typing import Set
from typing import cast

from colorama import Fore
from packaging.markers import UndefinedComparison
from packaging.markers import UndefinedEnvironmentName
from packaging.markers import default_environment
from packaging.requirements import InvalidRequirement
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from _helper_functions import filter_requirements_by_pypi_requires_python
from _helper_functions import get_current_platform
from _helper_functions import parse_requirement_lines
from _helper_functions import print_color
from build_wheels import _exact_version
from build_wheels import _marker_applies
from build_wheels import build_one
from build_wheels import retain_exact_pins
from idf_branch_resolve import branch_targets_current_interpreter
from idf_branch_resolve import resolve_branch_subset
from yaml_list_adapter import load_exclude_rules
from yaml_list_adapter import marker_environment
from yaml_list_adapter import wholly_excluded_names


def _apply_force_interpreter_binary(cli_flag: bool) -> bool:
    """Linux only. Windows source builds are unreliable; macOS prefers PyPI ``--only-binary``."""
    return bool(cli_flag) and platform.system() == "Linux"


_PYTHON_MARKER_VARIABLES = {"python_version", "python_full_version"}


def _current_marker_environment() -> Dict[str, str]:
    # packaging has no stubs here, so name the marker dict before returning it.
    environment = cast(Dict[str, str], default_environment())
    environment.update(
        marker_environment(
            get_current_platform(),
            f"{sys.version_info.major}.{sys.version_info.minor}",
        )
    )
    return environment


def _matches_current_interpreter(requirement: Requirement) -> bool:
    """Use the shared marker check against this platform and Python."""
    if requirement.marker is None:
        return True
    try:
        return _marker_applies(requirement.marker, _current_marker_environment())
    except (TypeError, UndefinedComparison, UndefinedEnvironmentName, ValueError):
        return False


def _marker_python_environments(markers) -> List[Dict[str, str]]:
    """Return patch-aware environments for evaluating markers without flattening them."""
    versions = {(f"{major}.{minor}", f"{major}.{minor}.0") for major in range(2, 5) for minor in range(0, 20)}

    def visit(node) -> None:
        if isinstance(node, (list, tuple)):
            if isinstance(node, tuple) and len(node) == 3:
                left, _operator, right = node
                left_text = str(left)
                right_text = str(right)
                if left_text in _PYTHON_MARKER_VARIABLES:
                    variable = left_text
                    literal = right_text
                elif right_text in _PYTHON_MARKER_VARIABLES:
                    variable = right_text
                    literal = left_text
                else:
                    variable = None
                    literal = ""
                if variable is not None:
                    for value in re.findall(r"\d+(?:\.\d+){1,3}(?:a\d+|b\d+|rc\d+)?", literal):
                        numeric = re.match(r"\d+(?:\.\d+){1,2}", value)
                        if numeric is None:
                            continue
                        parts = [int(part) for part in numeric.group().split(".")]
                        if len(parts) < 2:
                            continue
                        major, minor = parts[:2]
                        if variable == "python_version":
                            versions.add((f"{major}.{minor}", f"{major}.{minor}.0"))
                            versions.add((f"{major}.{max(0, minor - 1)}", f"{major}.{max(0, minor - 1)}.0"))
                            versions.add((f"{major}.{minor + 1}", f"{major}.{minor + 1}.0"))
                            continue
                        patch = parts[2] if len(parts) > 2 else 0
                        full = value if len(parts) > 2 else f"{major}.{minor}.0"
                        versions.add((f"{major}.{minor}", full))
                        versions.add((f"{major}.{minor}", f"{major}.{minor}.{max(0, patch - 1)}"))
                        versions.add((f"{major}.{minor}", f"{major}.{minor}.{patch + 1}"))
            else:
                for item in node:
                    visit(item)

    for marker in markers:
        if marker is not None:
            visit(marker._markers)
    environment = _current_marker_environment()
    return [
        {
            **environment,
            "python_version": python_version,
            "python_full_version": python_full_version,
        }
        for python_version, python_full_version in versions
    ]


def _markers_can_overlap(first, second) -> bool:
    """Return whether two markers can both apply on this platform."""
    if first is None or second is None:
        return True
    for candidate in _marker_python_environments([first, second]):
        try:
            if _marker_applies(first, candidate) and _marker_applies(second, candidate):
                return True
        except (TypeError, UndefinedComparison, UndefinedEnvironmentName, ValueError):
            continue
    return False


def _python_version_only_mismatch(requirement: Requirement) -> bool:
    """True when the marker fails now but this platform otherwise accepts it."""
    if requirement.marker is None or _matches_current_interpreter(requirement):
        return False
    for candidate in _marker_python_environments([requirement.marker]):
        try:
            if _marker_applies(requirement.marker, candidate):
                return True
        except (TypeError, UndefinedComparison, UndefinedEnvironmentName, ValueError):
            continue
    return False


def _targets_current_interpreter(branch: dict) -> bool:
    return branch_targets_current_interpreter(str(branch.get("branch") or ""), branch.get("idf_major"))


def _queue_applicable_requirement(resolve_by_branch: List[List[str]], index: int, candidate: Requirement) -> None:
    if _matches_current_interpreter(candidate):
        _append_unique(resolve_by_branch[index], str(candidate))


def _branch_owns_deferred_pin(
    requirement: Requirement,
    version: str,
    branch: dict,
    branch_requirements: List[Requirement],
    branch_constraints: List[Requirement],
) -> bool:
    """Match a deferred exact pin to its direct or constraint owner."""
    name = canonicalize_name(requirement.name)
    if any(canonicalize_name(candidate.name) == name for candidate in branch_requirements):
        return True
    return any(
        canonicalize_name(constraint.name) == name
        and constraint.specifier.contains(version, prereleases=True)
        and (constraint.marker is None or _markers_can_overlap(constraint.marker, requirement.marker))
        for constraint in branch_constraints
    ) or bool(branch.get("external_dependency_group"))


def _queue_branch_requirements(
    resolve_by_branch: List[List[str]],
    index: int,
    branch_requirements: List[Requirement],
) -> None:
    """Re-solve all applicable roots so transitive deferred pins are included."""
    for candidate in branch_requirements:
        _queue_applicable_requirement(resolve_by_branch, index, candidate)


def _append_unique(lines: List[str], line: str) -> None:
    if line not in lines:
        lines.append(line)


def _resolve_deferred_lines(deferred: List[str], branches: List[dict], exclude_rules) -> List[str]:
    """Keep matching exact pins and solve everything else on the branch that owns it.

    A marker that fails for this platform is left for another job. An exact pin
    whose marker fails only because of ``python_version`` is solved again from
    the branch requirement that applies now. A constraint cap is not a build
    root; the branch's own applicable requirement is solved instead. A line is
    queued only where that exact requirement belongs, including an esptool
    dependency on the esptool group.
    """
    requirements_by_branch = [
        parse_requirement_lines(list(branch.get("requirements") or []), source=str(branch.get("branch") or "branch"))
        for branch in branches
    ]
    constraints_by_branch = [
        parse_requirement_lines(list(branch.get("constraints") or []), source=str(branch.get("branch") or "branch"))
        for branch in branches
    ]
    pins: Set[Requirement] = set()
    resolve_by_branch: List[List[str]] = [[] for _ in branches]

    for line in deferred:
        requirement = Requirement(line)
        version = _exact_version(requirement)
        owners = [
            index
            for index, candidates in enumerate(requirements_by_branch)
            if version is not None
            and _branch_owns_deferred_pin(
                requirement,
                version,
                branches[index],
                candidates,
                constraints_by_branch[index],
            )
        ]
        if version is not None:
            if requirement.marker is not None and not _matches_current_interpreter(requirement):
                if _python_version_only_mismatch(requirement):
                    for index in owners:
                        if _targets_current_interpreter(branches[index]):
                            _queue_branch_requirements(resolve_by_branch, index, requirements_by_branch[index])
                continue
            if owners:
                for index in owners:
                    if _targets_current_interpreter(branches[index]):
                        _queue_branch_requirements(resolve_by_branch, index, requirements_by_branch[index])
                continue
            pins.add(Requirement(f"{requirement.name}=={version}"))
            continue

        for index, candidates in enumerate(requirements_by_branch):
            if not _targets_current_interpreter(branches[index]):
                continue
            for candidate in candidates:
                if requirement == candidate:
                    _queue_applicable_requirement(resolve_by_branch, index, candidate)

        name = canonicalize_name(requirement.name)
        for index, candidates in enumerate(constraints_by_branch):
            if not any(requirement == candidate for candidate in candidates):
                continue
            if not _targets_current_interpreter(branches[index]):
                continue
            matching_requirements = [
                candidate
                for candidate in requirements_by_branch[index]
                if canonicalize_name(candidate.name) == name and _matches_current_interpreter(candidate)
            ]
            if matching_requirements:
                for candidate in matching_requirements:
                    _queue_applicable_requirement(resolve_by_branch, index, candidate)
            else:
                _queue_branch_requirements(resolve_by_branch, index, requirements_by_branch[index])

    solved: Set[Requirement] = set(pins)

    def resolve_queued_branches() -> None:
        for index, lines in enumerate(resolve_by_branch):
            if lines:
                solved.update(resolve_branch_subset([branches[index]], lines, exclude_rules, include_closure=True))

    resolve_queued_branches()
    buildable = retain_exact_pins(solved, exclude_rules, print_requirements=False)
    buildable = filter_requirements_by_pypi_requires_python(buildable)
    dropped_names = {
        canonicalize_name(pin.name)
        for pin in solved - buildable
        if canonicalize_name(pin.name) not in wholly_excluded_names(exclude_rules)
    }
    if dropped_names:
        for index, branch in enumerate(branches):
            if _targets_current_interpreter(branch):
                _queue_branch_requirements(resolve_by_branch, index, requirements_by_branch[index])
        resolve_queued_branches()
        buildable = retain_exact_pins(solved, exclude_rules, print_requirements=False)
        buildable = filter_requirements_by_pypi_requires_python(buildable)

    raw = sorted({str(pin) for pin in solved}, key=str.lower)
    Path("resolved_pins.txt").write_text("\n".join(raw) + "\n", encoding="utf-8")
    return sorted({str(pin) for pin in buildable}, key=str.lower)


def _load_stage2_requirements(requirements_dir: str) -> List[str]:
    """Resolve deferred requirements with the branch constraints when available.

    A missing ``idf_inputs.json`` keeps the deferred lines only when
    ``--require-idf-inputs`` is not set.
    """
    requirements_path = Path(requirements_dir) / "dependent_requirements.txt"
    try:
        raw_lines = requirements_path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        raise SystemExit(f"Python version dependent requirements directory or file not found ({exc})") from exc

    exclude_rules = load_exclude_rules("exclude_list.yaml", current_platform=get_current_platform())
    blocked = wholly_excluded_names(exclude_rules)
    try:
        parsed = parse_requirement_lines(raw_lines, source=str(requirements_path))
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    deferred = [str(requirement) for requirement in parsed if canonicalize_name(requirement.name) not in blocked]

    inputs_path = Path(requirements_dir) / "idf_inputs.json"
    if not inputs_path.is_file():
        if args.require_idf_inputs:
            raise SystemExit(f"IDF branch inputs file not found: {inputs_path}")
        return deferred

    try:
        inputs = json.loads(inputs_path.read_text(encoding="utf-8"))
        branches = inputs["branches"]
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise SystemExit(f"Invalid IDF inputs file: {inputs_path} ({exc})") from exc

    return _resolve_deferred_lines(deferred, branches, exclude_rules)


def _report_build(stats: dict) -> None:
    print_color("---------- STATISTICS ----------")
    print_color(f"Succeeded {stats['succeeded']} wheels", Fore.GREEN)
    print_color(f"Failed {stats['failed']} wheels", Fore.RED)
    if stats["skipped"]:
        print_color(f"Skipped {stats['skipped']} wheels", Fore.YELLOW)

    if args.ci_tests:
        if stats["succeeded"] > 0 and stats["failed"] == 0:
            raise SystemExit("CI: expected some builds to fail (excluded packages)")
    elif stats["failed"] != 0:
        raise SystemExit("One or more wheels failed to build")


def _deferred_package_names(requirements_dir: str) -> Set[str]:
    """Return canonical package names originally listed in ``dependent_requirements.txt``."""
    requirements_path = Path(requirements_dir) / "dependent_requirements.txt"
    if not requirements_path.is_file():
        return set()
    try:
        parsed = parse_requirement_lines(
            requirements_path.read_text(encoding="utf-8").splitlines(),
            source=str(requirements_path),
        )
    except ValueError:
        return set()
    return {canonicalize_name(requirement.name) for requirement in parsed}


def _build_lines(
    lines,
    *,
    force_interpreter: bool,
    no_deps_for_exact_pins: bool,
    force_interpreter_packages: Optional[Set[str]] = None,
) -> None:
    stats = {"failed": 0, "succeeded": 0, "skipped": 0}
    for requirement in lines or []:
        requirement = requirement.strip()
        if not requirement or requirement.startswith("#"):
            continue
        no_deps = False
        apply_force = force_interpreter
        try:
            parsed_req = Requirement(requirement)
        except InvalidRequirement:
            parsed_req = None
        if no_deps_for_exact_pins and parsed_req is not None:
            no_deps = _exact_version(parsed_req) is not None
        if apply_force and force_interpreter_packages is not None:
            apply_force = parsed_req is not None and canonicalize_name(parsed_req.name) in force_interpreter_packages
        stats[build_one(requirement, force_interpreter=apply_force, no_deps=no_deps)] += 1
    _report_build(stats)


parser = argparse.ArgumentParser(description="Process build arguments.")
parser.add_argument(
    "requirements_path",
    metavar="Path",
    type=str,
    nargs="?",
    default="",
    help="path to Python version dependent requirements txt",
)

parser.add_argument(
    "-r",
    "--requirements",
    metavar="Requirement(s)",
    type=str,
    nargs="*",
    help="requirement(s) to be build wheel(s) for",
)
parser.add_argument(
    "--ci-tests",
    action="store_true",
    help="CI exclude-tests mode: fail if all wheels succeed (expect some to fail, e.g. excluded packages)",
)
parser.add_argument(
    "--force-interpreter-binary",
    action="store_true",
    help=(
        "For each requirement, pass --no-binary <pkg> so pip builds a wheel for the current "
        "interpreter instead of reusing a compatible abi3 / older cpXY wheel from --find-links. "
        "Ignored on Windows (source builds for e.g. cryptography are not used in CI there) "
        "and on macOS (``--only-binary :all:`` keeps official macosx tags). "
        "Some packages are always skipped (e.g. cryptography, pydantic-core, argon2-cffi-bindings, PyNaCl, PyObjC)."
    ),
)
parser.add_argument(
    "--require-idf-inputs",
    action="store_true",
    help="fail if the stage-1 IDF branch inputs artifact is missing",
)

args = parser.parse_args()

Path("downloaded_wheels").mkdir(exist_ok=True)

requirements_dir = args.requirements_path
in_requirements = args.requirements

# Build wheels for requirements in file
if requirements_dir:
    _build_lines(
        _load_stage2_requirements(requirements_dir),
        force_interpreter=_apply_force_interpreter_binary(args.force_interpreter_binary),
        no_deps_for_exact_pins=True,
        force_interpreter_packages=_deferred_package_names(requirements_dir),
    )
else:
    _build_lines(
        in_requirements,
        force_interpreter=_apply_force_interpreter_binary(args.force_interpreter_binary),
        no_deps_for_exact_pins=False,
    )
