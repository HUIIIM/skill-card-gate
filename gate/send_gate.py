"""send_gate: a human-approval gate for outbound agent actions.

The gate sits between an agent and its tools. Every tool is declared at
one of three tiers in a permissions manifest:

    read   - look, search, fetch. Executes immediately.
    draft  - prepare content that stays inside the system (a draft, a
             local file, a queued post). Executes immediately.
    send   - anything that leaves the system or commits you in front of
             another person: sending mail, posting, messaging, paying.
             NEVER executes on the agent's word alone.

A `send` call does not run. It is recorded as a pending approval request
and the agent gets a receipt, not a result. A human reviews the request
out of band (CLI below, or your own UI on top of the store) and either
approves or denies it. Only an approved request can be executed, exactly
once, through `execute_approved`.

Fail-closed rules, everywhere:

- A tool that is not in the manifest is denied. There is no default tier.
- A missing or corrupt manifest denies everything.
- A missing or corrupt approval store blocks every send execution.
- An approval is single-use: execution is claimed under an exclusive
  store lock, so concurrent or repeated execution is denied. Once a
  request has an executing, sent or failed event it never runs again.
- An executor that raises leaves the request failed, not approved: the
  send may have reached the other side, so it is never retried.
- A denial is final for that request.
- A request's lifecycle only moves forward. Its tool and arguments come
  from its first pending event; an event that breaks the lifecycle
  quarantines the request.
- Every store line is hash-chained to the one before it; a broken chain
  makes the store unreadable, which blocks every send.
- With a host key (``SendGate.with_host_key``), an approval only counts if
  it carries an HMAC made with that key, and every host decision moves a
  keyed anchor of the chain head. Code without the key, such as the card,
  cannot forge an approval, and truncating the log below the anchor makes
  the store unreadable.

Every decision is appended to an audit log (JSON lines) that the gate
never rewrites: executed, blocked_pending, approved, denied, sent,
denied_unknown_tool, denied_replay, denied_tamper, failed,
store_unavailable.

This is a reference implementation: one host, a JSON-lines file store
guarded by a file lock, standard library only. The security model is the point; swap the store
for your database and the CLI for your UI without changing the rules.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # Windows
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

TIERS = ("read", "draft", "send")

# Once any of these is recorded for a request, the request is spent: it can
# never execute again, whatever events are appended after it.
TERMINAL_EVENTS = ("executing", "sent", "failed")


def _hash_args(args: dict) -> str:
    """Canonical hash of a request's arguments.

    Computed identically at request time and at execution time, so the
    arguments a human approved can be compared byte-for-byte with the
    arguments about to run.
    """
    canonical = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class GateError(Exception):
    """Raised when the gate refuses an action. Refusal is the default."""


@dataclass
class GateResult:
    status: str  # executed | pending | denied | failed
    tool: str
    detail: str
    request_id: str | None = None
    value: Any = None


GENESIS = "0" * 64

# Allowed lifecycle transitions. Anything else quarantines the request.
TRANSITIONS: dict[str | None, tuple[str, ...]] = {
    None: ("pending",),
    "pending": ("approved", "denied"),
    "approved": ("executing",),
    "executing": ("sent", "failed"),
}


class StoreCorrupt(ValueError):
    """The store cannot be trusted: a line is unreadable or the chain is broken."""


def _line_hash(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


@dataclass
class ApprovalStore:
    """Append-only, hash-chained JSON-lines store for requests and decisions.

    Every line carries ``prev``: the SHA-256 of the line before it (or of
    nothing, for the first line). Reading verifies the whole chain, so a
    line that was edited, removed or reordered makes the store unreadable,
    and every send then fails closed. The chain is tamper-evident, not
    tamper-proof: a writer with raw access can append correctly chained
    lines. ``SendGate.with_host_key`` adds signed approvals and a keyed
    anchor of the chain head outside the store.
    """

    path: Path
    _rlock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)
    _depth: int = field(default=0, repr=False, compare=False)
    _lock_fh: Any = field(default=None, repr=False, compare=False)

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold an exclusive lock on the store across processes and threads.

        The lock lives in a sibling ``<store>.lock`` file. ``fcntl.flock``
        locks are per open file, so separate processes that open the lock
        file each block until the holder releases it. Within a process a
        re-entrant lock serialises threads, so code already holding the
        lock can append without deadlocking.
        """
        with self._rlock:
            if self._depth == 0:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                lock_path = self.path.with_name(self.path.name + ".lock")
                fh = open(lock_path, "a+b")  # closed when the outermost holder exits
                try:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                    elif msvcrt is not None:  # pragma: no cover - Windows
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                except BaseException:
                    fh.close()
                    raise
                self._lock_fh = fh
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0:
                    fh = self._lock_fh
                    self._lock_fh = None
                    try:
                        if fcntl is not None:
                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                        elif msvcrt is not None:  # pragma: no cover - Windows
                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    finally:
                        fh.close()

    def append(self, event: dict) -> None:
        with self.exclusive():
            lines = self._lines()
            prev = _line_hash(lines[-1]) if lines else GENESIS
            line = json.dumps({**event, "prev": prev}, ensure_ascii=False, sort_keys=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def _lines(self) -> list[str]:
        if not self.path.exists():
            return []
        with self.path.open(encoding="utf-8") as fh:
            return [line.strip() for line in fh if line.strip()]

    def events(self) -> list[dict]:
        """Read every event, verifying the hash chain. Raises StoreCorrupt."""
        events = []
        expected = GENESIS
        for number, line in enumerate(self._lines(), start=1):
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise StoreCorrupt(f"line {number} is not JSON: {exc.msg}") from exc
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise StoreCorrupt(f"line {number} is not an event object")
            if event.get("prev") != expected:
                raise StoreCorrupt(f"line {number} breaks the hash chain")
            expected = _line_hash(line)
            events.append(event)
        return events

    def states(self) -> dict[str, dict]:
        """Fold the log into the state of every request, in one pass.

        A request's tool and arguments come only from its first ``pending``
        event; later events can move it along TRANSITIONS but never change
        what it is. An event that does not fit TRANSITIONS quarantines the
        request: ``invalid`` records why and later events are ignored.
        Audit events are observations, never transitions, so they are
        skipped.
        """
        states: dict[str, dict] = {}
        for event in self.events():
            rid = event.get("request_id")
            kind = event["type"]
            if not rid or kind.startswith("audit:"):
                continue
            state = states.get(rid)
            if state is not None and state.get("invalid"):
                continue
            current = state["last_event"] if state else None
            if kind not in TRANSITIONS.get(current, ()):
                if state is None:
                    state = states[rid] = {"request_id": rid, "last_event": None}
                state["invalid"] = f"{kind!r} cannot follow {current!r}"
                continue
            if state is None:
                state = states[rid] = {
                    "request_id": rid,
                    "tool": event.get("tool", ""),
                    "args": event.get("args", {}),
                    "args_sha256": event.get("args_sha256"),
                    "created_at": event.get("created_at"),
                }
            elif kind in ("approved", "denied"):
                state["decided_by"] = event.get("by")
                state["decided_at"] = event.get("at")
                if kind == "denied" and event.get("reason"):
                    state["reason"] = event.get("reason")
                if kind == "approved":
                    state["approved_tool"] = event.get("tool")
                    state["approved_args_sha256"] = event.get("args_sha256")
                    state["approved_sig"] = event.get("sig")
            elif kind == "failed":
                state["error"] = event.get("error")
            state["last_event"] = kind
        return states

    def request_state(self, request_id: str) -> dict | None:
        return self.states().get(request_id)


@dataclass
class SendGate:
    manifest: dict[str, str]  # tool name -> tier
    executors: dict[str, Callable[..., Any]]
    store: ApprovalStore
    audit: ApprovalStore | None = None
    _clock: Callable[[], float] = field(default=time.time)
    # When set, approved sends call the executor with the request id under
    # this keyword, so a remote side can deduplicate retries.
    idempotency_kwarg: str | None = None
    # A request must be decided and executed within this many seconds of
    # being made; after that it is expired and can never run. None = no limit.
    ttl_seconds: float | None = 24 * 3600
    # At most this many requests may wait for a decision at once; further
    # sends are denied instead of burying the approver. None = no limit.
    max_pending: int | None = 100
    # The host's approval key. When set, an approval counts only if it carries
    # an HMAC made with this key, and host decisions keep a keyed anchor of
    # the chain head at anchor_path. The card's gate must never hold it.
    approval_key: bytes | None = field(default=None, repr=False)
    anchor_path: Path | None = None
    # Without a host key a gate is fail-closed: it can take requests, list,
    # show and deny, but it refuses to approve or execute. Set this only to
    # run deliberately unauthenticated (tests, single-process demos): it lets
    # a keyless gate approve and execute unsigned approvals, except on a
    # store the host has already signed.
    allow_unsigned: bool = False

    # -- construction -----------------------------------------------------

    @classmethod
    def from_files(
        cls,
        manifest_path: str | Path,
        executors: dict[str, Callable[..., Any]],
        store_path: str | Path,
        audit_path: str | Path | None = None,
        *,
        allow_unsigned: bool = False,
    ) -> SendGate:
        """Build a gate from a card manifest (``card.json``).

        The gate enforces the same file the validator checks and the host
        shows to users, so the declared tiers and the enforced tiers cannot
        drift apart. A card manifest must carry ``gate.send_requires_human_approval:
        true``; one that opts out is refused. A bare ``{"tools": ...}``
        manifest (the agent-send-gate format) is still accepted. When no
        ``audit_path`` is given, a card's ``gate.audit_log`` is honoured,
        resolved next to the store, so the audit trail is a separate file.
        """
        manifest_path = Path(manifest_path)
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest = {name: spec["tier"] for name, spec in raw["tools"].items()}
        except Exception as exc:  # missing/corrupt manifest -> deny all
            raise GateError(f"manifest unavailable or invalid: {exc}") from exc
        for name, tier in manifest.items():
            if tier not in TIERS:
                raise GateError(f"tool {name!r} declares unknown tier {tier!r}")
        gate_section = raw.get("gate")
        if "card" in raw or gate_section is not None:
            if not isinstance(gate_section, dict):
                raise GateError("card manifest has no 'gate' section")
            if gate_section.get("send_requires_human_approval") is not True:
                raise GateError(
                    "card manifest opts out of human approval "
                    "(gate.send_requires_human_approval must be true)"
                )
            if audit_path is None and isinstance(gate_section.get("audit_log"), str):
                audit_path = Path(store_path).parent / gate_section["audit_log"]
        store = ApprovalStore(Path(store_path))
        audit = ApprovalStore(Path(audit_path)) if audit_path else store
        return cls(
            manifest=manifest,
            executors=executors,
            store=store,
            audit=audit,
            allow_unsigned=allow_unsigned,
        )

    def with_host_key(self, key_file: str | Path) -> SendGate:
        """Return this gate holding the host's approval key.

        The anchor is kept next to the key file, on the host's private
        surface, not next to the store: code that can write the store must
        not be able to roll the anchor back.
        """
        key_file = Path(key_file)
        store_id = _store_id(self.store.path)
        return dataclasses.replace(
            self,
            approval_key=load_host_key(key_file),
            # One anchor per store, even when stores share a file name.
            anchor_path=key_file.with_name(f"{self.store.path.name}.{store_id[:16]}.anchor"),
        )

    # -- agent side -------------------------------------------------------

    def call(self, tool: str, **kwargs: Any) -> GateResult:
        tier = self.manifest.get(tool)
        if tier is None:
            self._audit("denied_unknown_tool", tool=tool)
            return GateResult("denied", tool, f"tool {tool!r} is not declared in the manifest")
        if tier in ("read", "draft"):
            value = self._execute(tool, kwargs)
            self._audit("executed", tool=tool, tier=tier)
            return GateResult("executed", tool, f"tier={tier}", value=value)
        # tier == send: never execute here. Record and hand back a receipt.
        request_id = uuid.uuid4().hex[:12]
        event = {
            "type": "pending",
            "request_id": request_id,
            "tool": tool,
            "args": json.loads(json.dumps(kwargs, ensure_ascii=False, sort_keys=True, default=str)),
            "args_sha256": _hash_args(kwargs),
            "created_at": self._clock(),
        }
        try:
            with self.store.exclusive():
                if self.max_pending is not None and len(self.pending()) >= self.max_pending:
                    self._audit("denied_queue_full", tool=tool)
                    return GateResult(
                        "denied",
                        tool,
                        f"approval queue is full ({self.max_pending} waiting); nothing was sent",
                    )
                self.store.append(event)
        except Exception as exc:
            self._audit("store_unavailable", tool=tool)
            return GateResult("denied", tool, f"approval store unavailable: {exc}")
        self._audit("blocked_pending", tool=tool, request_id=request_id)
        return GateResult(
            "pending",
            tool,
            "send blocked: recorded as a pending approval request; nothing was sent",
            request_id=request_id,
        )

    def card_capability(self) -> Callable[..., GateResult]:
        """The only handle a card should be given: a function that calls tools.

        It exposes ``call`` and nothing else, so card code written against
        it has no ``approve`` or ``execute_approved`` to reach for. This is
        an interface boundary, not a security boundary: code in the same
        Python process can still introspect it. Real isolation means
        running the card in a separate process or sandbox that holds only
        this capability (see docs/THREAT_MODEL.md).
        """

        def call(tool: str, **kwargs: Any) -> GateResult:
            return self.call(tool, **kwargs)

        return call

    # -- human side -------------------------------------------------------

    def approve(self, request_id: str, approver: str, confirm: str | None = None) -> dict:
        """Record an approval.

        ``confirm`` is the second, independent step a human surface should
        require: the first characters (at least 8) of the request's
        ``args_sha256``, which the approver reads from the review view. When
        it is given and does not match, the approval is refused. The CLI
        always requires it.
        """
        with self._locked():
            return self._approve(request_id, approver, confirm)

    def _approve(self, request_id: str, approver: str, confirm: str | None) -> dict:
        if self.approval_key is None and not self.allow_unsigned:
            raise GateError(
                "this gate holds no approval key, so it cannot approve; approve on the "
                "host's surface (with_host_key), or pass allow_unsigned=True to approve "
                "without a signature"
            )
        state = self._require_pending(request_id)
        if confirm is not None:
            sha = state.get("args_sha256") or ""
            given = confirm.strip().lower()
            if len(given) < 8 or not re.fullmatch(r"[0-9a-f]+", given) or not sha.startswith(given):
                raise GateError(
                    "confirmation does not match the request's sha256; "
                    "read the hash from `show` and pass its first 8 or more characters"
                )
        event = {
            "type": "approved",
            "request_id": request_id,
            "by": approver,
            "at": self._clock(),
            # The approval carries the tool and the hash of the exact
            # arguments it approves, so execution can verify all three
            # agree: what was recorded at request time, what the
            # approval carries, and what is about to run.
            "tool": state.get("tool"),
            "args_sha256": state.get("args_sha256"),
        }
        if self.approval_key is not None:
            event["sig"] = self._sign_approval(event, self._epoch())
        self.store.append(event)
        self._anchor_head()
        self._audit("approved", request_id=request_id, by=approver)
        return state

    def deny(self, request_id: str, approver: str, reason: str | None = None) -> dict:
        """Record a final denial. ``reason`` is kept and returned to the card."""
        with self._locked():
            return self._deny(request_id, approver, reason)

    def _deny(self, request_id: str, approver: str, reason: str | None) -> dict:
        state = self._require_pending(request_id)
        event = {"type": "denied", "request_id": request_id, "by": approver, "at": self._clock()}
        if reason:
            event["reason"] = reason
        self.store.append(event)
        self._anchor_head()
        self._audit("denied", request_id=request_id, by=approver)
        return state

    def execute_approved(self, request_id: str) -> GateResult:
        """Run an approved send at most once.

        The check and the claim happen under an exclusive store lock: the
        gate re-reads the store, refuses anything already spent, verifies
        the approval, and appends an ``executing`` claim before releasing
        the lock. A concurrent caller that gets the lock next sees the
        claim and is refused. The executor itself runs outside the lock.
        If it raises, a ``failed`` event is recorded and the request stays
        spent: the send may have reached the other side, so it is never
        retried under the same approval. A new request must be approved.
        """
        try:
            with self.store.exclusive():
                claimed = self._claim(request_id)
        except Exception as exc:
            self._audit("store_unavailable", request_id=request_id)
            return GateResult("denied", "", f"approval store unavailable: {exc}")
        if isinstance(claimed, GateResult):
            return claimed
        tool, args = claimed
        call_args = dict(args)
        if self.idempotency_kwarg:
            call_args[self.idempotency_kwarg] = request_id
        try:
            value = self._execute(tool, call_args)
        except Exception as exc:
            self._append_lifecycle({"type": "failed", "request_id": request_id, "error": repr(exc)})
            self._audit("failed", tool=tool, request_id=request_id)
            return GateResult(
                "failed",
                tool,
                f"executor raised {type(exc).__name__}; the request is spent and "
                "will not be retried. Approve a new request to try again.",
                request_id=request_id,
            )
        self._append_lifecycle({"type": "sent", "request_id": request_id})
        self._audit("sent", tool=tool, request_id=request_id)
        return GateResult(
            "executed", tool, "approved send executed", request_id=request_id, value=value
        )

    def _claim(self, request_id: str) -> GateResult | tuple[str, dict]:
        """Check an approval and claim it. Call only under ``store.exclusive()``."""
        self._check_anchor()
        state = self.store.request_state(request_id)
        if state is None:
            return GateResult("denied", "", f"no such request: {request_id}")
        tool = state.get("tool", "")
        if state.get("last_event") in TERMINAL_EVENTS:
            self._audit("denied_replay", tool=tool, request_id=request_id)
            return GateResult("denied", tool, "already executed; approvals are single-use")
        if state.get("invalid"):
            self._audit("denied_tamper", tool=tool, request_id=request_id)
            return GateResult(
                "denied",
                tool,
                f"request log is inconsistent ({state['invalid']}); it is quarantined",
            )
        if state.get("last_event") == "denied":
            why = f": {state['reason']}" if state.get("reason") else ""
            return GateResult("denied", tool, f"denied by {state.get('decided_by')}{why}")
        if self.approval_key is None and not self.allow_unsigned:
            self._audit("denied_unsigned", tool=tool, request_id=request_id)
            return GateResult(
                "denied",
                tool,
                "this gate holds no approval key, so it executes nothing; execute with "
                "the host key (with_host_key), or pass allow_unsigned=True to run "
                "unsigned approvals",
            )
        if state.get("last_event") != "approved":
            return GateResult("denied", tool, f"request is {state.get('last_event')}, not approved")
        if self._is_expired(state):
            self._audit("denied_expired", tool=tool, request_id=request_id)
            return GateResult("denied", tool, "request expired before it was executed")
        # The approval is bound to the exact tool and arguments recorded at
        # request time. The fold already takes both from the first pending
        # event only; this re-checks the stored hash against the arguments
        # and against what the approval event carries.
        args = state.get("args", {})
        recorded = state.get("args_sha256")
        approved_hash = state.get("approved_args_sha256")
        approved_tool = state.get("approved_tool")
        if (
            recorded is None
            or _hash_args(args) != recorded
            or (approved_hash is not None and approved_hash != recorded)
            or not tool
            or (approved_tool is not None and approved_tool != tool)
        ):
            self._audit("denied_tamper", tool=tool, request_id=request_id)
            return GateResult(
                "denied",
                tool,
                "request mismatch: the tool or arguments to execute do not match "
                "the tool and arguments recorded when the request was approved",
            )
        if self.approval_key is None and self._store_has_signed_approvals():
            # A store the host signs must not be executed by a gate without
            # the key: that gate cannot tell a signed approval from a forged one.
            self._audit("denied_unsigned", tool=tool, request_id=request_id)
            return GateResult(
                "denied",
                tool,
                "this store uses signed approvals; execute with the host key (with_host_key)",
            )
        if self.approval_key is not None:
            sig = state.get("approved_sig")
            expected = self._sign_approval(
                {
                    "type": "approved",
                    "request_id": request_id,
                    "by": state.get("decided_by"),
                    "at": state.get("decided_at"),
                    "tool": approved_tool,
                    "args_sha256": approved_hash,
                },
                self._epoch(),
            )
            if not isinstance(sig, str) or not hmac.compare_digest(sig, expected):
                self._audit("denied_unsigned", tool=tool, request_id=request_id)
                return GateResult(
                    "denied",
                    tool,
                    "the approval is not signed with the host's approval key; "
                    "approve on the host's approval surface",
                )
        self._append_lifecycle({"type": "executing", "request_id": request_id})
        return tool, args

    def _append_lifecycle(self, event: dict) -> None:
        with self.store.exclusive():
            self.store.append({**event, "at": self._clock()})
            self._anchor_head()

    # -- host key: signed approvals and the chain-head anchor --------------

    def _mac(self, payload: dict) -> str:
        """HMAC over the payload and this store's identity.

        Binding the store means an approval or anchor made for one store
        does not verify in another, even under the same host key.
        """
        assert self.approval_key is not None
        bound = {"store": _store_id(self.store.path), **payload}
        message = json.dumps(bound, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hmac.new(self.approval_key, message.encode("utf-8"), hashlib.sha256).hexdigest()

    def _sign_approval(self, event: dict, epoch: str) -> str:
        """Sign an approval for this store and this store generation.

        ``epoch`` is the random value held in the store's anchor. A store
        rotated in place (archived, anchor removed, a new store at the same
        path) gets a new epoch, so approvals from an earlier generation no
        longer verify.
        """
        fields = ("type", "request_id", "by", "at", "tool", "args_sha256")
        return self._mac({"approval": {name: event.get(name) for name in fields}, "epoch": epoch})

    def _read_anchor(self) -> dict | None:
        assert self.anchor_path is not None
        if not self.anchor_path.exists():
            return None
        try:
            anchor = json.loads(self.anchor_path.read_text(encoding="utf-8"))
            return {
                "count": int(anchor["count"]),
                "head": str(anchor["head"]),
                "epoch": str(anchor["epoch"]),
                "mac": str(anchor["mac"]),
            }
        except Exception as exc:
            raise StoreCorrupt(f"the anchor is unreadable: {exc}") from exc

    def _epoch(self) -> str:
        """This store generation's epoch, starting one if it has no anchor yet.

        Call under the lock, after _check_anchor.
        """
        anchor = self._read_anchor()
        if anchor is not None:
            return anchor["epoch"]
        self._anchor_head(epoch=secrets.token_hex(16))
        anchor = self._read_anchor()
        assert anchor is not None
        return anchor["epoch"]

    def _store_has_signed_approvals(self) -> bool:
        return any(e["type"] == "approved" and "sig" in e for e in self.store.events())

    def _anchor_head(self, epoch: str | None = None) -> None:
        """Record the chain head, keyed, after a host write. Call under the lock."""
        if self.approval_key is None or self.anchor_path is None:
            return
        if epoch is None:
            current = self._read_anchor()
            epoch = current["epoch"] if current is not None else secrets.token_hex(16)
        lines = self.store._lines()
        body = {
            "count": len(lines),
            "head": _line_hash(lines[-1]) if lines else GENESIS,
            "epoch": epoch,
        }
        anchor = {**body, "mac": self._mac({"anchor": body})}
        tmp = self.anchor_path.with_name(self.anchor_path.name + ".tmp")
        tmp.write_text(json.dumps(anchor, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.anchor_path)

    def _check_anchor(self) -> None:
        """Refuse a store that was cut back below the last host write.

        Raises StoreCorrupt. Lines after the anchor (new pending requests
        from the card) are fine; the anchored prefix must be intact.
        """
        if self.approval_key is None or self.anchor_path is None:
            return
        lines = self.store._lines()
        anchor = self._read_anchor()
        if anchor is None:
            if self._store_has_signed_approvals():
                raise StoreCorrupt("the store has signed approvals but its anchor is missing")
            return
        count, head = anchor["count"], anchor["head"]
        body = {"count": count, "head": head, "epoch": anchor["epoch"]}
        if not hmac.compare_digest(anchor["mac"], self._mac({"anchor": body})):
            raise StoreCorrupt("the anchor is not signed with the host's approval key")
        if count < 0 or len(lines) < count:
            raise StoreCorrupt(
                f"the store has {len(lines)} lines but the anchor records {count}: "
                "lines were removed from the end"
            )
        if (_line_hash(lines[count - 1]) if count else GENESIS) != head:
            raise StoreCorrupt(f"line {count} does not match the anchored chain head")

    def pending(self) -> list[dict]:
        """Requests awaiting a decision, oldest first.

        Quarantined and expired requests are excluded; see quarantined() and
        expired().
        """
        return [
            state
            for state in self.store.states().values()
            if state.get("last_event") == "pending"
            and not state.get("invalid")
            and not self._is_expired(state)
        ]

    def expired(self) -> list[dict]:
        """Undecided or unexecuted requests older than ttl_seconds."""
        return [
            state
            for state in self.store.states().values()
            if state.get("last_event") in ("pending", "approved")
            and not state.get("invalid")
            and self._is_expired(state)
        ]

    def _is_expired(self, state: dict) -> bool:
        created = state.get("created_at")
        if self.ttl_seconds is None:
            return False
        if not isinstance(created, (int, float)):
            return True  # no trustworthy age: treat as expired, fail closed
        return self._clock() - created > self.ttl_seconds

    def quarantined(self) -> list[dict]:
        """Requests whose log broke the lifecycle rules. They can never execute."""
        return [state for state in self.store.states().values() if state.get("invalid")]

    # -- internals --------------------------------------------------------

    @contextmanager
    def _locked(self) -> Iterator[None]:
        try:
            with self.store.exclusive():
                yield
        except GateError:
            raise
        except Exception as exc:
            raise GateError(f"approval store unavailable: {exc}") from exc

    def _require_pending(self, request_id: str) -> dict:
        self._check_anchor()
        state = self.store.request_state(request_id)
        if state is None:
            raise GateError(f"no such request: {request_id}")
        if state.get("invalid"):
            raise GateError(f"request {request_id} is quarantined: {state['invalid']}")
        if state.get("last_event") == "pending" and self._is_expired(state):
            raise GateError(f"request {request_id} has expired; it can no longer be decided")
        if state.get("last_event") != "pending":
            raise GateError(f"request {request_id} is {state.get('last_event')}, not pending")
        return state

    def _execute(self, tool: str, kwargs: dict) -> Any:
        fn = self.executors.get(tool)
        if fn is None:
            raise GateError(f"no executor registered for declared tool {tool!r}")
        return fn(**kwargs)

    def _audit(self, type_: str, **fields: Any) -> None:
        sink = self.audit or self.store
        try:
            sink.append({"type": f"audit:{type_}", "at": self._clock(), **fields})
        except Exception:
            pass  # audit failure must never turn a refusal into an execution


def _store_id(path: Path) -> str:
    """The identity a host signature is bound to: the store's resolved path.

    Moving a store invalidates its approvals and anchor, which fails closed.
    """
    return hashlib.sha256(str(Path(path).resolve()).encode("utf-8")).hexdigest()


def generate_host_key(path: str | Path) -> Path:
    """Create a new approval key file, readable only by its owner."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(secrets.token_hex(32) + "\n")
    return path


def load_host_key(path: str | Path) -> bytes:
    """Read an approval key file. Refuses a key others can read (POSIX)."""
    path = Path(path)
    try:
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise GateError(f"approval key {path} is readable by others; chmod 600 it")
        key = bytes.fromhex(path.read_text(encoding="ascii").strip())
    except GateError:
        raise
    except Exception as exc:
        raise GateError(f"approval key unavailable: {exc}") from exc
    if len(key) < 32:
        raise GateError("approval key is shorter than 32 bytes")
    return key


def main(argv: list[str] | None = None) -> int:
    from . import review

    parser = argparse.ArgumentParser(prog="send_gate", description="Human side of the send gate")
    parser.add_argument("--store", help="path to the approval store (JSON lines)")
    parser.add_argument(
        "--key-file",
        help="the host's approval key; required to approve. Keep it where the card cannot read it",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("keygen", help="create a new approval key at --key-file (mode 600)")
    sub.add_parser("list", help="one line per pending request; review each with `show`")
    show = sub.add_parser("show", help="the full request: tool, every argument, hash, warnings")
    show.add_argument("request_id")
    approve = sub.add_parser("approve", help="approve after reading `show`")
    approve.add_argument("request_id")
    approve.add_argument("--by", required=True, help="who is deciding (recorded in the audit log)")
    approve.add_argument(
        "--confirm",
        required=True,
        help="the first 8+ characters of the request's sha256, as printed by `show`",
    )
    deny = sub.add_parser("deny", help="deny a request; a denial is final")
    deny.add_argument("request_id")
    deny.add_argument("--by", required=True, help="who is deciding (recorded in the audit log)")
    deny.add_argument("--reason", help="why; kept with the denial and returned to the card")
    args = parser.parse_args(argv)

    if args.cmd == "keygen":
        if not args.key_file:
            parser.error("keygen needs --key-file")
        try:
            print(f"wrote {generate_host_key(args.key_file)}")
        except FileExistsError:
            print(f"refused: {args.key_file} already exists", file=sys.stderr)
            return 1
        return 0
    if not args.store:
        parser.error("--store is required")
    gate = SendGate(manifest={}, executors={}, store=ApprovalStore(Path(args.store)))
    now = time.time()
    try:
        if args.cmd == "list":
            pending, quarantined, expired = gate.pending(), gate.quarantined(), gate.expired()
            for state in pending:
                print(review.summary_line(state, now))
            for state in quarantined:
                print(f"{state['request_id']}  QUARANTINED  {state['invalid']}", file=sys.stderr)
            for state in expired:
                print(f"{state['request_id']}  EXPIRED", file=sys.stderr)
            return 0
        if args.cmd == "show":
            found = gate.store.request_state(args.request_id)
            if found is None:
                raise GateError(f"no such request: {args.request_id}")
            print(review.render(found, now))
            return 0
        if args.cmd == "approve":
            if not args.key_file:
                raise GateError("approve needs --key-file: approvals are signed with the host key")
            gate = gate.with_host_key(args.key_file)
            gate.approve(args.request_id, args.by, confirm=args.confirm)
            print(f"approved {args.request_id} by {args.by}")
        else:
            if args.key_file:
                gate = gate.with_host_key(args.key_file)
            gate.deny(args.request_id, args.by, reason=args.reason)
            print(f"denied {args.request_id} by {args.by}")
    except (OSError, StoreCorrupt) as exc:
        print(f"refused: approval store unreadable: {exc}", file=sys.stderr)
        return 1
    except GateError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
