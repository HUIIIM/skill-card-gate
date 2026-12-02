"""Print the CHANGELOG.md section for a tag, for the GitHub release notes.

The section ends at the next `## [` heading, at the first link reference
definition (`[x.y.z]: https://...`, the footer of a Keep a Changelog file) or
at the end of the file.
"""

import re
import sys
from pathlib import Path

tag = sys.argv[1].lstrip("v")
text = Path("CHANGELOG.md").read_text(encoding="utf-8")
END = r"(?=^## \[|^\[[^\]]+\]:\s|\Z)"  # next release heading, link footer, or end
match = re.search(rf"^## \[{re.escape(tag)}\][^\n]*\n(.*?){END}", text, re.S | re.M)
if match is None:
    sys.exit(f"CHANGELOG.md has no section for {tag}")
print(match.group(1).strip())
