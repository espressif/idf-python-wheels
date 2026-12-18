#
# SPDX-FileCopyrightText: 2026 Espressif Systems (Shanghai) CO LTD
#
# SPDX-License-Identifier: Apache-2.0
#

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

from pathlib import Path
from unittest.mock import patch

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import emit_sdist_requirements as esr

from emit_sdist_requirements import _marker_env
from emit_sdist_requirements import _requirement_applies_to_env
from emit_sdist_requirements import _version_buildable
from emit_sdist_requirements import compute_sdist_requirements
from emit_sdist_requirements import write_sdist_requirements_file
from yaml_list_adapter import ExcludeRequirements


def _req(line: str) -> Requirement:
    return Requirement(line)


class TestVersionBuildable(unittest.TestCase):
    def test_overlap_from_specifier_bounds(self) -> None:
        assembled = _req("cryptography>=43.0.0")
        after = _req("cryptography<49,>=2.1.4")
        self.assertTrue(_version_buildable(assembled, after))

    def test_no_overlap_when_ranges_disjoint(self) -> None:
        assembled = _req("cryptography>=43.0.0")
        after = _req("cryptography<43,>=2.1.4")
        self.assertFalse(_version_buildable(assembled, after))

    def test_exact_pin_matches_open_range(self) -> None:
        assembled = _req("gdbgui==0.13.2.0")
        after = _req("gdbgui>=0.1.0")
        self.assertTrue(_version_buildable(assembled, after))

    def test_strict_greater_than_uses_bumped_probe(self) -> None:
        assembled = _req("pkg>1.0.0")
        after = _req("pkg<2.0.0")
        self.assertTrue(_version_buildable(assembled, after))

    def test_year_style_bounds(self) -> None:
        assembled = _req("certifi>=2023.0.0")
        after = _req("certifi>=2024.0.0")
        self.assertTrue(_version_buildable(assembled, after))


class TestComputeSdistRequirements(unittest.TestCase):
    def test_includes_package_excluded_on_one_platform(self) -> None:
        """dbus-python excluded on win32 only must still get an sdist on the index."""
        assembled = {
            _req("dbus-python>=1.2.0"),
            _req("requests>=2.28.0"),
        }

        def fake_exclude(assembled_set, exclude_reqs, print_requirements=True):
            markers = {str(r.marker) for r in exclude_reqs if r.marker}
            if any("win32" in m for m in markers):
                return {r for r in assembled_set if canonicalize_name(r.name) != "dbus-python"}
            return set(assembled_set)

        with patch("emit_sdist_requirements.YAMLListAdapter") as mock_adapter:
            mock_adapter.return_value.requirements = {_req("dbus-python; sys_platform == 'win32'")}
            with patch("build_wheels.exclude_from_requirements", side_effect=fake_exclude):
                with patch("emit_sdist_requirements.SDIST_EVAL_PLATFORMS", ("windows", "linux")):
                    result = compute_sdist_requirements(assembled)

        names = {r.name for r in result}
        self.assertIn("dbus-python", names)
        self.assertNotIn("requests", names)

    def test_marker_only_requirement_not_forced_sdist_on_other_platforms(self) -> None:
        """Windows-only assembled pins must not force sdists solely because Linux cannot build them."""
        assembled = {
            _req("pywin32>=306; sys_platform == 'win32'"),
            _req("requests>=2.28.0"),
        }

        def fake_exclude(assembled_set, exclude_reqs, print_requirements=True):
            return set(assembled_set)

        with patch("emit_sdist_requirements.YAMLListAdapter") as mock_adapter:
            mock_adapter.return_value.requirements = set()
            with patch("build_wheels.exclude_from_requirements", side_effect=fake_exclude):
                with patch("emit_sdist_requirements.SDIST_EVAL_PLATFORMS", ("linux",)):
                    result = compute_sdist_requirements(assembled)

        names = {r.name for r in result}
        self.assertNotIn("pywin32", names)
        self.assertNotIn("requests", names)

    def test_gdbgui_in_real_exclude_list(self) -> None:
        """gdbgui is fully excluded on all platforms in the repo exclude_list.yaml."""
        assembled = {_req("gdbgui==0.13.2.0"), _req("certifi>=2023.0.0")}
        result = compute_sdist_requirements(assembled)
        names = {r.name for r in result}
        self.assertIn("gdbgui", names)
        self.assertNotIn("certifi", names)

    def test_mixed_markers_do_not_suppress_sdist_for_applicable_env(self) -> None:
        """A Windows-only assembled pin must not mark the package buildable on Linux."""
        assembled = {
            _req("special-lib>=1.0; sys_platform == 'win32'"),
            _req("special-lib>=1.0"),
        }

        def fake_exclude(assembled_set, exclude_reqs, print_requirements=True):
            markers = {str(r.marker) for r in exclude_reqs if r.marker}
            if any("win32" in m for m in markers):
                return {r for r in assembled_set if canonicalize_name(r.name) != "special-lib"}
            return set(assembled_set)

        with patch("emit_sdist_requirements.YAMLListAdapter") as mock_adapter:
            mock_adapter.return_value.requirements = {_req("special-lib; sys_platform == 'win32'")}
            with patch("build_wheels.exclude_from_requirements", side_effect=fake_exclude):
                with patch("emit_sdist_requirements.SDIST_EVAL_PLATFORMS", ("windows", "linux")):
                    result = compute_sdist_requirements(assembled)

        names = {r.name for r in result}
        self.assertIn("special-lib", names)

    def test_needs_sdist_when_one_applicable_pin_is_unbuildable(self) -> None:
        """If any co-applicable assembled pin lacks a wheel path, the package needs an sdist."""
        assembled = {
            _req("esptool~=4.12.dev2"),
            _req("esptool>=5.3.0.dev0"),
        }

        def fake_exclude(assembled_set, exclude_reqs, print_requirements=True):
            return set(assembled_set)

        def fake_can_build(assembled_req, after_set, platform, python_version):
            if "4.12.dev2" in str(assembled_req.specifier):
                return False
            return True

        with patch("emit_sdist_requirements.YAMLListAdapter") as mock_adapter:
            mock_adapter.return_value.requirements = set()
            with patch("build_wheels.exclude_from_requirements", side_effect=fake_exclude):
                with patch(
                    "emit_sdist_requirements._can_build_wheel_on_platform",
                    side_effect=fake_can_build,
                ):
                    with patch("emit_sdist_requirements.SDIST_EVAL_PLATFORMS", ("linux",)):
                        with patch(
                            "emit_sdist_requirements._load_supported_python_versions",
                            return_value=["3.11"],
                        ):
                            result = compute_sdist_requirements(assembled)

        names = {r.name for r in result}
        self.assertIn("esptool", names)

    def test_platform_machine_marker_applies_on_arm64_eval(self) -> None:
        req = _req('pkg-a>=1.0; platform_machine == "aarch64"')
        env = _marker_env("linux_arm64", "3.11")
        self.assertEqual(env["platform_machine"], "aarch64")
        self.assertTrue(_requirement_applies_to_env(req, "linux_arm64", "3.11"))
        self.assertFalse(_requirement_applies_to_env(req, "linux_x86_64", "3.11"))


class TestDropWheelOnlyReleases(unittest.TestCase):
    def test_drops_exact_pin_without_pypi_sdist_and_keeps_others(self) -> None:
        releases = {
            ("windows-curses", "2.4.2"): [{"packagetype": "bdist_wheel"}],
            ("gdbgui", "0.13.2.0"): [{"packagetype": "bdist_wheel"}, {"packagetype": "sdist"}],
        }
        with patch(
            "_helper_functions.pypi_release_files",
            side_effect=lambda name, version: releases.get((name, version)),
        ):
            kept = esr.drop_wheel_only_releases(
                [
                    _req('windows-curses==2.4.2; sys_platform == "win32"'),
                    _req("gdbgui==0.13.2.0"),
                    _req("unknown==1.0"),
                    _req("ranged>=1"),
                ]
            )
        self.assertEqual(
            {str(req) for req in kept},
            {"gdbgui==0.13.2.0", "unknown==1.0", "ranged>=1"},
        )


class TestWriteSdistRequirementsFile(unittest.TestCase):
    def test_writes_sorted_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sdist_requirements.txt"
            count = write_sdist_requirements_file(path, [_req("pygobject>=3.42.0"), _req("cffi>=1.15.0")])
            self.assertEqual(count, 2)
            text = path.read_text(encoding="utf-8")
            self.assertIn("cffi>=1.15.0", text)
            self.assertIn("pygobject>=3.42.0", text)


class TestEmitSdistMainAggregation(unittest.TestCase):
    def test_loads_supported_python_from_env(self) -> None:
        with patch.dict(os.environ, {"SUPPORTED_PYTHON": '["3.10", "3.13"]'}):
            self.assertEqual(esr._load_supported_python_versions(), ["3.10", "3.13"])

    def test_loads_scalar_and_empty_supported_python_from_env(self) -> None:
        with patch.dict(os.environ, {"SUPPORTED_PYTHON": "3.14"}):
            self.assertEqual(esr._load_supported_python_versions(), ["3.14"])
        with patch.dict(os.environ, {"SUPPORTED_PYTHON": "[]"}):
            versions = esr._load_supported_python_versions()
            self.assertTrue(len(versions) > 0)

    def test_wildcard_equality_pin_does_not_crash(self) -> None:
        result = compute_sdist_requirements([_req("gdbgui==0.13.*")], python_versions=["3.11"])
        self.assertIn("gdbgui", {canonicalize_name(req.name) for req in result})

    def test_exact_pin_does_not_leak_armv7_exclusion_onto_generic_linux(self) -> None:
        with patch("emit_sdist_requirements.SDIST_EVAL_PLATFORMS", ("linux",)):
            result = compute_sdist_requirements([_req("cryptography==42.0.8")], python_versions=["3.8"])
        self.assertEqual(result, set())

    def test_main_aggregates_pins_and_constraints_without_wholly_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            req_file = tmp_path / "requirements.txt"
            req_file.write_text("esptool\nrequests>=2.28.0\n", encoding="utf-8")
            (tmp_path / "resolved_pins.txt").write_text("esptool==4.8.0\ndbus-python==1.3.2\n", encoding="utf-8")
            pins_dir = tmp_path / "resolved-pins" / "resolved-pins-linux_arm64"
            pins_dir.mkdir(parents=True)
            (pins_dir / "resolved_pins.txt").write_text("cryptography==42.0.8\n", encoding="utf-8")
            (tmp_path / "idf_inputs.json").write_text(
                json.dumps({"branches": [{"branch": "release/v5.5", "constraints": ["urllib3<=2.0"]}]}),
                encoding="utf-8",
            )

            old_cwd = Path.cwd()
            try:
                os.chdir(tmp_path)
                with patch.object(sys, "argv", ["emit_sdist_requirements.py", str(req_file)]):
                    with patch.object(esr, "EXCLUDE_LIST_PATH", str(old_cwd / "exclude_list.yaml")), patch.object(
                        esr, "pypi_release_is_wheel_only", return_value=False
                    ):
                        self.assertEqual(esr.main(), 0)
            finally:
                os.chdir(old_cwd)

            emitted = (tmp_path / "sdist_requirements.txt").read_text(encoding="utf-8").splitlines()
            emitted_names = {canonicalize_name(_req(line).name) for line in emitted if line.strip()}
            self.assertNotIn("esptool", emitted_names)
            self.assertNotIn("requests", emitted_names)
            self.assertNotIn("urllib3", emitted_names)
            self.assertIn("dbus-python", emitted_names)
            self.assertIn("cryptography", emitted_names)

    def test_main_fails_fast_on_malformed_idf_inputs_or_resolved_pins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            req_file = tmp_path / "requirements.txt"
            req_file.write_text("requests>=2.28.0\n", encoding="utf-8")
            (tmp_path / "idf_inputs.json").write_text(
                json.dumps({"branches": [{"branch": "release/v5.5", "constraints": ["not a valid === req ???"]}]}),
                encoding="utf-8",
            )
            old_cwd = Path.cwd()
            try:
                os.chdir(tmp_path)
                with patch.object(sys, "argv", ["emit_sdist_requirements.py", str(req_file)]):
                    with self.assertRaisesRegex(SystemExit, "Invalid IDF inputs file"):
                        esr.main()
            finally:
                os.chdir(old_cwd)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            req_file = tmp_path / "requirements.txt"
            req_file.write_text("requests>=2.28.0\n", encoding="utf-8")
            (tmp_path / "resolved_pins.txt").write_text("not a valid === req ???\n", encoding="utf-8")
            old_cwd = Path.cwd()
            try:
                os.chdir(tmp_path)
                with patch.object(sys, "argv", ["emit_sdist_requirements.py", str(req_file)]):
                    with self.assertRaisesRegex(SystemExit, "Invalid resolved pins file"):
                        esr.main()
            finally:
                os.chdir(old_cwd)

    def test_global_exclude_rules_without_by_platform_are_evaluated(self) -> None:
        assembled = {_req("requests==2.32.0")}
        rules = ExcludeRequirements({_req("requests")})
        result = compute_sdist_requirements(assembled, exclude_rules=rules)
        self.assertEqual(result, assembled)


if __name__ == "__main__":
    unittest.main()
