"""Print the CHANGELOG.md section for a tag, for the GitHub release notes."""

import re
import sys
from pathlib import Path

tag = sys.argv[1].lstrip("v")
text = Path("CHANGELOG.md").read_text(encoding="utf-8")
match = re.search(rf"^## \[{re.escape(tag)}\][^\n]*\n(.*?)(?=^## \[|\Z)", text, re.S | re.M)
if match is None:
    sys.exit(f"CHANGELOG.md has no section for {tag}")
print(match.group(1).strip())
