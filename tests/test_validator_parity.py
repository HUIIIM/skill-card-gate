"""The stdlib validator and the JSON Schema must agree on every card.

Pattern: every rule has at least one card that must pass and one that must
fail (the GRD-1 corpus pattern from the org standards). Each card is run
through `spec/validate_card.py` and through the `jsonschema` package against
the shipped schema, and the two verdicts must match the expected one.
"""

import copy
import json
import sys
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from spec.validate_card import SchemaError, load_schema, validate  # noqa: E402

SCHEMA = load_schema()
GOOD = json.loads((ROOT / "cards/weekly-digest/card.json").read_text(encoding="utf-8"))


def _with(path, value):
    card = copy.deepcopy(GOOD)
    *parents, last = path
    node = card
    for key in parents:
        node = node[key]
    node[last] = value
    return card


def _without(path):
    card = copy.deepcopy(GOOD)
    *parents, last = path
    node = card
    for key in parents:
        node = node[key]
    del node[last]
    return card


MUST_PASS = {
    "reference card": GOOD,
    "no optional sections": _without(["distribution"]),
    "no homepage": _without(["card", "homepage"]),
    "no audit_log": _without(["gate", "audit_log"]),
    "single read tool": _with(["tools"], {"feed.read_thread": {"tier": "read"}}),
    "tool name with hyphen and underscore": _with(["tools"], {"my-tool_v2.x": {"tier": "draft"}}),
    "attach profile": _with(["distribution", "attach"], "profile"),
    "sandbox false": _with(["distribution", "sandbox"], False),
    "with publisher": _with(
        ["card", "publisher"],
        {"domain": "cards.example.com", "key_id": "2026-key-1", "signature": "A" * 43},
    ),
}

MUST_FAIL = {
    "not an object": [],
    "missing card": _without(["card"]),
    "missing tools": _without(["tools"]),
    "missing gate": _without(["gate"]),
    "opts out of approval": _with(["gate", "send_requires_human_approval"], False),
    "approval as string": _with(["gate", "send_requires_human_approval"], "true"),
    "unknown top-level key": _with(["bypass"], True),
    "unknown card key": _with(["card", "xx"], 1),
    "unknown gate key": _with(["gate", "bypass"], True),
    "unknown tool key": _with(["tools", "feed.share", "run_without_gate"], True),
    "unknown distribution key": _with(["distribution", "x"], 1),
    "tier auto": _with(["tools", "feed.share", "tier"], "auto"),
    "tool without tier": _with(["tools", "feed.share"], {}),
    "tool not an object": _with(["tools", "feed.share"], "send"),
    "no tools": _with(["tools"], {}),
    "empty tool name": _with(["tools"], {"": {"tier": "read"}}),
    "tool name with space": _with(["tools"], {"feed share": {"tier": "read"}}),
    "id uppercase": _with(["card", "id"], "Weekly"),
    "id too short": _with(["card", "id"], "ab"),
    "version two parts": _with(["card", "version"], "1.0"),
    "name blank": _with(["card", "name"], "   "),
    "name empty": _with(["card", "name"], ""),
    "name not a string": _with(["card", "name"], 5),
    "author blank": _with(["card", "author"], " "),
    "homepage not a string": _with(["card", "homepage"], 5),
    "audit_log not a string": _with(["gate", "audit_log"], 3),
    "attach not in enum": _with(["distribution", "attach"], "email"),
    "sandbox not boolean": _with(["distribution", "sandbox"], "yes"),
    "missing entry": _without(["card", "entry"]),
    "missing spec_version": _without(["spec_version"]),
    "unknown spec_version": _with(["spec_version"], "9.9"),
    "publisher missing signature": _with(
        ["card", "publisher"], {"domain": "cards.example.com", "key_id": "k"}
    ),
    "publisher bad domain": _with(
        ["card", "publisher"], {"domain": "not a domain", "key_id": "k", "signature": "A" * 43}
    ),
    "publisher short signature": _with(
        ["card", "publisher"], {"domain": "cards.example.com", "key_id": "k", "signature": "abc"}
    ),
}


def _schema_errors(card):
    return list(jsonschema.Draft202012Validator(SCHEMA).iter_errors(card))


def test_the_schema_itself_is_valid():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


@pytest.mark.parametrize("name", sorted(MUST_PASS))
def test_good_cards_pass_both(name):
    card = MUST_PASS[name]
    assert _schema_errors(card) == []
    assert validate(card) == []


@pytest.mark.parametrize("name", sorted(MUST_FAIL))
def test_bad_cards_fail_both(name):
    card = MUST_FAIL[name]
    assert _schema_errors(card), "the schema accepted it"
    assert validate(card), "the stdlib validator accepted it"


def test_every_schema_rule_has_a_failing_case():
    # A rough coverage check: each constraint keyword in the schema is hit by
    # at least one MUST_FAIL card, judged by jsonschema's own error reports.
    hit = {e.validator for card in MUST_FAIL.values() for e in _schema_errors(card)}
    used = set()

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("properties",):
                    for child in value.values():
                        walk(child)
                elif key in ("additionalProperties", "propertyNames") and isinstance(value, dict):
                    # A sub-schema: jsonschema reports its inner keywords instead.
                    walk(value)
                elif key not in ("$schema", "$id", "title", "description"):
                    used.add(key)

    walk(SCHEMA)
    assert used - {"properties"} <= hit, sorted(used - hit)


def test_validator_refuses_a_schema_keyword_it_does_not_implement():
    schema = copy.deepcopy(SCHEMA)
    schema["properties"]["card"]["properties"]["id"]["maxLength"] = 64
    with pytest.raises(SchemaError, match="maxLength"):
        validate(GOOD, schema)
