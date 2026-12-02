"""Roadmap #8: the approval surface shows the truth and resists rubber-stamping."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gate import review  # noqa: E402
from gate.send_gate import GateError, SendGate, generate_host_key  # noqa: E402

CARD = ROOT / "cards/weekly-digest/card.json"
RLO, PDF = "‮", "‬"


class Clock:
    """A clock tests can move forward. Starts at real time so CLI runs agree."""

    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


@pytest.fixture
def setup(tmp_path):
    sent = []
    clock = Clock()
    gate = SendGate.from_files(
        CARD,
        {"feed.share": lambda **kw: sent.append(kw) or "ok"},
        tmp_path / "store.jsonl",
        allow_unsigned=True,  # unsigned on purpose: these tests exercise the approval surface
    )
    gate._clock = clock
    return gate, sent, clock, tmp_path / "store.jsonl"


def cli(store, *args):
    return subprocess.run(
        [sys.executable, "-m", "gate.send_gate", "--store", str(store), *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )


# -- what the human sees -----------------------------------------------------


def test_bidi_override_is_flagged_and_shown_escaped():
    flags = review.find_flags(f"Pay {RLO}001${PDF} to Bob")
    assert flags and "U+202E" in flags[0]
    assert review.escape(f"a{RLO}b") == "a\\u202eb"


def test_mixed_script_lookalike_is_flagged():
    assert any("look-alike" in f for f in review.find_flags("mail аdmin@example.com"))
    assert review.find_flags("mail admin@example.com") == []
    assert review.find_flags("Привет мир") == []  # one script is fine


def test_show_renders_every_argument_hash_age_and_warnings(setup):
    gate, _, clock, store = setup
    long_text = "line one\n" + "x" * 5000
    rid = gate.call("feed.share", text=long_text, to=f"аdmin{RLO}").request_id
    clock.t += 300
    out = review.render(gate.store.request_state(rid), clock.t)
    assert "x" * 5000 in out  # nothing truncated
    assert "    | line one" in out
    assert "\\u202e" in out and RLO not in out
    assert "WARNINGS:" in out and "look-alike" in out
    assert "5m old" in out
    assert gate.store.request_state(rid)["args_sha256"] in out


def test_cli_list_never_prints_raw_bidi_and_marks_flagged(setup):
    gate, _, _, store = setup
    gate.call("feed.share", text=f"hi {RLO}evil")
    out = cli(store, "list")
    assert out.returncode == 0
    assert RLO not in out.stdout
    assert "FLAGGED" in out.stdout and "sha256:" in out.stdout


# -- two independent steps ---------------------------------------------------


def test_cli_approve_requires_the_hash_confirmation(setup):
    gate, sent, _, store = setup
    rid = gate.call("feed.share", text="x").request_id
    sha = gate.store.request_state(rid)["args_sha256"]
    key = store.parent / "host" / "approval.key"
    assert cli(store, "--key-file", str(key), "keygen").returncode == 0

    def approve(*extra):
        return cli(store, "--key-file", str(key), "approve", rid, "--by", "h", *extra)

    assert approve().returncode == 2  # --confirm is required
    wrong = approve("--confirm", "deadbeef")
    assert wrong.returncode == 1 and "confirmation does not match" in wrong.stderr
    assert approve("--confirm", sha[:4]).returncode == 1
    unkeyed = cli(store, "approve", rid, "--by", "h", "--confirm", sha[:8])
    assert unkeyed.returncode == 1 and "--key-file" in unkeyed.stderr  # approvals are signed
    ok = approve("--confirm", sha[:8])
    assert ok.returncode == 0, ok.stderr
    assert gate.store.request_state(rid)["last_event"] == "approved"


def test_api_confirmation_mismatch_is_refused(setup):
    gate, _, _, _ = setup
    rid = gate.call("feed.share", text="x").request_id
    with pytest.raises(GateError, match="confirmation does not match"):
        gate.approve(rid, "h", confirm="0" * 8)
    sha = gate.store.request_state(rid)["args_sha256"]
    gate.approve(rid, "h", confirm=sha[:10].upper())
    assert gate.store.request_state(rid)["last_event"] == "approved"


# -- bounded queue and expiry ------------------------------------------------


def test_queue_cap_denies_further_sends(setup):
    gate, sent, _, _ = setup
    gate.max_pending = 3
    results = [gate.call("feed.share", text=str(i)).status for i in range(5)]
    assert results == ["pending"] * 3 + ["denied"] * 2
    assert len(gate.pending()) == 3
    assert any(e["type"] == "audit:denied_queue_full" for e in gate.audit.events())


def test_expired_request_cannot_be_approved_or_executed(setup):
    gate, sent, clock, _ = setup
    rid = gate.call("feed.share", text="x").request_id
    clock.t += gate.ttl_seconds + 1
    assert gate.pending() == []
    assert [e["request_id"] for e in gate.expired()] == [rid]
    with pytest.raises(GateError, match="expired"):
        gate.approve(rid, "h")


def test_approved_but_stale_request_is_not_executed(setup):
    gate, sent, clock, _ = setup
    rid = gate.call("feed.share", text="x").request_id
    gate.approve(rid, "h")
    clock.t += gate.ttl_seconds + 1
    result = gate.execute_approved(rid)
    assert result.status == "denied" and "expired" in result.detail
    assert sent == []


def test_expired_requests_free_the_queue(setup):
    gate, _, clock, _ = setup
    gate.max_pending = 1
    assert gate.call("feed.share", text="a").status == "pending"
    assert gate.call("feed.share", text="b").status == "denied"
    clock.t += gate.ttl_seconds + 1
    assert gate.call("feed.share", text="c").status == "pending"


# -- honest exit codes -------------------------------------------------------


def test_run_card_execute_exit_codes(tmp_path):
    card = ROOT / "cards/weekly-digest/run_card.py"

    def run(*args):
        return subprocess.run(
            [sys.executable, str(card), *args],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            check=False,
        )

    key = tmp_path / "host" / "approval.key"
    generate_host_key(key)
    assert run("execute").returncode == 2  # used to silently re-run the card
    assert run("execute", "nosuchid").returncode == 2  # executing needs the host key
    assert run("execute", "nosuchid", "--key-file", str(key)).returncode == 1  # used to exit 0
    assert run("bogus").returncode == 2


def test_cli_module_runs_without_a_runtime_warning(tmp_path):
    # `python -m gate.send_gate` used to print a RuntimeWarning on every run
    # because the package imported the module eagerly.
    for module in ("gate.send_gate", "gate"):
        out = subprocess.run(
            [sys.executable, "-W", "error", "-m", module, "--store", str(tmp_path / "s"), "list"],
            capture_output=True,
            text=True,
            cwd=ROOT,
            check=False,
        )
        assert out.returncode == 0, out.stderr
        assert out.stderr == ""
