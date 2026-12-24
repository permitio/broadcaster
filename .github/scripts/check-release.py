"""Fail before building a release that does not match master or the committed version."""
# ruff: noqa: INP001 - Standalone CI command.

import os
import re
import subprocess
import tomllib
from pathlib import Path

NUMBER = r"(?:0|[1-9][0-9]*)"
TAG = re.compile(rf"v?{NUMBER}\.{NUMBER}\.{NUMBER}(?P<pre>(?:a|b|rc){NUMBER})?")


def main() -> None:
    """Match the GitHub release, source tree and version without importing project code."""
    tag = os.environ["RELEASE_TAG"]
    match = TAG.fullmatch(tag)
    if not match:
        raise SystemExit("Expected X.Y.Z with optional v prefix and aN, bN or rcN suffix.")
    prerelease = "true" if match["pre"] else "false"
    if os.environ["PRERELEASE"] != prerelease:
        raise SystemExit(f"GitHub's prerelease flag must be {prerelease} for {tag}.")

    version = tag.removeprefix("v")
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    module = Path("broadcaster/__init__.py").read_text()
    if project["version"] != version or f'__version__ = "{version}"' not in module.splitlines():
        raise SystemExit(f"Match pyproject.toml and broadcaster/__init__.py to {tag}.")

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],  # noqa: S607 - Use the runner's Git.
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if head != os.environ["GITHUB_SHA"]:
        raise SystemExit("The checkout does not match the release event's commit.")
    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", "HEAD", "origin/master"],  # noqa: S607 - Runner Git.
        check=False,
    )
    if ancestor.returncode:
        raise SystemExit("The tagged commit must be on master. Check the full history.")


if __name__ == "__main__":
    main()
