"""Generate PyInstaller Windows version.txt from pyproject.toml (single source of truth)."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_PYPROJECT = ROOT_DIR / "pyproject.toml"
DEFAULT_OUTPUT = ROOT_DIR / "version.txt"


def read_pyproject_version(pyproject_path: Path = DEFAULT_PYPROJECT) -> str:
    """Read [project].version from pyproject.toml (works on Python 3.10+ with zero extra deps)."""
    text = pyproject_path.read_text(encoding="utf-8")
    try:
        import tomllib  # Python 3.11+

        data = tomllib.loads(text)
        version = data.get("project", {}).get("version")
        if isinstance(version, str) and version.strip():
            return version.strip()
        raise ValueError(f"Missing [project].version in {pyproject_path}")
    except ImportError:
        pass

    in_project = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_project = line == "[project]"
            continue
        if in_project:
            m = re.match(r'^version\s*=\s*["\']([^"\']+)["\']', line)
            if m:
                return m.group(1).strip()
    raise ValueError(f"Missing [project].version in {pyproject_path}")


def parse_version_tuple(version: str) -> tuple[int, int, int, int]:
    """Convert a version string like '1.8.0' or '1.8.0-rc1' into a 4-int Windows version tuple."""
    core = re.split(r"[-+]", version.strip(), maxsplit=1)[0]
    parts = core.split(".")
    if not parts or len(parts) > 4 or any(not p.isdigit() for p in parts):
        raise ValueError(f"Invalid version string: {version!r}")
    nums = [int(p) for p in parts]
    while len(nums) < 4:
        nums.append(0)
    return (nums[0], nums[1], nums[2], nums[3])


def render_version_txt(version: str) -> str:
    """Render PyInstaller VSVersionInfo text for *version*."""
    vtuple = parse_version_tuple(version)
    tuple_str = f"({vtuple[0]},{vtuple[1]},{vtuple[2]},{vtuple[3]})"
    return (
        "VSVersionInfo(\n"
        "  ffi=FixedFileInfo(\n"
        f"    filevers={tuple_str},\n"
        f"    prodvers={tuple_str},\n"
        "    mask=0x3f,\n"
        "    flags=0x0,\n"
        "    OS=0x40004,\n"
        "    fileType=0x1,\n"
        "    subtype=0x0,\n"
        "    date=(0, 0)\n"
        "  ),\n"
        "  kids=[\n"
        "    StringFileInfo([\n"
        "      StringTable(\n"
        "        u'080404B0',\n"
        "        [\n"
        "          StringStruct(u'CompanyName', u'Muchen'),\n"
        "          StringStruct(u'FileDescription', u'screen-mirroring-capture - capture live stream URLs via fake screen casting'),\n"
        f"          StringStruct(u'FileVersion', u'{version}'),\n"
        "          StringStruct(u'InternalName', u'ScreenMirroringCapture'),\n"
        "          StringStruct(u'LegalCopyright', u'Copyright (C) 2026 Muchen. GPL-3.0'),\n"
        "          StringStruct(u'OriginalFilename', u'ScreenMirroringCapture.exe'),\n"
        "          StringStruct(u'ProductName', u'screen-mirroring-capture'),\n"
        f"          StringStruct(u'ProductVersion', u'{version}'),\n"
        "        ]\n"
        "      )\n"
        "    ]),\n"
        "    VarFileInfo([VarStruct(u'Translation', [2052, 1200])])\n"
        "  ]\n"
        ")\n"
    )


def generate_version_file(
    pyproject_path: Path = DEFAULT_PYPROJECT,
    output_path: Path = DEFAULT_OUTPUT,
    *,
    check_only: bool = False,
) -> tuple[str, bool]:
    """Generate or verify version.txt against pyproject.toml.

    Returns ``(version, up_to_date)``.
    """
    version = read_pyproject_version(pyproject_path)
    expected = render_version_txt(version)
    if check_only:
        current = output_path.read_text(encoding="utf-8") if output_path.exists() else ""
        return version, current.replace("\r\n", "\n") == expected
    output_path.write_text(expected, encoding="utf-8", newline="\n")
    return version, True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync version.txt from pyproject.toml")
    parser.add_argument("--pyproject", type=Path, default=DEFAULT_PYPROJECT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--check", action="store_true", help="Exit non-zero if version.txt is out of date")
    args = parser.parse_args(argv)

    version, ok = generate_version_file(args.pyproject, args.output, check_only=args.check)
    if args.check:
        if not ok:
            print(f"version.txt is out of sync with pyproject.toml ({version})", file=sys.stderr)
            return 1
        print(f"version.txt matches pyproject.toml ({version})")
        return 0
    print(f"Generated {args.output} for version {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
