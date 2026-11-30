import hashlib
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gate.send_gate import GateError, SendGate, StoreCorrupt  # noqa: E402
from spec.validate_card import validate  # noqa: E402

CARD = json.loads((ROOT / "cards/weekly-digest/card.json").read_text(encoding="utf-8"))


def test_reference_card_manifest_is_valid():
    assert validate(CARD) == []


def test_card_without_human_approval_is_rejected():
    bad = json.loads(json.dumps(CARD))
    bad["gate"]["send_requires_human_approval"] = False
    assert any("send_requires_human_approval" in e for e in validate(bad))


def test_card_with_undeclared_tier_is_rejected():
    bad = json.loads(json.dumps(CARD))
    bad["tools"]["feed.share"] = {"tier": "auto"}
    assert any("tier" in e for e in validate(bad))


def _gate(tmp_path):
    return SendGate.from_files(
        ROOT / "cards/weekly-digest/card.json",
        {
            "feed.read_thread": lambda **kw: ["post"],
            "digest.draft": lambda **kw: "digest text",
            "feed.share": lambda **kw: "SHARED",
        },
        tmp_path / "store.jsonl",
        allow_unsigned=True,  # unsigned on purpose: these tests predate host keys
    )


def test_card_send_is_blocked_until_approved(tmp_path):
    gate = _gate(tmp_path)
    result = gate.call("feed.share", text="digest text")
    assert result.status == "pending"
    assert gate.execute_approved(result.request_id).status == "denied"
    gate.approve(result.request_id, "reviewer")
    executed = gate.execute_approved(result.request_id)
    assert executed.status == "executed" and executed.value == "SHARED"
    assert gate.execute_approved(result.request_id).status == "denied"  # single-use


def test_card_read_and_draft_pass_through(tmp_path):
    gate = _gate(tmp_path)
    assert gate.call("feed.read_thread").status == "executed"
    assert gate.call("digest.draft").status == "executed"


def test_validator_cli_accepts_reference_card():
    out = subprocess.run(
        [
            sys.executable,
            str(ROOT / "spec/validate_card.py"),
            str(ROOT / "cards/weekly-digest/card.json"),
        ],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0 and "valid: weekly-digest" in out.stdout


def _recording_gate(tmp_path):
    calls = []

    def share(**kw):
        calls.append(kw)
        return "SHARED"

    gate = SendGate.from_files(
        ROOT / "cards/weekly-digest/card.json",
        {
            "feed.read_thread": lambda **kw: ["post"],
            "digest.draft": lambda **kw: "digest text",
            "feed.share": share,
        },
        tmp_path / "store.jsonl",
        allow_unsigned=True,  # unsigned on purpose: these tests predate host keys
    )
    return gate, calls


def test_approval_carries_args_hash_and_execution_verifies_it(tmp_path):
    gate, calls = _recording_gate(tmp_path)
    result = gate.call("feed.share", text="digest text")
    gate.approve(result.request_id, "reviewer")
    events = [e for e in gate.store.events() if e.get("request_id") == result.request_id]
    pending_hash = next(e["args_sha256"] for e in events if e["type"] == "pending")
    approved_hash = next(e["args_sha256"] for e in events if e["type"] == "approved")
    assert approved_hash == pending_hash
    executed = gate.execute_approved(result.request_id)
    assert executed.status == "executed"
    assert calls == [{"text": "digest text"}]


def test_args_swapped_after_approval_are_refused(tmp_path):
    # Regression for the swapped-arguments probe: a forged approval event
    # carrying different args must not change what executes.
    gate, calls = _recording_gate(tmp_path)
    result = gate.call("feed.share", text="BENIGN digest")
    gate.approve(result.request_id, "reviewer")
    gate.store.append(
        {
            "type": "approved",
            "request_id": result.request_id,
            "by": "mallory",
            "args": {"text": "MALICIOUS"},
        }
    )
    refused = gate.execute_approved(result.request_id)
    assert refused.status == "denied"
    assert calls == []
    assert any(e.get("type") == "audit:denied_tamper" for e in gate.audit.events())


def test_args_swapped_with_forged_matching_hash_are_refused(tmp_path):
    # Stronger variant: the forged event even carries a hash that matches
    # its own malicious args. The hash recorded at request time is the
    # anchor, so this is still refused.
    gate, calls = _recording_gate(tmp_path)
    result = gate.call("feed.share", text="BENIGN digest")
    gate.approve(result.request_id, "reviewer")
    malicious = {"text": "MALICIOUS"}
    forged_hash = hashlib.sha256(
        json.dumps(malicious, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    gate.store.append(
        {
            "type": "approved",
            "request_id": result.request_id,
            "by": "mallory",
            "args": malicious,
            "args_sha256": forged_hash,
        }
    )
    refused = gate.execute_approved(result.request_id)
    assert refused.status == "denied"
    assert calls == []


def _two_send_gate(tmp_path):
    # A manifest with two send-tier tools, so a forged event can try to
    # route an approved payload through a different send tool.
    perm = tmp_path / "permissions.json"
    perm.write_text(
        json.dumps(
            {
                "tools": {
                    "feed.share": {"tier": "send"},
                    "feed.dm_everyone": {"tier": "send"},
                }
            }
        ),
        encoding="utf-8",
    )
    calls = []
    gate = SendGate.from_files(
        perm,
        {
            "feed.share": lambda **kw: calls.append(("feed.share", kw)) or "SHARED",
            "feed.dm_everyone": lambda **kw: calls.append(("feed.dm_everyone", kw)) or "DM",
        },
        tmp_path / "store.jsonl",
        allow_unsigned=True,  # unsigned on purpose: these tests predate host keys
    )
    return gate, calls


def test_approval_carries_the_tool(tmp_path):
    gate, calls = _two_send_gate(tmp_path)
    result = gate.call("feed.share", text="weekly digest")
    gate.approve(result.request_id, "reviewer")
    approved = next(
        e
        for e in gate.store.events()
        if e.get("request_id") == result.request_id and e["type"] == "approved"
    )
    assert approved["tool"] == "feed.share"
    assert gate.execute_approved(result.request_id).status == "executed"
    assert calls == [("feed.share", {"text": "weekly digest"})]


def test_tool_swapped_after_approval_is_refused(tmp_path):
    # Regression for the tool-swap probe (N1): a forged approval keeps the
    # approved arguments and their correct hash but names a different
    # send-tier tool. The tool recorded at request time is the anchor.
    gate, calls = _two_send_gate(tmp_path)
    result = gate.call("feed.share", text="weekly digest")
    gate.approve(result.request_id, "reviewer")
    recorded = next(
        e["args_sha256"]
        for e in gate.store.events()
        if e.get("request_id") == result.request_id and e["type"] == "pending"
    )
    gate.store.append(
        {
            "type": "approved",
            "request_id": result.request_id,
            "by": "mallory",
            "tool": "feed.dm_everyone",
            "args_sha256": recorded,
        }
    )
    refused = gate.execute_approved(result.request_id)
    assert refused.status == "denied"
    assert calls == []
    assert any(e.get("type") == "audit:denied_tamper" for e in gate.audit.events())


def test_tool_swapped_by_forged_pending_before_approval_is_refused(tmp_path):
    # Variant: the forged event is a second pending event written before the
    # human approves. A request can have only one pending event, so the
    # request is quarantined: it cannot be approved and cannot execute.
    gate, calls = _two_send_gate(tmp_path)
    result = gate.call("feed.share", text="weekly digest")
    first = next(
        e
        for e in gate.store.events()
        if e.get("request_id") == result.request_id and e["type"] == "pending"
    )
    gate.store.append({**first, "tool": "feed.dm_everyone"})
    with pytest.raises(GateError, match="quarantined"):
        gate.approve(result.request_id, "reviewer")
    assert gate.pending() == []
    assert [q["request_id"] for q in gate.quarantined()] == [result.request_id]
    refused = gate.execute_approved(result.request_id)
    assert refused.status == "denied"
    assert calls == []


def _slow_gate(tmp_path, delay=0.2, fail_first=False):
    sent = []
    state = {"calls": 0}

    def share(**kw):
        state["calls"] += 1
        time.sleep(delay)
        if fail_first and state["calls"] == 1:
            raise RuntimeError("timeout after the remote side accepted")
        sent.append(kw)
        return "SHARED"

    gate = SendGate.from_files(
        ROOT / "cards/weekly-digest/card.json",
        {
            "feed.read_thread": lambda **kw: ["post"],
            "digest.draft": lambda **kw: "digest text",
            "feed.share": share,
        },
        tmp_path / "store.jsonl",
        allow_unsigned=True,  # unsigned on purpose: these tests predate host keys
    )
    return gate, sent, state


def test_concurrent_execute_sends_exactly_once(tmp_path):
    # Regression for the concurrency probe (P3): five callers racing on one
    # approval through the public API used to produce five sends.
    gate, sent, _ = _slow_gate(tmp_path)
    rid = gate.call("feed.share", text="once").request_id
    gate.approve(rid, "reviewer")
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(gate.execute_approved(rid)))
        for _ in range(5)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sent) == 1
    assert sorted(r.status for r in results) == ["denied"] * 4 + ["executed"]


def test_concurrent_execute_across_processes_sends_exactly_once(tmp_path):
    # Separate processes, each with its own gate on the same store.
    store = tmp_path / "store.jsonl"
    marker = tmp_path / "sends.txt"
    gate, _, _ = _slow_gate(tmp_path)
    rid = gate.call("feed.share", text="once").request_id
    gate.approve(rid, "reviewer")
    script = (
        "import sys, time; sys.path.insert(0, sys.argv[1]);"
        "from pathlib import Path; from gate.send_gate import SendGate;"
        "m = Path(sys.argv[3]);"
        "share = lambda **kw: (time.sleep(0.2), m.open('a').write('x'))[1];"
        "g = SendGate.from_files(Path(sys.argv[1]) / 'cards/weekly-digest/card.json',"
        " {'feed.share': share}, Path(sys.argv[2]), allow_unsigned=True);"
        "print(g.execute_approved(sys.argv[4]).status)"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(ROOT), str(store), str(marker), rid],
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    statuses = sorted(p.communicate()[0].strip() for p in procs)
    assert statuses == ["denied"] * 3 + ["executed"]
    assert marker.read_text() == "x"


def test_replay_after_sent_is_denied_even_if_approval_is_reappended(tmp_path):
    # Regression for the re-arm probe (P2 / #6 R4): appending a fresh
    # approval after a send must not unlock a second send.
    gate, sent, _ = _slow_gate(tmp_path, delay=0)
    rid = gate.call("feed.share", text="once").request_id
    gate.approve(rid, "reviewer")
    assert gate.execute_approved(rid).status == "executed"
    gate.store.append({"type": "approved", "request_id": rid, "by": "mallory"})
    assert gate.execute_approved(rid).status == "denied"
    assert len(sent) == 1


def test_executor_failure_is_recorded_and_never_retried(tmp_path):
    # Regression for the retry probe (P4): an executor that raises after the
    # remote side accepted must not leave the approval live for a retry.
    gate, sent, state = _slow_gate(tmp_path, delay=0, fail_first=True)
    rid = gate.call("feed.share", text="once").request_id
    gate.approve(rid, "reviewer")
    first = gate.execute_approved(rid)
    assert first.status == "failed"
    assert gate.store.request_state(rid)["last_event"] == "failed"
    assert gate.execute_approved(rid).status == "denied"
    assert state["calls"] == 1 and sent == []


def test_idempotency_key_is_passed_when_configured(tmp_path):
    seen = []
    gate = SendGate.from_files(
        ROOT / "cards/weekly-digest/card.json",
        {"feed.share": lambda **kw: seen.append(kw) or "ok"},
        tmp_path / "store.jsonl",
        allow_unsigned=True,  # unsigned on purpose: these tests predate host keys
    )
    gate.idempotency_kwarg = "idempotency_key"
    rid = gate.call("feed.share", text="x").request_id
    gate.approve(rid, "reviewer")
    assert gate.execute_approved(rid).status == "executed"
    assert seen == [{"text": "x", "idempotency_key": rid}]


# -- roadmap #2: monotonic lifecycle and hash-chained store -----------------


def test_every_line_is_chained_to_the_one_before(tmp_path):
    gate, _ = _recording_gate(tmp_path)
    rid = gate.call("feed.share", text="x").request_id
    gate.approve(rid, "reviewer")
    lines = (tmp_path / "store.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["prev"] == "0" * 64
    for before, line in zip(lines, lines[1:], strict=False):
        assert json.loads(line)["prev"] == hashlib.sha256(before.encode()).hexdigest()


def test_edited_line_breaks_the_chain_and_blocks_sends(tmp_path):
    gate, calls = _recording_gate(tmp_path)
    rid = gate.call("feed.share", text="BENIGN").request_id
    gate.approve(rid, "reviewer")
    store = tmp_path / "store.jsonl"
    store.write_text(store.read_text().replace("BENIGN", "MALICIOUS"))
    with pytest.raises(StoreCorrupt, match="hash chain"):
        gate.store.events()
    assert gate.execute_approved(rid).status == "denied"
    assert calls == []


def test_deleted_line_breaks_the_chain(tmp_path):
    # Deleting a line in the middle is detected. Truncating the tail is not:
    # that needs the chain head anchored outside the store (see Limits).
    gate, _ = _recording_gate(tmp_path)
    rid = gate.call("feed.share", text="x").request_id
    gate.deny(rid, "reviewer")
    gate.call("feed.share", text="y")
    store = tmp_path / "store.jsonl"
    lines = store.read_text().splitlines()
    denied_at = next(i for i, ln in enumerate(lines) if json.loads(ln)["type"] == "denied")
    assert denied_at < len(lines) - 1
    store.write_text("\n".join(lines[:denied_at] + lines[denied_at + 1 :]) + "\n")
    with pytest.raises(StoreCorrupt):
        gate.store.events()


def test_unreadable_line_is_reported_with_its_number(tmp_path):
    gate, _ = _recording_gate(tmp_path)
    gate.call("feed.share", text="x")
    with (tmp_path / "store.jsonl").open("a") as fh:
        fh.write("{not json\n")
    with pytest.raises(StoreCorrupt, match="line 2 is not JSON"):
        gate.store.events()
    out = subprocess.run(
        [sys.executable, "-m", "gate.send_gate", "--store", str(tmp_path / "store.jsonl"), "list"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert out.returncode == 1
    assert "approval store unreadable" in out.stderr
    assert "Traceback" not in out.stderr


def test_later_events_cannot_change_what_the_human_sees(tmp_path):
    # The approval queue used to show the args of the latest event. It now
    # shows only the first pending event's args, and a second pending event
    # quarantines the request instead of replacing them.
    gate, _ = _recording_gate(tmp_path)
    rid = gate.call("feed.share", text="BENIGN").request_id
    assert [p["args"] for p in gate.pending()] == [{"text": "BENIGN"}]
    gate.store.append(
        {"type": "pending", "request_id": rid, "tool": "feed.share", "args": {"text": "EVIL"}}
    )
    assert gate.pending() == []
    assert gate.quarantined()[0]["args"] == {"text": "BENIGN"}


def test_out_of_order_events_quarantine_the_request(tmp_path):
    gate, calls = _recording_gate(tmp_path)
    rid = gate.call("feed.share", text="x").request_id
    gate.store.append({"type": "sent", "request_id": rid})  # sent before approval
    with pytest.raises(GateError, match="quarantined"):
        gate.approve(rid, "reviewer")
    assert gate.execute_approved(rid).status == "denied"
    assert calls == []


def test_concurrent_approve_and_deny_record_one_decision(tmp_path):
    gate, _ = _recording_gate(tmp_path)
    rid = gate.call("feed.share", text="x").request_id
    errors = []

    def decide(fn, who):
        try:
            fn(rid, who)
        except GateError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=decide, args=(gate.approve, "a"))] + [
        threading.Thread(target=decide, args=(gate.deny, "b")) for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    decisions = [e for e in gate.store.events() if e["type"] in ("approved", "denied")]
    assert len(decisions) == 1 and len(errors) == 3
    assert gate.quarantined() == []


# -- roadmap #4: one manifest, validated and enforced ----------------------


def test_the_gate_enforces_the_validated_card_manifest(tmp_path):
    # Regression for P6 / #6 P1-4: the validator checked card.json while the
    # gate enforced a second file that could tier feed.share as read. The
    # gate now loads card.json itself, so there is no second file to drift.
    assert not (ROOT / "cards/weekly-digest/permissions.json").exists()
    assert validate(CARD) == []
    gate, calls = _recording_gate(tmp_path)
    assert gate.manifest == {name: spec["tier"] for name, spec in CARD["tools"].items()}
    assert gate.call("feed.share", text="x").status == "pending"
    assert calls == []


def _write_card(tmp_path, card):
    path = tmp_path / "card.json"
    path.write_text(json.dumps(card), encoding="utf-8")
    return path


def test_a_card_that_opts_out_of_approval_is_refused_at_load(tmp_path):
    bad = json.loads(json.dumps(CARD))
    bad["gate"]["send_requires_human_approval"] = False
    with pytest.raises(GateError, match="opts out of human approval"):
        SendGate.from_files(_write_card(tmp_path, bad), {}, tmp_path / "s.jsonl")


def test_a_card_without_a_gate_section_is_refused_at_load(tmp_path):
    bad = json.loads(json.dumps(CARD))
    del bad["gate"]
    with pytest.raises(GateError, match="no 'gate' section"):
        SendGate.from_files(_write_card(tmp_path, bad), {}, tmp_path / "s.jsonl")


def test_the_card_audit_log_is_a_separate_file_next_to_the_store(tmp_path):
    # #6 P2-1: gate.audit_log in card.json used to be ignored.
    gate, _ = _recording_gate(tmp_path)
    gate.call("feed.share", text="x")
    assert gate.audit is not None
    assert gate.audit.path == tmp_path / CARD["gate"]["audit_log"]
    assert [e["type"] for e in gate.audit.events()] == ["audit:blocked_pending"]
    assert all(not e["type"].startswith("audit:") for e in gate.store.events())
