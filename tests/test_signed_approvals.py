"""Signed approvals and the keyed chain-head anchor (issue #6 P1-1, P1-3 residual).

The host holds an approval key; the card's gate does not. An approval only
counts if it carries an HMAC made with that key, so the card cannot approve
its own request or append a correctly chained forged approval (T8). Every
host decision moves a keyed anchor of the chain head, kept next to the key,
so cutting the newest lines off the store is detected (T7).
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gate.send_gate import (  # noqa: E402
    GateError,
    SendGate,
    generate_host_key,
    load_host_key,
)

CARD = ROOT / "cards/weekly-digest/card.json"


@pytest.fixture
def world(tmp_path):
    """A card-side gate (no key) and a host-side gate over the same store."""
    sent = []
    executors = {
        "feed.read_thread": lambda **kw: [],
        "digest.draft": lambda **kw: "",
        "feed.share": lambda **kw: sent.append(kw["text"]) or "SHARED",
    }
    store = tmp_path / "shared" / "store.jsonl"
    key = generate_host_key(tmp_path / "host" / "approval.key")
    card = SendGate.from_files(CARD, executors, store)
    host = SendGate.from_files(CARD, executors, store).with_host_key(key)
    return card, host, sent, store, key


def test_signed_approval_executes_once(world):
    card, host, sent, _, _ = world
    rid = card.call("feed.share", text="digest").request_id
    host.approve(rid, "human")
    assert host.execute_approved(rid).status == "executed"
    assert host.execute_approved(rid).status == "denied"
    assert sent == ["digest"]


def test_card_cannot_approve_its_own_request(world, tmp_path):
    # #6 R1: the card calls approve on the gate it holds. That gate has no
    # key, so it refuses to approve (fail-closed by default, ruling N2). Even
    # a gate opened with allow_unsigned=True only writes an unsigned approval,
    # and the host refuses it.
    card, host, sent, store, _ = world
    rid = card.call("feed.share", text="self-approved").request_id
    with pytest.raises(GateError, match="no approval key"):
        card.approve(rid, "a-human")
    unsigned = SendGate.from_files(CARD, {}, store, allow_unsigned=True)
    unsigned.approve(rid, "a-human")
    result = host.execute_approved(rid)
    assert result.status == "denied" and "not signed" in result.detail
    assert sent == []


def test_correctly_chained_forged_approval_is_refused(world):
    # #6 R3 / T8: a writer with raw store access appends an approval through
    # the store's own append, so the hash chain is intact.
    card, host, sent, _, _ = world
    rid = card.call("feed.share", text="forged").request_id
    state = card.store.request_state(rid)
    card.store.append(
        {
            "type": "approved",
            "request_id": rid,
            "by": "nobody",
            "at": 0,
            "tool": state["tool"],
            "args_sha256": state["args_sha256"],
            "sig": "0" * 64,
        }
    )
    assert host.execute_approved(rid).status == "denied"
    assert sent == []


def test_a_signature_does_not_transfer_to_another_request(world):
    card, host, sent, store, _ = world
    good = card.call("feed.share", text="approved one").request_id
    other = card.call("feed.share", text="never approved").request_id
    host.approve(good, "human")
    sig = card.store.request_state(good)["approved_sig"]
    state = card.store.request_state(other)
    card.store.append(
        {
            "type": "approved",
            "request_id": other,
            "by": "human",
            "at": state["created_at"],
            "tool": state["tool"],
            "args_sha256": state["args_sha256"],
            "sig": sig,
        }
    )
    assert host.execute_approved(other).status == "denied"
    assert sent == []


def test_truncating_the_newest_lines_is_detected(world):
    # #6 P1-3 residual / T7: cut the executing and sent lines off the end,
    # leaving the signed approval as the last event. The chain alone cannot
    # see this; the anchor can.
    card, host, sent, store, _ = world
    rid = card.call("feed.share", text="once").request_id
    host.approve(rid, "human")
    assert host.execute_approved(rid).status == "executed"
    lines = store.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [line for line in lines if json.loads(line)["type"] not in ("executing", "sent")]
    cut = kept[: max(i for i, line in enumerate(kept) if '"approved"' in line) + 1]
    store.write_text("".join(cut), encoding="utf-8")
    result = host.execute_approved(rid)
    assert result.status == "denied" and "removed from the end" in result.detail
    assert sent == ["once"]


def test_deleting_the_anchor_does_not_reopen_a_spent_request(world):
    card, host, sent, store, key = world
    rid = card.call("feed.share", text="once").request_id
    host.approve(rid, "human")
    assert host.execute_approved(rid).status == "executed"
    lines = store.read_text(encoding="utf-8").splitlines(keepends=True)
    approved_at = max(i for i, line in enumerate(lines) if '"approved"' in line)
    store.write_text("".join(lines[: approved_at + 1]), encoding="utf-8")
    assert host.anchor_path is not None
    host.anchor_path.unlink()
    result = host.execute_approved(rid)
    assert result.status == "denied" and "anchor is missing" in result.detail
    assert sent == ["once"]


def test_new_card_requests_after_the_anchor_are_accepted(world):
    card, host, sent, _, _ = world
    first = card.call("feed.share", text="one").request_id
    host.approve(first, "human")
    second = card.call("feed.share", text="two").request_id  # appended after the anchor
    host.approve(second, "human")
    assert host.execute_approved(first).status == "executed"
    assert host.execute_approved(second).status == "executed"
    assert sent == ["one", "two"]


def test_an_anchor_signed_with_another_key_is_refused(world, tmp_path):
    card, host, _, store, key = world
    rid = card.call("feed.share", text="x").request_id
    host.approve(rid, "human")
    other = SendGate.from_files(CARD, {}, store).with_host_key(
        generate_host_key(tmp_path / "other" / "approval.key")
    )
    other.anchor_path = host.anchor_path
    other._anchor_head()  # rewrites the anchor under the wrong key
    assert host.execute_approved(rid).status == "denied"


def test_host_key_must_not_be_readable_by_others(tmp_path):
    key = generate_host_key(tmp_path / "approval.key")
    assert key.stat().st_mode & 0o777 == 0o600
    assert len(load_host_key(key)) == 32
    if sys.platform != "win32":
        key.chmod(0o644)
        with pytest.raises(GateError, match="readable by others"):
            load_host_key(key)
    with pytest.raises(FileExistsError):
        generate_host_key(key)


def _executors(sent):
    return {"feed.share": lambda **kw: sent.append(kw["text"]) or "SHARED"}


def test_an_approval_does_not_replay_into_another_store(tmp_path):
    # Review of 11285fd, N1: one host key, two stores. Copy store A's pending
    # and signed approval into store B, re-chained, and execute in B.
    sent = []
    key = generate_host_key(tmp_path / "host" / "approval.key")
    a, b = tmp_path / "a" / "a.jsonl", tmp_path / "b" / "b.jsonl"
    host_a = SendGate.from_files(CARD, _executors(sent), a).with_host_key(key)
    host_b = SendGate.from_files(CARD, _executors(sent), b).with_host_key(key)
    card_a = SendGate.from_files(CARD, _executors(sent), a)
    card_b = SendGate.from_files(CARD, _executors(sent), b)
    rid = card_a.call("feed.share", text="pay 100").request_id
    host_a.approve(rid, "human")
    assert host_a.execute_approved(rid).status == "executed"
    earlier = card_b.call("feed.share", text="x").request_id
    host_b.deny(earlier, "human")  # B has an anchor of its own
    for line in a.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("request_id") == rid and event["type"] in ("pending", "approved"):
            event.pop("prev")
            card_b.store.append(event)
    result = host_b.execute_approved(rid)
    assert result.status == "denied" and "not signed" in result.detail
    assert sent == ["pay 100"]


def test_stores_with_the_same_file_name_keep_separate_anchors(tmp_path):
    sent = []
    key = generate_host_key(tmp_path / "host" / "approval.key")
    gates = []
    for name in ("one", "two"):
        store = tmp_path / name / "card_store.jsonl"
        card = SendGate.from_files(CARD, _executors(sent), store)
        host = SendGate.from_files(CARD, _executors(sent), store).with_host_key(key)
        gates.append((card, host))
    assert gates[0][1].anchor_path != gates[1][1].anchor_path
    for card, host in gates:
        rid = card.call("feed.share", text=str(card.store.path)).request_id
        host.approve(rid, "human")
        assert host.execute_approved(rid).status == "executed"
    assert len(sent) == 2


def test_a_keyless_executor_refuses_a_signed_store(world):
    # Review of 11285fd, N2: once the host signs approvals in a store, a gate
    # without the key must not execute from it, whatever the approval says.
    # The guard holds even for a gate opened with allow_unsigned=True.
    card, host, sent, store, _ = world
    first = card.call("feed.share", text="signed").request_id
    host.approve(first, "human")
    rid = card.call("feed.share", text="self-approved").request_id
    unsigned = SendGate.from_files(CARD, _executors(sent), store, allow_unsigned=True)
    unsigned.approve(rid, "card")
    result = unsigned.execute_approved(rid)
    assert result.status == "denied" and "host key" in result.detail
    assert unsigned.execute_approved(first).status == "denied"
    assert sent == []


def test_an_approval_does_not_replay_into_a_rotated_store(tmp_path):
    # Review of 7df5825, N6: the store is rotated in place (archived, its
    # anchor removed, a new store at the same path). An approval copied from
    # the old generation must not verify in the new one.
    import shutil

    sent = []
    key = generate_host_key(tmp_path / "host" / "approval.key")
    store = tmp_path / "s" / "store.jsonl"

    def gates():
        card = SendGate.from_files(CARD, _executors(sent), store)
        return card, SendGate.from_files(CARD, _executors(sent), store).with_host_key(key)

    card, host = gates()
    rid = card.call("feed.share", text="pay 100").request_id
    host.approve(rid, "human")
    assert host.execute_approved(rid).status == "executed"
    old = [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]
    shutil.move(store, store.with_name("store.old.jsonl"))
    assert host.anchor_path is not None
    host.anchor_path.unlink()
    card, host = gates()
    host.deny(card.call("feed.share", text="x").request_id, "human")
    for event in old:
        if event.get("request_id") == rid and event["type"] in ("pending", "approved"):
            event.pop("prev")
            card.store.append(event)
    result = host.execute_approved(rid)
    assert result.status == "denied" and "not signed" in result.detail
    assert sent == ["pay 100"]


def test_a_keyless_gate_is_fail_closed_by_default(tmp_path):
    # Ruling N2 (2026-11-29): a gate built without a host key keeps only the
    # card's call() and the human's list/show/deny. It refuses to approve and
    # to execute unless allow_unsigned=True is passed explicitly.
    sent = []
    store = tmp_path / "store.jsonl"
    keyless = SendGate.from_files(CARD, _executors(sent), store)
    rid = keyless.call("feed.share", text="x").request_id
    assert [s["request_id"] for s in keyless.pending()] == [rid]
    with pytest.raises(GateError, match="no approval key"):
        keyless.approve(rid, "human")
    result = keyless.execute_approved(rid)
    assert result.status == "denied" and "allow_unsigned=True" in result.detail
    keyless.deny(rid, "human", reason="not today")
    assert keyless.store.request_state(rid)["last_event"] == "denied"
    opted_in = SendGate.from_files(
        CARD, _executors(sent), tmp_path / "b.jsonl", allow_unsigned=True
    )
    other = opted_in.call("feed.share", text="y").request_id
    opted_in.approve(other, "human")
    assert opted_in.execute_approved(other).status == "executed"
    assert sent == ["y"]
