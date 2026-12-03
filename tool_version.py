"""Release identity shared by the UI, assessments and generated artifacts."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
APP_VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
if not re.fullmatch(r"\d+\.\d+\.\d+", APP_VERSION):
    raise ValueError("VERSION must contain a semantic version such as 1.0.0")
VERSION_FIELDS = ("tool_version", "created_with_tool_version", "last_calculated_tool_version")


def release_history():
    releases = []
    for line in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"## \[([^]]+)\] - (\d{4}-\d{2}-\d{2})", line)
        if match:
            releases.append({"version": match[1], "date": match[2], "changes": []})
        elif line.startswith("- ") and releases:
            releases[-1]["changes"].append(line[2:])
    return releases


RELEASE_DATE = next((r["date"] for r in release_history() if r["version"] == APP_VERSION), "")
