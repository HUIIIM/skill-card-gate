"""The gate's basic promises, restored from HUIIIM/agent-send-gate.

The upstream template ships these as its contract tests. This repo had
dropped them while making the same promises (issue #4, SEC-A7 row), so they
are restored here against the card manifest. Each test names the promise.
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gate.send_gate import GateError, SendGate  # noqa: E402

CARD = ROOT / "cards/weekly-digest/card.json"


@pytest.fixture
def sent_box():
    return []


@pytest.fixture
def gate(tmp_path, sent_box):
    return SendGate.from_files(
        CARD,
        {
            "feed.read_thread": lambda **kw: ["post"],
            "digest.draft": lambda **kw: "draft",
            "feed.share": lambda **kw: sent_box.append(kw) or "SHARED",
        },
        tmp_path / "store.jsonl",
        allow_unsigned=True,  # unsigned on purpose: the contract predates host keys
    )


def test_send_is_blocked_and_nothing_is_sent(gate, sent_box):
    result = gate.call("feed.share", text="hello")
    assert result.status == "pending" and result.request_id
    assert sent_box == []


def test_denied_send_never_executes(gate, sent_box):
    rid = gate.call("feed.share", text="hello").request_id
    gate.deny(rid, "reviewer")
    assert gate.execute_approved(rid).status == "denied"
    with pytest.raises(GateError):
        gate.approve(rid, "reviewer")  # a denial is final
    assert sent_box == []


def test_unapproved_execution_is_denied(gate, sent_box):
    rid = gate.call("feed.share", text="hello").request_id
    assert gate.execute_approved(rid).status == "denied"
    assert sent_box == []


def test_undeclared_tool_is_denied(gate):
    assert gate.call("feed.delete_account").status == "denied"
    assert gate.call("shell.exec", cmd="rm -rf /").status == "denied"


def test_deciding_twice_is_refused(gate):
    rid = gate.call("feed.share", text="hello").request_id
    gate.approve(rid, "reviewer")
    with pytest.raises(GateError):
        gate.approve(rid, "reviewer")
    with pytest.raises(GateError):
        gate.deny(rid, "reviewer")


def test_missing_manifest_denies_everything(tmp_path):
    with pytest.raises(GateError):
        SendGate.from_files(tmp_path / "nope.json", {}, tmp_path / "store.jsonl")


def test_corrupt_store_blocks_execution(gate, tmp_path, sent_box):
    rid = gate.call("feed.share", text="hello").request_id
    gate.approve(rid, "reviewer")
    (tmp_path / "store.jsonl").write_text("not json at all\n")
    assert gate.execute_approved(rid).status == "denied"
    with pytest.raises(GateError):
        gate.approve(rid, "reviewer")
    assert sent_box == []


def test_unwritable_store_denies_the_send(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    g = SendGate.from_files(CARD, {}, blocker / "store.jsonl")  # parent is a file
    assert g.call("feed.share", text="x").status == "denied"


def test_audit_log_records_the_whole_story(gate):
    rid = gate.call("feed.share", text="hello").request_id
    gate.approve(rid, "reviewer")
    gate.execute_approved(rid)
    gate.execute_approved(rid)
    assert gate.audit is not None
    types = [e["type"] for e in gate.audit.events()]
    assert types == [
        "audit:blocked_pending",
        "audit:approved",
        "audit:sent",
        "audit:denied_replay",
    ]
    lifecycle = [e["type"] for e in gate.store.events()]
    assert lifecycle == ["pending", "approved", "executing", "sent"]


def test_manifest_with_unknown_tier_is_refused(tmp_path):
    card = json.loads(CARD.read_text())
    card["tools"]["feed.share"]["tier"] = "auto"
    path = tmp_path / "card.json"
    path.write_text(json.dumps(card))
    with pytest.raises(GateError, match="unknown tier"):
        SendGate.from_files(path, {}, tmp_path / "store.jsonl")
