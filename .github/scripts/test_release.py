"""Exercise release checks against isolated source trees and package archives."""
# ruff: noqa: INP001, PT027 - Standalone workflow tests use only the standard library.

import io
import os
import runpy
import subprocess
import sys
import tarfile
import unittest
import zipfile
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
PROJECT = "permit-broadcaster"
VERSION = "1.2.3"
PREFIX = "permit_broadcaster-1.2.3"
METADATA = f"Name: {PROJECT}\nVersion: {VERSION}\n".encode()


class ReleaseChecks(unittest.TestCase):
    def setUp(self) -> None:  # ty: ignore[missing-override-decorator] - Python 3.11 unittest.
        workspace = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(workspace))
        Path("broadcaster/_backends").mkdir(parents=True)
        Path("broadcaster/_backends/memory.py").touch()
        Path("dist").mkdir()
        self.write_version(VERSION)

    @staticmethod
    def write_version(version: str) -> None:
        Path("pyproject.toml").write_text(f'[project]\nname = "{PROJECT}"\nversion = "{version}"\n')
        Path("broadcaster/__init__.py").write_text(f'__version__ = "{version}"\n')

    @staticmethod
    def check_tag(
        tag: str,
        *,
        prerelease: bool = False,
        head: str = "merged",
        ancestor: int = 0,
    ) -> None:
        env = {"RELEASE_TAG": tag, "PRERELEASE": str(prerelease).lower(), "GITHUB_SHA": "merged"}
        git_results = [
            subprocess.CompletedProcess(["git"], 0, stdout=head),
            subprocess.CompletedProcess(["git"], ancestor),
        ]
        with patch.dict(os.environ, env), patch("subprocess.run", side_effect=git_results):
            runpy.run_path(str(SCRIPTS / "check-release.py"), run_name="__main__")

    def test_accepts_matching_stable_and_prerelease_tags(self) -> None:
        for suffix in ("", "a0", "b23", "rc1"):
            self.write_version(VERSION + suffix)
            for prefix in ("", "v"):
                self.check_tag(prefix + VERSION + suffix, prerelease=bool(suffix))

    def test_rejects_malformed_tags_and_inconsistent_release_types(self) -> None:
        for version in ("01.2.3", "1.2", "1.2.3rc01", "1.2.3-dev", "1.2.3\n", "1.2.3+abc"):
            with self.subTest(version=version), self.assertRaisesRegex(SystemExit, "Expected"):
                self.check_tag(version)
        with self.assertRaisesRegex(SystemExit, "prerelease"):
            self.check_tag(VERSION, prerelease=True)
        with self.assertRaisesRegex(SystemExit, "prerelease"):
            self.check_tag("1.2.3rc1")

    def test_rejects_other_versions_or_unmerged_commits(self) -> None:
        with self.assertRaisesRegex(SystemExit, "pyproject"):
            self.check_tag("v1.2.4")
        with self.assertRaisesRegex(SystemExit, "checkout"):
            self.check_tag(VERSION, head="moved")
        with self.assertRaisesRegex(SystemExit, "master"):
            self.check_tag(VERSION, ancestor=1)
        Path("broadcaster/__init__.py").write_text('__version__ = "0.0.1"\n')
        with self.assertRaisesRegex(SystemExit, "__init__"):
            self.check_tag(VERSION)

    @staticmethod
    def build_candidate(*, source_extra: str = "", wheel_metadata: bytes = METADATA) -> None:
        package = [
            "broadcaster/__init__.py",
            "broadcaster/_backends/memory.py",
            "broadcaster/py.typed",
        ]
        with zipfile.ZipFile(f"dist/{PREFIX}-py3-none-any.whl", "w") as wheel:
            for path in package:
                wheel.writestr(path, b"")
            for path in ("WHEEL", "RECORD", "licenses/LICENSE.md"):
                wheel.writestr(f"{PREFIX}.dist-info/{path}", b"")
            wheel.writestr(f"{PREFIX}.dist-info/METADATA", wheel_metadata)
        metadata = ["LICENSE.md", "README.md", "pyproject.toml", "pyproject.toml.orig"]
        with tarfile.open(f"dist/{PREFIX}.tar.gz", "w:gz") as source:
            for path in [*package, *metadata, "PKG-INFO", source_extra]:
                if path:
                    data = METADATA if path == "PKG-INFO" else b""
                    info = tarfile.TarInfo(f"{PREFIX}/{path}")
                    info.size = len(data)
                    source.addfile(info, io.BytesIO(data))

    @staticmethod
    def check_dist() -> None:
        with patch.object(sys, "argv", ["check-dist.py", "dist"]):
            runpy.run_path(str(SCRIPTS / "check-dist.py"), run_name="__main__")

    def test_accepts_exact_archives_and_nested_modules(self) -> None:
        self.build_candidate()
        Path("dist/.gitignore").write_text("*")
        self.check_dist()

    def test_rejects_extra_or_misidentified_distributions(self) -> None:
        self.build_candidate(wheel_metadata=b"Name: another-project\nVersion: 1.2.3\n")
        with self.assertRaisesRegex(SystemExit, "metadata"):
            self.check_dist()
        self.build_candidate(source_extra=".env")
        with self.assertRaisesRegex(SystemExit, "unexpected"):
            self.check_dist()
        self.build_candidate(source_extra="README.md")
        with self.assertRaisesRegex(SystemExit, "duplicate"):
            self.check_dist()
        Path("dist/unexpected.whl").touch()
        with self.assertRaisesRegex(SystemExit, "unexpected.whl"):
            self.check_dist()
