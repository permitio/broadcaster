"""Fail CI when pytest did not run the selected suite in full."""
# ruff: noqa: INP001 - Standalone CI command.

import sys
import xml.etree.ElementTree as ET

tests = ET.parse(sys.argv[1]).findall(".//testcase")  # noqa: S314 - Local pytest report.
if not tests or any(case.find("skipped") is not None for case in tests):
    raise SystemExit("Expected a nonempty test suite with no skips")
