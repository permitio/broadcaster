"""Check the wheel and source archive before uploading them as one candidate."""
# ruff: noqa: INP001 - Standalone CI command.

import argparse
import stat
import tarfile
import tomllib
import zipfile
from email.parser import BytesHeaderParser
from pathlib import Path

PROJECT = "permit-broadcaster"


def check_files(actual: list[str], expected: set[str], artifact: Path) -> None:
    """Reject missing files, duplicate paths and unplanned additions."""
    if sorted(actual) != sorted(expected):
        difference = sorted(expected.symmetric_difference(actual))
        raise SystemExit(f"{artifact} has duplicate or unexpected contents. Diff: {difference}")


def check_metadata(data: bytes, version: str, artifact: Path) -> None:
    """Require the exact distribution name and version in each archive."""
    metadata = BytesHeaderParser().parsebytes(data)
    if metadata.get_all("Name") != [PROJECT] or metadata.get_all("Version") != [version]:
        raise SystemExit(f"{artifact} metadata must identify {PROJECT} {version}.")


def main() -> None:
    """Allow only the library, type marker and expected package metadata."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", nargs="?", type=Path, default=Path("dist"))
    dist = parser.parse_args().dist
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    if project["name"] != PROJECT:
        raise SystemExit(f"Expected project name {PROJECT}.")

    version = project["version"]
    prefix = f"{PROJECT.replace('-', '_')}-{version}"
    wheel = dist / f"{prefix}-py3-none-any.whl"
    source = dist / f"{prefix}.tar.gz"
    files = [p.name for p in dist.iterdir() if p.name != ".gitignore"]
    check_files(files, {wheel.name, source.name}, dist)
    if wheel.is_symlink() or source.is_symlink():
        raise SystemExit("Distribution archives cannot be symbolic links.")

    library = {path.as_posix() for path in Path("broadcaster").rglob("*.py")}
    library.update({"broadcaster/__init__.py", "broadcaster/py.typed"})
    with zipfile.ZipFile(wheel) as archive:
        members = archive.infolist()
        if any(stat.S_ISLNK(member.external_attr >> 16) for member in members):
            raise SystemExit(f"{wheel} contains symbolic links.")
        contents = [member.filename for member in members if not member.is_dir()]
        metadata = {"WHEEL", "METADATA", "RECORD", "licenses/LICENSE.md"}
        check_files(contents, library | {f"{prefix}.dist-info/{item}" for item in metadata}, wheel)
        check_metadata(archive.read(f"{prefix}.dist-info/METADATA"), version, wheel)
    with tarfile.open(source, "r:gz") as sdist:
        entries = [item for item in sdist if not item.isdir()]
        if any(not item.isfile() for item in entries):
            raise SystemExit(f"{source} contains links or special files.")
        metadata = {"LICENSE.md", "README.md", "PKG-INFO", "pyproject.toml", "pyproject.toml.orig"}
        expected = {f"{prefix}/{item}" for item in library | metadata}
        check_files([entry.name for entry in entries], expected, source)
        info = sdist.extractfile(f"{prefix}/PKG-INFO")
        if info is None:
            raise SystemExit(f"{source} lacks readable metadata.")
        check_metadata(info.read(), version, source)


if __name__ == "__main__":
    main()
