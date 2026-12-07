"""Print the GitHub release notes for one version from CHANGELOG.md.

Usage: release_notes.py X.Y.Z

Exits non-zero, printing why, when the section is missing, does not start
with the "Requires DroppedNeedle ..." line, uses a heading outside the
template, or has no link reference at the bottom of the file.
"""

import re
import sys
from pathlib import Path

HEADINGS = ["Upgrade notes", "Added", "Changed", "Fixed", "Removed"]


def notes(changelog: str, version: str) -> str:
    sections = re.split(r"^## ", changelog, flags=re.MULTILINE)
    section = next((s for s in sections if s.startswith(f"[{version}] - ")), None)
    if section is None:
        raise ValueError(f"CHANGELOG.md has no '## [{version}] - <date>' section")
    body = section.split("\n", 1)[1]
    # The link references at the end of the file follow the last section.
    body = re.sub(r"^\[[^\]]+\]: \S+$", "", body, flags=re.MULTILINE).strip()
    if not body.startswith("Requires DroppedNeedle "):
        raise ValueError(f"{version}: first line must be 'Requires DroppedNeedle ...'")
    found = re.findall(r"^### (.+)$", body, flags=re.MULTILINE)
    unknown = [h for h in found if h not in HEADINGS]
    if unknown or not found:
        raise ValueError(f"{version}: headings must be from {HEADINGS}, got {found}")
    if found != sorted(found, key=HEADINGS.index):
        raise ValueError(f"{version}: headings out of order: {found}")
    link = re.search(rf"^\[{re.escape(version)}\]: (\S+)$", changelog, flags=re.MULTILINE)
    if link is None:
        raise ValueError(f"{version}: no '[{version}]: <url>' link at the bottom")
    label = "Full changelog" if "/compare/" in link.group(1) else "Commits"
    return f"{unwrap(body)}\n\n**{label}:** {link.group(1)}\n"


def unwrap(text: str) -> str:
    """Join hard-wrapped lines: GitHub release notes show each newline."""
    out: list[str] = []
    for line in text.split("\n"):
        joins = out and out[-1] and line.strip() and not line.startswith(("- ", "#"))
        if joins:
            out[-1] += " " + line.strip()
        else:
            out.append(line)
    return "\n".join(out)


if __name__ == "__main__":
    try:
        sys.stdout.write(notes(Path("CHANGELOG.md").read_text(), sys.argv[1]))
    except (IndexError, ValueError) as error:
        sys.exit(f"release_notes: {error}")
