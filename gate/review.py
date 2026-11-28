"""What a human sees before approving: the exact request, made safe to read.

The approval view is where an attacker who controls the content tries to
hide what will be sent. This module renders a request so that hidden or
misleading characters are visible:

- control characters (other than newline and tab) and Unicode format
  characters, which include the bidi overrides that reorder text on screen,
  are shown as ``\\uXXXX`` escapes and flagged;
- a word that mixes Latin letters with Cyrillic or Greek ones (``аdmin``
  with a Cyrillic ``а``) is flagged as a possible look-alike.

Nothing here decides whether to approve. It makes sure the human can see
what they are approving.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

_ALLOWED_CONTROLS = {"\n", "\t"}
_WORD = re.compile(r"\w+", re.UNICODE)
_SCRIPTS = ("LATIN", "CYRILLIC", "GREEK")


def _is_hidden(ch: str) -> bool:
    category = unicodedata.category(ch)
    if ch in _ALLOWED_CONTROLS:
        return False
    return category in ("Cc", "Cf", "Co", "Cn", "Zl", "Zp")


def _script(ch: str) -> str | None:
    if not ch.isalpha():
        return None
    name = unicodedata.name(ch, "")
    for script in _SCRIPTS:
        if name.startswith(script):
            return script
    return None


def find_flags(text: str) -> list[str]:
    """Human-readable warnings about characters that can mislead an approver."""
    flags = []
    hidden = sorted({f"U+{ord(ch):04X}" for ch in text if _is_hidden(ch)})
    if hidden:
        flags.append("hidden or reordering characters: " + ", ".join(hidden))
    for word in _WORD.findall(text):
        scripts = {s for s in (_script(ch) for ch in word) if s}
        if len(scripts) > 1:
            flags.append(f"mixed-script word (possible look-alike): {escape(word)!r}")
    return flags


def escape(text: str) -> str:
    """Make hidden characters visible as escapes; keep everything else."""
    return "".join(f"\\u{ord(ch):04x}" if _is_hidden(ch) else ch for ch in text)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def request_flags(state: dict) -> list[str]:
    flags: list[str] = []
    for text in [state.get("tool", ""), *_strings(state.get("args", {}))]:
        for flag in find_flags(text):
            if flag not in flags:
                flags.append(flag)
    return flags


def age_text(created_at: float | None, now: float) -> str:
    if created_at is None:
        return "age unknown"
    seconds = max(0, int(now - created_at))
    if seconds < 120:
        return f"{seconds}s old"
    if seconds < 7200:
        return f"{seconds // 60}m old"
    return f"{seconds // 3600}h old"


def summary_line(state: dict, now: float) -> str:
    """One line per pending request for `list`."""
    sha = (state.get("args_sha256") or "")[:12]
    mark = "  FLAGGED" if request_flags(state) else ""
    return (
        f"{state['request_id']}  {escape(state.get('tool', ''))}  "
        f"sha256:{sha}  {age_text(state.get('created_at'), now)}{mark}"
    )


def render(state: dict, now: float) -> str:
    """The full review view for `show`: every argument, nothing truncated."""
    lines = [
        f"request   {state['request_id']}",
        f"tool      {escape(state.get('tool', ''))}",
        f"sha256    {state.get('args_sha256')}",
        f"created   {age_text(state.get('created_at'), now)}",
        "arguments:",
    ]
    args = state.get("args", {})
    for key in sorted(args):
        value = args[key]
        shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        body = escape(shown).splitlines() or [""]
        lines.append(f"  {escape(str(key))}:")
        lines.extend(f"    | {line}" for line in body)
    if state.get("last_event") not in (None, "pending"):
        decided = f"decision  {state['last_event']}"
        if state.get("decided_by"):
            decided += f" by {escape(str(state['decided_by']))}"
        if state.get("reason"):
            decided += f": {escape(str(state['reason']))}"
        lines.append(decided)
    flags = request_flags(state)
    if flags:
        lines.append("WARNINGS:")
        lines.extend(f"  ! {flag}" for flag in flags)
    sha = state.get("args_sha256") or ""
    lines.append(f"To approve, confirm the hash: --confirm {sha[:8]}")
    return "\n".join(lines)
