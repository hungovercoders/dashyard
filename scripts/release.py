"""Small checks for the release workflow, kept here so they can be tested.

python scripts/release.py check-tag v0.1.0   # the tag must be this checkout's version
python scripts/release.py notes 0.1.0        # that version's section of CHANGELOG.md
"""

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).parent.parent


def version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def check_tag(tag: str) -> None:
    if tag != f"v{version()}":
        raise SystemExit(
            f"the tag is {tag} but pyproject.toml says version {version()}: "
            f"tag v{version()}, or change the version first"
        )
    notes(version())  # and it must have something to say


def notes(wanted: str, changelog: str | None = None) -> str:
    text = changelog if changelog is not None else (ROOT / "CHANGELOG.md").read_text()
    sections = re.split(r"^## ", text, flags=re.M)[1:]
    for section in sections:
        title, _, body = section.partition("\n")
        if title.strip() == wanted:
            if not body.strip():
                raise SystemExit(f"CHANGELOG.md has nothing under '## {wanted}'")
            return body.strip() + "\n"
    raise SystemExit(f"CHANGELOG.md has no section '## {wanted}': describe the release first")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "check-tag":
        check_tag(sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] == "notes":
        print(notes(sys.argv[2]), end="")
    else:
        raise SystemExit(__doc__)
