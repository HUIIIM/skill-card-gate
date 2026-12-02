"""Validate a skill-card manifest against the card schema.

Standard library only. This validator does not restate the rules: it reads
`spec/skill-card.schema.json`, the normative document, and applies it. It
implements the JSON Schema keywords that schema uses and refuses any other
keyword, so the schema cannot grow a rule this validator silently skips.
`tests/test_validator_parity.py` checks it against the `jsonschema` package
on a corpus of good and bad cards.

Key rules the schema carries:

- required sections: card / tools / gate; no unknown keys at any level
- card identity fields present and non-blank, id and version well-formed
- every tool declares exactly one tier in {read, draft, send}
- gate.send_requires_human_approval is true (a card that opts out of
  human approval for sends is not a conforming card)

With ``--against <previous card.json>`` it also reports permission
escalations between two versions of a card and exits 3 when there are any.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).resolve().parent / "skill-card.schema.json"
TIERS = ("read", "draft", "send")

# Keywords that only annotate. Everything else must be implemented below.
_ANNOTATIONS = {"$schema", "$id", "title", "description"}
_IMPLEMENTED = {
    "type",
    "required",
    "properties",
    "additionalProperties",
    "minProperties",
    "propertyNames",
    "pattern",
    "minLength",
    "enum",
    "const",
}
_TYPES: dict[str, Any] = {
    "object": dict,
    "string": str,
    "boolean": bool,
    "array": list,
}


class SchemaError(ValueError):
    """The schema uses a keyword this validator does not implement."""


def load_schema(path: Path = SCHEMA_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _is_type(value: Any, name: str) -> bool:
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    expected = _TYPES.get(name)
    if expected is None:
        raise SchemaError(f"unsupported type {name!r}")
    if expected is not bool and isinstance(value, bool):
        return False
    return isinstance(value, expected)


def _check(value: Any, schema: Any, path: str, errors: list[str]) -> None:
    if schema is True:
        return
    if schema is False:
        errors.append(f"{path or 'manifest'}: is not allowed")
        return
    unknown = set(schema) - _IMPLEMENTED - _ANNOTATIONS
    if unknown:
        raise SchemaError(f"schema keyword(s) not implemented: {sorted(unknown)}")
    where = path or "manifest"

    if "type" in schema and not _is_type(value, schema["type"]):
        errors.append(f"{where}: must be of type {schema['type']}")
        return
    if "const" in schema and value != schema["const"]:
        errors.append(f"{where}: must be {json.dumps(schema['const'])}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{where}: must be one of {schema['enum']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{where}: must not be empty")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{where}: does not match {schema['pattern']}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{where}: missing required {key!r}")
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            errors.append(f"{where}: must declare at least {schema['minProperties']} entry")
        names = schema.get("propertyNames")
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            child = f"{path}.{key}" if path else key
            if names is not None:
                _check(key, names, f"{child} (name)", errors)
            if key in props:
                _check(item, props[key], child, errors)
            elif extra is False:
                errors.append(f"{where}: unknown key {key!r}")
            else:
                _check(item, extra, child, errors)


def validate(manifest: Any, schema: dict | None = None) -> list[str]:
    """Return a list of errors; an empty list means the card conforms."""
    errors: list[str] = []
    _check(manifest, load_schema() if schema is None else schema, "", errors)
    return errors


def escalations(previous: dict, current: dict) -> list[str]:
    """What an update gains over the version a user already installed.

    Spec rule (v0.2): a new version that declares a tool the old one did not,
    or moves a tool to a more powerful tier (read < draft < send), is a new
    install. The host must show the new permissions and get consent again
    before the update runs, as browsers do for extensions.
    """
    rank = {tier: i for i, tier in enumerate(TIERS)}
    old = {name: spec.get("tier") for name, spec in previous.get("tools", {}).items()}
    found = []
    for name, spec in current.get("tools", {}).items():
        tier = spec.get("tier")
        if name not in old:
            found.append(f"new tool {name!r} at tier {tier!r}")
        elif rank.get(tier, len(TIERS)) > rank.get(old[name], -1):
            found.append(f"tool {name!r} raised from {old[name]!r} to {tier!r}")
    return found


def _read(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str]) -> int:
    args = argv[1:]
    previous_path = None
    if len(args) == 3 and args[1] == "--against":
        previous_path = args[2]
        args = args[:1]
    if len(args) != 1:
        print(
            "usage: validate_card.py <card.json> [--against <previous card.json>]", file=sys.stderr
        )
        return 2
    try:
        manifest = _read(args[0])
        previous = _read(previous_path) if previous_path else None
    except (OSError, ValueError) as exc:
        print(f"invalid: cannot read manifest: {exc}")
        return 1
    errors = validate(manifest)
    if errors:
        for err in errors:
            print(f"invalid: {err}")
        return 1
    if previous is not None:
        gained = escalations(previous, manifest)
        if gained:
            for item in gained:
                print(f"escalation: {item}")
            print("this update needs fresh consent: treat it as a new install")
            return 3
    print(
        f"valid: {manifest['card']['id']} v{manifest['card']['version']} "
        f"({len(manifest['tools'])} tools declared)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
