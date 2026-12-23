"""The release number is written in three places, and they have to agree."""

import tomllib
from pathlib import Path

from src.version import SERVICE_VERSION

ROOT = Path(__file__).parent.parent


def test_the_release_number_agrees_everywhere():
    assert tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"] == SERVICE_VERSION


def test_this_release_has_a_changelog():
    text = (ROOT / "changelog" / f"{SERVICE_VERSION}.md").read_text(encoding="utf-8")
    assert text.startswith(f"# {SERVICE_VERSION}\n")
