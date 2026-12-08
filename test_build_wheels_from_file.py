#
# SPDX-FileCopyrightText: 2026 Espressif Systems (Shanghai) CO LTD
#
# SPDX-License-Identifier: Apache-2.0
#

from __future__ import annotations

import json
import sys
import unittest

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List
from typing import Optional
from unittest.mock import patch

from packaging.requirements import Requirement

from yaml_list_adapter import ExcludeRequirements

# build_wheels_from_file parses argv at import time; load it with a minimal argv first.
with patch.object(sys, "argv", ["build_wheels_from_file.py", "-r"]):
    import build_wheels_from_file as bwf


def _current_python() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}"


class TestStage2RequirementLoading(unittest.TestCase):
    def _load(self, text: str, branches: List[dict], pin_log: Optional[List[str]] = None) -> List[str]:
        with TemporaryDirectory() as temp_dir:
            requirements_dir = Path(temp_dir)
            (requirements_dir / "dependent_requirements.txt").write_text(text, encoding="utf-8")
            (requirements_dir / "idf_inputs.json").write_text(
                json.dumps({"branches": branches}),
                encoding="utf-8",
            )
            pin_path = Path("resolved_pins.txt")
            with patch.object(bwf, "filter_requirements_by_pypi_requires_python", side_effect=lambda pins: pins):
                try:
                    result = bwf._load_stage2_requirements(str(requirements_dir))
                    if pin_log is not None and pin_path.is_file():
                        pin_log.append(pin_path.read_text(encoding="utf-8"))
                    return result
                finally:
                    pin_path.unlink(missing_ok=True)

    def test_missing_inputs_keep_the_deferred_lines(self) -> None:
        with TemporaryDirectory() as temp_dir:
            requirements_dir = Path(temp_dir)
            (requirements_dir / "dependent_requirements.txt").write_text("requests==2.32.0\n", encoding="utf-8")
            with patch.object(bwf.args, "require_idf_inputs", False):
                self.assertEqual(bwf._load_stage2_requirements(str(requirements_dir)), ["requests==2.32.0"])

    def test_required_idf_inputs_do_not_fall_back_to_unconstrained_lines(self) -> None:
        with TemporaryDirectory() as temp_dir:
            requirements_dir = Path(temp_dir)
            (requirements_dir / "dependent_requirements.txt").write_text("requests\n", encoding="utf-8")
            with patch.object(bwf.args, "require_idf_inputs", True):
                with self.assertRaisesRegex(SystemExit, "IDF branch inputs file not found"):
                    bwf._load_stage2_requirements(str(requirements_dir))

    def test_resolves_deferred_lines_with_idf_inputs_and_drops_esptool(self) -> None:
        branch = {
            "branch": "release/v5.5",
            "requirements": ["dbus-python", "requests"],
            "constraints": ["requests<=3", "dbus-python<=1.3"],
        }
        with patch.object(bwf, "resolve_branch_subset", return_value={Requirement("requests==2.0")}) as resolve:
            result = self._load("esptool\ndbus-python\nrequests\n", [branch])

        self.assertEqual(result, ["requests==2.0"])
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[0], [branch])
        self.assertEqual(resolve.call_args.args[1], ["dbus-python", "requests"])
        self.assertIsInstance(resolve.call_args.args[2], ExcludeRequirements)

    def test_python_version_pin_is_resolved_for_this_interpreter(self) -> None:
        current = _current_python()
        line = f'pydantic-core==2.27.0; python_version < "{current}"'
        branch = {"branch": "release/v5.5", "requirements": ["pydantic-core"]}
        with patch.object(bwf, "resolve_branch_subset", return_value={Requirement("pydantic-core==2.41.0")}) as resolve:
            result = self._load(line + "\n", [branch])

        self.assertEqual(result, ["pydantic-core==2.41.0"])
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[0], [branch])
        self.assertEqual(resolve.call_args.args[1], ["pydantic-core"])
        self.assertTrue(resolve.call_args.kwargs["include_closure"])

    def test_platform_mismatch_stays_deferred(self) -> None:
        current_platform = bwf.marker_environment(bwf.get_current_platform(), _current_python())["sys_platform"]
        other = "win32" if current_platform != "win32" else "linux"
        line = f'pydantic-core==2.27.0; sys_platform == "{other}"'
        with patch.object(bwf, "resolve_branch_subset") as resolve:
            result = self._load(line + "\n", [{"branch": "release/v5.5", "requirements": ["pydantic-core"]}])

        self.assertEqual(result, [])
        resolve.assert_not_called()

    def test_transitive_python_version_pin_resolves_the_branch_roots(self) -> None:
        current = _current_python()
        line = f'pydantic-core==2.27.0; python_version < "{current}"'
        branch = {
            "branch": "release/v5.5",
            "requirements": ["pydantic"],
            "constraints": [f'pydantic-core<=2.35; python_version < "{current}"'],
        }
        with patch.object(
            bwf,
            "resolve_branch_subset",
            return_value={Requirement("pydantic==2.10.0"), Requirement("pydantic-core==2.41.0")},
        ) as resolve:
            result = self._load(line + "\n", [branch])

        self.assertEqual(result, ["pydantic-core==2.41.0", "pydantic==2.10.0"])
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[1], ["pydantic"])
        self.assertTrue(resolve.call_args.kwargs["include_closure"])

    def test_external_dependency_group_owns_transitive_pin(self) -> None:
        current = _current_python()
        line = f'cffi==1.17.1; python_version < "{current}"'
        branch = {
            "branch": "esptool",
            "requirements": ["cryptography"],
            "constraints": [],
            "external_dependency_group": True,
        }
        with patch.object(
            bwf,
            "resolve_branch_subset",
            return_value={Requirement("cryptography==45.0"), Requirement("cffi==1.17.1")},
        ) as resolve:
            result = self._load(line + "\n", [branch])

        self.assertEqual(result, ["cffi==1.17.1", "cryptography==45.0"])
        self.assertEqual(resolve.call_args.args[1], ["cryptography"])
        self.assertTrue(resolve.call_args.kwargs["include_closure"])

    def test_transitive_marker_constraint_resolves_the_branch_roots(self) -> None:
        current = _current_python()
        line = f'pydantic-core<=2.35; python_version >= "{current}"'
        branch = {
            "branch": "release/v5.5",
            "requirements": ["pydantic"],
            "constraints": [line],
        }
        with patch.object(
            bwf,
            "resolve_branch_subset",
            return_value={Requirement("pydantic==2.10.0"), Requirement("pydantic-core==2.35.0")},
        ) as resolve:
            result = self._load(line + "\n", [branch])

        self.assertEqual(result, ["pydantic-core==2.35.0", "pydantic==2.10.0"])
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[1], ["pydantic"])
        self.assertTrue(resolve.call_args.kwargs["include_closure"])

    def test_nested_marker_keeps_platform_condition(self) -> None:
        requirement = Requirement(
            'pkg==1; (python_version < "3.14" or python_version >= "3.15") and sys_platform == "linux"'
        )
        windows = {
            "sys_platform": "win32",
            "python_version": "3.14",
            "python_full_version": "3.14.0",
        }
        linux = {**windows, "sys_platform": "linux"}
        with patch.object(bwf, "_current_marker_environment", return_value=windows):
            self.assertFalse(bwf._python_version_only_mismatch(requirement))
        with patch.object(bwf, "_current_marker_environment", return_value=linux):
            self.assertTrue(bwf._python_version_only_mismatch(requirement))

    def test_merged_marker_finds_each_constraint_owner(self) -> None:
        requirement = Requirement('transitive==1.0; python_version < "3.14" or python_version >= "3.15"')
        branches = [
            {
                "branch": "release/v5.5",
                "requirements": ["parent"],
                "constraints": ['transitive<=1; python_version < "3.14"'],
            },
            {
                "branch": "release/v5.6",
                "requirements": ["parent"],
                "constraints": ['transitive<=1; python_version >= "3.15"'],
            },
        ]
        env = {
            "sys_platform": "linux",
            "python_version": "3.14",
            "python_full_version": "3.14.0",
        }
        with patch.object(bwf, "_current_marker_environment", return_value=env):
            with patch.object(
                bwf,
                "resolve_branch_subset",
                return_value={Requirement("parent==1.0")},
            ) as resolve:
                result = self._load(str(requirement) + "\n", branches)

        self.assertEqual(result, ["parent==1.0"])
        self.assertEqual(resolve.call_count, 2)
        self.assertEqual([call.args[1] for call in resolve.call_args_list], [["parent"], ["parent"]])

    def test_bounded_full_python_version_marker_is_detected(self) -> None:
        requirement = Requirement('pkg==1; python_full_version > "3.14.1" and python_full_version < "3.15.0"')
        environment = {
            "sys_platform": "linux",
            "python_version": "3.14",
            "python_full_version": "3.14.0",
        }
        with patch.object(bwf, "_current_marker_environment", return_value=environment):
            self.assertTrue(bwf._python_version_only_mismatch(requirement))

    def test_reversed_full_python_version_marker_is_detected(self) -> None:
        requirement = Requirement('pkg==1; "3.14.1" < python_full_version and python_full_version < "3.15.0"')
        environment = {
            "sys_platform": "linux",
            "python_version": "3.14",
            "python_full_version": "3.14.0",
        }
        with patch.object(bwf, "_current_marker_environment", return_value=environment):
            self.assertTrue(bwf._python_version_only_mismatch(requirement))

    def test_two_part_full_python_version_uses_a_valid_candidate(self) -> None:
        requirement = Requirement('pkg==1; python_full_version == "3.14"')
        environment = {
            "sys_platform": "linux",
            "python_version": "3.13",
            "python_full_version": "3.13.0",
        }
        with patch.object(bwf, "_current_marker_environment", return_value=environment):
            self.assertTrue(bwf._python_version_only_mismatch(requirement))

    def test_matching_exact_pin_resolves_the_branch_closure(self) -> None:
        current = _current_python()
        line = f'requests==2.32.0; python_version >= "{current}"'
        with patch.object(
            bwf,
            "resolve_branch_subset",
            return_value={Requirement("requests==2.32.0")},
        ) as resolve:
            result = self._load(line + "\n", [{"branch": "release/v5.5", "requirements": ["requests"]}])

        self.assertEqual(result, ["requests==2.32.0"])
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[1], ["requests"])
        self.assertTrue(resolve.call_args.kwargs["include_closure"])

    def test_matching_constraint_cap_is_resolved_on_its_branch(self) -> None:
        current = _current_python()
        cap = f'dbus-fast<=5.2.0; python_version >= "{current}"'
        branch = {
            "branch": "release/v5.5",
            "requirements": ["dbus-fast"],
            "constraints": [cap],
        }
        with patch.object(bwf, "resolve_branch_subset", return_value={Requirement("dbus-fast==5.2.0")}) as resolve:
            result = self._load(cap + "\n", [branch])

        self.assertEqual(result, ["dbus-fast==5.2.0"])
        self.assertNotIn(cap, result)
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[0], [branch])
        self.assertEqual(resolve.call_args.args[1], ["dbus-fast"])
        self.assertIsInstance(resolve.call_args.args[2], ExcludeRequirements)

    def test_inactive_direct_requirement_does_not_hide_constraint_branch_roots(self) -> None:
        current = _current_python()
        cap = f'pydantic-core<=2.35; python_version >= "{current}"'
        branch = {
            "branch": "release/v5.5",
            "requirements": ['pydantic-core; sys_platform == "never"', "pydantic"],
            "constraints": [cap],
        }
        with patch.object(
            bwf,
            "resolve_branch_subset",
            return_value={Requirement("pydantic==2.10.0"), Requirement("pydantic-core==2.35.0")},
        ) as resolve:
            result = self._load(cap + "\n", [branch])

        self.assertEqual(result, ["pydantic-core==2.35.0", "pydantic==2.10.0"])
        self.assertEqual(resolve.call_args.args[1], ["pydantic"])

    def test_requirement_and_constraint_owners_are_both_resolved(self) -> None:
        branch_requirement = {
            "branch": "release/v5.5",
            "requirements": ["shared>=1"],
            "constraints": [],
        }
        branch_constraint = {
            "branch": "release/v5.6",
            "requirements": ["parent"],
            "constraints": ["shared>=1"],
        }
        with patch.object(
            bwf,
            "resolve_branch_subset",
            return_value={Requirement("parent==1.0")},
        ) as resolve:
            result = self._load("shared>=1\n", [branch_requirement, branch_constraint])

        self.assertEqual(result, ["parent==1.0"])
        self.assertEqual(resolve.call_count, 2)
        self.assertEqual([call.args[1] for call in resolve.call_args_list], [["shared>=1"], ["parent"]])

    def test_exact_pin_for_unsupported_branch_is_not_built(self) -> None:
        branch = {
            "branch": "release/v6.0",
            "idf_major": 6,
            "requirements": ["idf6-only"],
        }
        with patch.object(bwf, "branch_targets_current_interpreter", return_value=False):
            with patch.object(bwf, "resolve_branch_subset") as resolve:
                result = self._load("idf6-only==1.0\n", [branch])

        self.assertEqual(result, [])
        resolve.assert_not_called()

    def test_filtered_exact_pin_re_resolves_branch_roots(self) -> None:
        branch = {"branch": "release/v5.5", "requirements": ["requests"]}
        replacement = Requirement("requests==2.1")
        with patch.object(
            bwf,
            "resolve_branch_subset",
            side_effect=[
                {Requirement("requests==2.0")},
                {replacement},
            ],
        ) as resolve:
            with patch.object(
                bwf,
                "retain_exact_pins",
                side_effect=[set(), {replacement}],
            ):
                result = self._load("requests==2.0\n", [branch])

        self.assertEqual(result, ["requests==2.1"])
        self.assertEqual(resolve.call_count, 2)

    def test_bare_requirement_is_solved_only_on_the_branch_that_lists_it(self) -> None:
        v5 = {"branch": "release/v5.5", "requirements": ["requests"], "constraints": ["requests<=2"]}
        v6 = {"branch": "release/v6.0", "idf_major": 6, "requirements": ["click"], "constraints": ["click<=8"]}

        def fake_resolve(branches, lines, rules, include_closure=False):
            self.assertIsInstance(rules, ExcludeRequirements)
            self.assertTrue(include_closure)
            if lines == ["requests"]:
                self.assertEqual(branches, [v5])
                return {Requirement("requests==2.0")}
            if lines == ["click"]:
                self.assertEqual(branches, [v6])
                return {Requirement("click==8.0")}
            raise AssertionError(lines)

        with patch.object(bwf, "branch_targets_current_interpreter", return_value=True):
            with patch.object(bwf, "resolve_branch_subset", side_effect=fake_resolve) as resolve:
                result = self._load("requests\nclick\n", [v5, v6])

        self.assertEqual(result, ["click==8.0", "requests==2.0"])
        self.assertEqual(resolve.call_count, 2)

    def test_branch_that_does_not_target_this_interpreter_is_not_solved(self) -> None:
        branch = {
            "branch": "release/v6.0",
            "idf_major": 6,
            "requirements": ["requests"],
            "constraints": ["requests<=3"],
        }
        with patch.object(bwf, "branch_targets_current_interpreter", return_value=False):
            with patch.object(bwf, "resolve_branch_subset") as resolve:
                result = self._load("requests\n", [branch])

        self.assertEqual(result, [])
        resolve.assert_not_called()

    def test_esptool_dependency_is_solved_without_building_esptool(self) -> None:
        esptool = {"branch": "esptool", "requirements": ["click<9"], "constraints": []}
        release = {"branch": "release/v5.5", "requirements": ["click"], "constraints": ["click<=8"]}
        pin_log: List[str] = []

        def fake_resolve(branches, lines, rules, include_closure=False):
            self.assertIsInstance(rules, ExcludeRequirements)
            self.assertEqual(branches, [esptool])
            self.assertEqual(lines, ["click<9"])
            self.assertTrue(include_closure)
            return {Requirement("click==8.1.0"), Requirement("esptool==4.8.0")}

        with patch.object(bwf, "branch_targets_current_interpreter", return_value=True):
            with patch.object(bwf, "resolve_branch_subset", side_effect=fake_resolve):
                result = self._load("esptool\nclick<9\n", [release, esptool], pin_log)

        self.assertEqual(result, ["click==8.1.0"])
        self.assertIn("esptool==4.8.0", pin_log[0])
        self.assertNotIn("esptool==4.8.0", result)

    def test_requirement_stays_on_the_branch_that_declares_it(self) -> None:
        older = {
            "branch": "release/v5.5",
            "requirements": ["requests>=2.20,<2.30"],
            "constraints": ["requests==2.28.0"],
        }
        newer = {
            "branch": "release/v6.0",
            "idf_major": 6,
            "requirements": ["requests>=2.31"],
            "constraints": ["requests==2.32.0"],
        }

        def fake_resolve(branches, lines, rules, include_closure=False):
            self.assertIsInstance(rules, ExcludeRequirements)
            self.assertTrue(include_closure)
            self.assertEqual(branches, [newer])
            self.assertEqual(lines, ["requests>=2.31"])
            return {Requirement("requests==2.32.0")}

        with patch.object(bwf, "branch_targets_current_interpreter", return_value=True):
            with patch.object(bwf, "resolve_branch_subset", side_effect=fake_resolve):
                result = self._load("requests>=2.31\n", [older, newer])

        self.assertEqual(result, ["requests==2.32.0"])

    def test_closure_pins_are_kept(self) -> None:
        branch = {"branch": "release/v5.5", "requirements": ["requests"]}
        with patch.object(
            bwf,
            "resolve_branch_subset",
            return_value={Requirement("requests==2.0"), Requirement("urllib3==2.0")},
        ) as resolve:
            result = self._load("requests\n", [branch])

        self.assertEqual(result, ["requests==2.0", "urllib3==2.0"])
        self.assertTrue(resolve.call_args.kwargs["include_closure"])

    def test_wildcard_equality_is_solved_instead_of_pinned(self) -> None:
        branch = {"branch": "release/v5.5", "requirements": ["gdbgui==0.13.*"]}
        self.assertIsNone(bwf._exact_version(Requirement("gdbgui==0.13.*")))
        with patch.object(bwf, "resolve_branch_subset", return_value={Requirement("gdbgui==0.15.0")}) as resolve:
            result = self._load("gdbgui==0.13.*\n", [branch])

        self.assertEqual(result, ["gdbgui==0.15.0"])
        self.assertEqual(resolve.call_args.args[1], ["gdbgui==0.13.*"])

    def test_unowned_wildcard_is_not_treated_as_a_pin(self) -> None:
        with patch.object(bwf, "resolve_branch_subset") as resolve:
            result = self._load("gdbgui==0.13.*\n", [{"branch": "release/v5.5", "requirements": ["requests"]}])

        self.assertEqual(result, [])
        resolve.assert_not_called()

    def test_constraint_only_package_is_not_a_root(self) -> None:
        current = _current_python()
        cap = f'linux-only-pkg<=1.0; python_version >= "{current}"'
        branch = {
            "branch": "release/v5.5",
            "requirements": ['linux-only-pkg>=1; sys_platform == "never"'],
            "constraints": [cap],
        }
        with patch.object(bwf, "resolve_branch_subset") as resolve:
            result = self._load(cap + "\n", [branch])

        self.assertEqual(result, [])
        resolve.assert_not_called()

    def test_resolved_pins_keep_pins_removed_from_the_build(self) -> None:
        branch = {"branch": "release/v5.5", "requirements": ["requests"]}
        pin_log: List[str] = []
        with patch.object(bwf, "resolve_branch_subset", return_value={Requirement("requests==2.0")}):
            with patch.object(bwf, "retain_exact_pins", return_value=set()):
                result = self._load("requests\n", [branch], pin_log)

        self.assertEqual(result, [])
        self.assertIn("requests==2.0", pin_log[0])

    def test_malformed_requirement_fails_with_and_without_idf_inputs(self) -> None:
        with TemporaryDirectory() as temp_dir:
            requirements_dir = Path(temp_dir)
            (requirements_dir / "dependent_requirements.txt").write_text("???\n", encoding="utf-8")
            with patch.object(bwf.args, "require_idf_inputs", False):
                with self.assertRaisesRegex(SystemExit, "invalid requirement"):
                    bwf._load_stage2_requirements(str(requirements_dir))
            (requirements_dir / "idf_inputs.json").write_text(json.dumps({"branches": []}), encoding="utf-8")
            with patch.object(bwf.args, "require_idf_inputs", True):
                with self.assertRaisesRegex(SystemExit, "invalid requirement"):
                    bwf._load_stage2_requirements(str(requirements_dir))

    def test_legacy_and_specifier_is_normalized(self) -> None:
        with TemporaryDirectory() as temp_dir:
            requirements_dir = Path(temp_dir)
            (requirements_dir / "dependent_requirements.txt").write_text(
                "requests>=2.0 and <3.0\n",
                encoding="utf-8",
            )
            with patch.object(bwf.args, "require_idf_inputs", False):
                result = bwf._load_stage2_requirements(str(requirements_dir))

        self.assertEqual([Requirement(line) for line in result], [Requirement("requests>=2.0,<3.0")])

    def test_force_interpreter_applies_only_to_deferred_packages(self) -> None:
        seen = []

        def fake_build_one(requirement, *, force_interpreter=False, no_deps=False):
            seen.append((requirement, force_interpreter, no_deps))
            return "succeeded"

        with patch.object(bwf, "build_one", side_effect=fake_build_one):
            bwf._build_lines(
                ["wrapt==1.17.3", "urllib3==2.8.0"],
                force_interpreter=True,
                no_deps_for_exact_pins=True,
                force_interpreter_packages={"wrapt"},
            )

        self.assertEqual(
            seen,
            [
                ("wrapt==1.17.3", True, True),
                ("urllib3==2.8.0", False, True),
            ],
        )


if __name__ == "__main__":
    unittest.main()
