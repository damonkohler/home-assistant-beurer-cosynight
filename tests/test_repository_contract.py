"""What HACS, hassfest and a person installing the integration rely on."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REPO_URL = "https://github.com/damonkohler/home-assistant-beurer-cosynight"


def _manifest() -> dict[str, Any]:
    path = ROOT / "custom_components" / "beurer_cosynight" / "manifest.json"
    return json.loads(path.read_text("utf-8"))


def test_manifest_names_the_owner_and_the_issue_page() -> None:
    """Criterion 7: whom to ask, and where to report a problem."""
    manifest = _manifest()

    assert "@damonkohler" in manifest["codeowners"]
    assert manifest.get("issue_tracker") == f"{REPO_URL}/issues"


def test_manifest_version_is_the_newest_release() -> None:
    """Criterion 7: the changelog's newest entry is the manifest's version, and
    a release tag on this commit is too."""
    version = _manifest()["version"]

    changelog = (ROOT / "CHANGELOG.md").read_text("utf-8")
    released = re.findall(r"^## \[?(\d+\.\d+\.\d+)\b", changelog, re.MULTILINE)
    assert released[:1] == [version]

    tags = subprocess.run(
        ["git", "-C", str(ROOT), "tag", "--points-at", "HEAD", "--list", "v*"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert tags in ([], [f"v{version}"])


def test_hacs_asks_for_the_home_assistant_the_tests_run_on() -> None:
    """Criterion 7: ``hacs.json`` holds a name and the minimum Home Assistant
    version, which is the one ``requirements-dev.txt`` pins."""
    hacs = json.loads((ROOT / "hacs.json").read_text("utf-8"))
    requirements = (ROOT / "requirements-dev.txt").read_text("utf-8")
    pinned = re.findall(r"^homeassistant==([^\s;]+)", requirements, re.MULTILINE)

    assert set(hacs) == {"name", "homeassistant"}
    assert [hacs["homeassistant"]] == pinned
