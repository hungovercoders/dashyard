"""The checks the release workflow makes before it publishes anything."""

import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import release  # noqa: E402

CHANGELOG = (
    "# Changelog\n\nIntro.\n\n## 0.2.0\n\n### Changed\n\n- Sessions.\n\n## 0.1.0\n\nFirst.\n"
)


def test_this_checkouts_version_has_a_changelog_section_and_would_pass_the_tag_check():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    release.check_tag(f"v{version}")
    assert release.notes(version).strip()


def test_notes_are_exactly_that_versions_section():
    assert release.notes("0.2.0", CHANGELOG) == "### Changed\n\n- Sessions.\n"
    assert release.notes("0.1.0", CHANGELOG) == "First.\n"


@pytest.mark.parametrize("tag", ["v9.9.9", "0.1.0", "v0.1", "latest"])
def test_a_tag_that_is_not_the_version_is_refused(tag):
    with pytest.raises(SystemExit, match="pyproject.toml says version"):
        release.check_tag(tag)


def test_a_version_the_changelog_does_not_describe_is_refused():
    with pytest.raises(SystemExit, match="no section '## 0.3.0'"):
        release.notes("0.3.0", CHANGELOG)
    with pytest.raises(SystemExit, match="nothing under"):
        release.notes("0.3.0", CHANGELOG + "\n## 0.3.0\n\n")


def test_the_release_workflow_tests_first_and_stores_no_keys():
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    assert workflow[True] == {"push": {"tags": ["v*"]}}  # ("on" parses as True)
    assert workflow["jobs"]["publish"]["needs"] == "checks"
    assert workflow["jobs"]["checks"]["uses"] == "./.github/workflows/ci.yml"
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert "workflow_call" in ci[True]
    text = (ROOT / ".github/workflows/release.yml").read_text()
    assert "secrets." not in text and "AWS_SECRET" not in text  # a role, not keys
    assert workflow["permissions"] == {"contents": "read"}  # more only where needed


def test_the_image_carries_the_licence():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY LICENSE NOTICE ./" in dockerfile
