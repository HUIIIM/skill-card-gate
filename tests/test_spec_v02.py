"""Spec v0.2 additions: version, publisher shape, update escalation, deny reasons."""

import copy
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gate.review import render  # noqa: E402
from gate.send_gate import SendGate  # noqa: E402
from spec.validate_card import escalations, load_schema  # noqa: E402

CARD_PATH = ROOT / "cards/weekly-digest/card.json"
CARD = json.loads(CARD_PATH.read_text(encoding="utf-8"))
VALIDATOR = ROOT / "spec/validate_card.py"


def test_schema_id_is_a_fetchable_raw_url():
    assert load_schema()["$id"].startswith("https://raw.githubusercontent.com/")


def test_reference_card_declares_the_spec_version():
    assert CARD["spec_version"] == "0.2"


def _bumped(**changes):
    card = copy.deepcopy(CARD)
    card["card"]["version"] = "1.1.0"
    for name, tier in changes.items():
        card["tools"][name.replace("__", ".")] = {"tier": tier}
    return card


def test_no_escalation_between_identical_permissions():
    assert escalations(CARD, _bumped()) == []


def test_a_new_tool_is_an_escalation():
    found = escalations(CARD, _bumped(feed__dm="send"))
    assert found == ["new tool 'feed.dm' at tier 'send'"]


def test_raising_a_tier_is_an_escalation_and_lowering_is_not():
    raised = escalations(CARD, _bumped(digest__draft="send"))
    assert raised == ["tool 'digest.draft' raised from 'draft' to 'send'"]
    assert escalations(CARD, _bumped(feed__share="read")) == []


def test_validator_cli_exits_3_on_escalation(tmp_path):
    new = tmp_path / "card.json"
    new.write_text(json.dumps(_bumped(digest__draft="send")))

    def run(*args):
        return subprocess.run(
            [sys.executable, str(VALIDATOR), *args], capture_output=True, text=True, check=False
        )

    same = run(str(CARD_PATH), "--against", str(CARD_PATH))
    assert same.returncode == 0 and "valid:" in same.stdout
    up = run(str(new), "--against", str(CARD_PATH))
    assert up.returncode == 3
    assert "escalation: tool 'digest.draft' raised" in up.stdout
    assert run(str(new), "--against").returncode == 2


def test_deny_reason_is_kept_shown_and_returned_to_the_card(tmp_path):
    gate = SendGate.from_files(CARD_PATH, {}, tmp_path / "store.jsonl")
    rid = gate.call("feed.share", text="x").request_id
    gate.deny(rid, "reviewer", reason="links to an unvetted site")
    state = gate.store.request_state(rid)
    assert state["reason"] == "links to an unvetted site"
    assert "decision  denied by reviewer: links to an unvetted site" in render(state, 0)
    result = gate.execute_approved(rid)
    assert result.status == "denied"
    assert result.detail == "denied by reviewer: links to an unvetted site"


def test_cli_deny_records_the_reason(tmp_path):
    store = tmp_path / "store.jsonl"
    gate = SendGate.from_files(CARD_PATH, {}, store)
    rid = gate.call("feed.share", text="x").request_id
    out = subprocess.run(
        [
            sys.executable,
            "-m",
            "gate.send_gate",
            "--store",
            str(store),
            "deny",
            rid,
            "--by",
            "h",
            "--reason",
            "off-topic",
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert out.returncode == 0
    assert gate.store.request_state(rid)["reason"] == "off-topic"
