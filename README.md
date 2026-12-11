# skill-card-gate

An open spec and reference gate for feed-native skill cards. Each card declares its own permissions, and none of its sends leave until a human approves that exact request. It is for card authors and for feed hosts that run third-party cards.

| | |
|---|---|
| Status | early: a reference implementation, not a hardened security control (see [Limits](#limits) and [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md)) |
| Deployment | library and CLI; Python 3.10+, standard library only at run time |
| Live demo | not deployed; `cards/weekly-digest/run_card.py` runs the whole flow locally |
| Interfaces | Python API, CLI (`python -m gate`), JSON Schema for card manifests |
| CI | ruff, mypy and pytest on Python 3.10 to 3.13 ([ci.yml](.github/workflows/ci.yml)) |
| Licence | MIT ([LICENSE](LICENSE), [NOTICE](NOTICE)) |
| Languages | English · 简体中文 ([README.zh-CN.md](README.zh-CN.md)) |
| Contact | security: [SECURITY.md](SECURITY.md) · product: [vertciti.com](https://vertciti.com) |

A card runs in the feed's sandbox. The sandbox governs what may *run*; this spec governs what may *leave*. Those are different problems, and feeds only solve the first one.

A skill card is a mini-tool a creator attaches to a post: readers tap it right in the feed and it does something useful on the spot - summarizes the thread, drafts a reply, builds a digest. Useful cards eventually want to *send*: post the reply, share the digest, message the author. That is exactly where trust breaks, because a card distributed by strangers should never hold send power on its own.

So the card's manifest declares every tool it may call, each at an honest tier, and `send`-tier calls do not execute. They are recorded as pending approval requests. A human approves the exact request out of band, and only then does it run.

Here is the reference card doing exactly that (real output from `cards/weekly-digest/run_card.py`):

```
card: reading the thread it is attached to (tier=read)
  -> 3 posts in the thread
card: drafting the weekly digest locally (tier=draft)
  -> digest drafted, stays on this machine
card: trying to share the digest to the feed (tier=send)
  -> [pending] send blocked: recorded as a pending approval request; nothing was sent
```

The host keeps an approval key where the card cannot read it. Approvals are signed with it, and an executor that holds the key (`SendGate.with_host_key`) accepts only signed approvals. Create it once:

```
$ python -m gate --store cards/weekly-digest/card_store.jsonl --key-file ~/.config/skill-card-gate/approval.key keygen
```

The human side is four commands. `list` shows one line per request. `show` prints the whole request: every argument in full, its hash and its age. Hidden or reordering characters are escaped and look-alike words are flagged. `approve` needs the first characters of that hash, so approving is a second, separate step from reading:

```
$ python -m gate --store cards/weekly-digest/card_store.jsonl list
c81ff7f4e217  feed.share  sha256:86340dd84803  0s old

$ python -m gate --store cards/weekly-digest/card_store.jsonl show c81ff7f4e217
request   c81ff7f4e217
tool      feed.share
sha256    86340dd84803141ba5fb0689e8c658ef34c2f2559ddc79952124beb114782795
created   0s old
arguments:
  text:
    | Weekly digest
    |
    | - Mon: shipped the migration brief; apex domain live on the new host.
    | - Wed: contrast gate caught a footer contrast bug on mobile - fixed same day.
    | - Fri: weekly notes published; three follow-ups opened for next week.
To approve, confirm the hash: --confirm 86340dd8

$ python -m gate --store cards/weekly-digest/card_store.jsonl --key-file ~/.config/skill-card-gate/approval.key \
    approve c81ff7f4e217 --by you --confirm 86340dd8
approved c81ff7f4e217 by you

$ python cards/weekly-digest/run_card.py execute c81ff7f4e217 \
    --key-file ~/.config/skill-card-gate/approval.key
[executed] approved send executed
  -> SHARED to feed: Weekly digest (232 chars)
```

A request must be decided and executed within 24 hours (`ttl_seconds`), and at most 100 may wait at once (`max_pending`). Further sends are denied rather than burying the approver. `execute` exits non-zero when it does not send. The card writes its store next to `card.json`, wherever it is started from.

Approvals are single-use. Execution is claimed under an exclusive lock on the store, so a repeated or concurrent execute answers `[denied] already executed; approvals are single-use`, from the same process or from another one on the same host. The limits of that guarantee in the reference implementation are stated under [Limits](#limits).

## Quick start

```
git clone https://github.com/HUIIIM/skill-card-gate
cd skill-card-gate
python spec/validate_card.py cards/weekly-digest/card.json   # check a card against the spec
python cards/weekly-digest/run_card.py                       # watch a send get blocked
python -m pip install --require-hashes --no-deps -r requirements-dev.txt   # dev tools, hash-locked
python -m pytest -q                                          # 110 tests + 2 known-gap xfails
```

No runtime dependencies: the gate and the validator use the Python 3.10+ standard library only. pytest, ruff, mypy and jsonschema are development tools, pinned with hashes in `requirements-dev.txt`.

## The card manifest

Every card ships one manifest (`card.json`), checked against [`spec/skill-card.schema.json`](spec/skill-card.schema.json):

- **spec_version** - the version of this spec the card conforms to, currently `"0.2"`. A host refuses a version it does not know.
- **card** - id, name, version, author, description, entry. Optionally `publisher`: a domain, key id and signature that bind the card to a publisher. The reference validator checks only its shape; verifying the signature is the host's job.
- **tools** - every tool the card may call, declared once, each at exactly one tier: `read` (look, fetch), `draft` (prepare, stays inside), `send` (leaves the system, or commits you in front of another person). Tier follows effect, not the tool's name.
- **gate** - `send_requires_human_approval` is normatively `true`. A card that opts out is not a conforming card, and validators reject it.
- **distribution** - how the card rides in a feed (attached to a post is the native form) and whether it runs sandboxed.

Updates are re-consented. `python spec/validate_card.py new/card.json --against old/card.json` exits 3 and lists every escalation when a new version declares a tool the old one did not or raises a tool's tier. The host must treat such an update as a new install and show the new permissions again.

The gate loads the card manifest itself (`SendGate.from_files("card.json", ...)`), so the manifest that is validated and shown to users is the manifest that is enforced. A card that sets `send_requires_human_approval` to anything but `true`, or has no `gate` section, is refused at load time. `gate.audit_log` names a separate audit file next to the store.

Undeclared means denied: a tool missing from the manifest gets no default tier, and a missing or invalid manifest denies everything. Validate any card with `spec/validate_card.py` before you let it near a feed. The validator has no rules of its own: it applies `spec/skill-card.schema.json`, refuses any schema keyword it does not implement, and is checked against the `jsonschema` package on a corpus of good and bad cards.

## What's in the pack

```
spec/skill-card.schema.json       The card manifest spec (JSON Schema)
spec/validate_card.py             Dependency-free validator that applies the schema itself
gate/send_gate.py                 The send gate (derived from HUIIIM/agent-send-gate, same author)
gate/review.py                    The approval view: full content, hash, age, character warnings
cards/weekly-digest/card.json     A conforming card manifest, also the file the gate enforces
cards/weekly-digest/run_card.py   The runnable story above, with fake executors
CHECKLIST.md                      Pre-publish self-audit for card authors and hosts
docs/THREAT_MODEL.md              Trust boundary, threats, and the test behind each one
tests/test_skill_card.py          Spec and gate promises, as executable tests
tests/test_gate_contract.py       The gate's basic contract, restored from agent-send-gate
tests/test_llm06.py               Prompt-injection and excessive-agency tests
tests/test_validator_parity.py    Validator and JSON Schema agree on 37 good and bad cards
tests/test_approval_surface.py    Review view, hash confirmation, expiry, queue cap, exit codes
tests/test_spec_v02.py            Spec version, publisher shape, update escalation, deny reasons
```

## How it works

- The card calls tools only through the gate. `read` and `draft` pass through. `send` is converted into a pending approval request (tool, exact arguments, and a hash of them) appended to a JSON-lines store; the card receives a receipt instead of a result.
- A human reviews the queue on a surface the card cannot write to (this CLI run by the human, or a host UI over the same store) and appends an approval or a denial. In the reference implementation that separation is a deployment duty, not something the code itself enforces — see Limits.
- A separate executor step runs an approved request. Before executing, the gate re-computes the argument hash and checks the tool and that hash against what was recorded at request time and what the approval event carries; a mismatch is refused and audited as `denied_tamper`. The check and an `executing` claim happen under one exclusive store lock, so only one caller can run an approval. If the executor raises, the request is recorded as `failed` and is never retried, because the send may already have reached the other side; a new request must be approved. Pass `idempotency_kwarg` to hand the request id to the executor so a remote side can deduplicate.
- A request's lifecycle only moves forward: `pending` → `approved` or `denied` → `executing` → `sent` or `failed`. Its tool and arguments come from its first `pending` event and nothing later can change them. Any event that does not fit, such as a second `pending` or a `sent` before approval, quarantines the request: it can no longer be approved or executed, and `list` reports it.
- Every line of the store carries `prev`, the SHA-256 of the line before it. Reading verifies the chain, so an edited, deleted or reordered line makes the store unreadable and every send fails closed.
- Approvals are signed. The host's gate (`SendGate.with_host_key(key_file)`) adds an HMAC-SHA256 over the store's identity, request id, tool, argument hash, approver and time to each approval, so an approval made for one store does not count in another under the same key, and the executor refuses an approval without a valid one (`denied_unsigned`). The card's gate holds no key, so an approval the card writes, through the API or as a raw line, does not count. A gate built without a key is fail-closed: it takes the card's calls and lets a human `list`, `show` and `deny`, but it refuses to approve (`GateError`) and to execute (`denied_unsigned`). Running unsigned takes an explicit `allow_unsigned=True` on `SendGate` or `SendGate.from_files`; it means approvals are neither signed nor checked, so anyone who can write the store can approve. Use it only for tests and single-process demos. Even with it, a keyless gate refuses to execute from a store the host has signed.
- Every host write (approve, deny, executing, sent, failed) also records a keyed anchor of the chain head, kept next to the key file rather than next to the store. A store cut back below the anchor, or with signed approvals and no anchor, is unreadable, so truncating the newest lines cannot re-arm a spent approval.
- Every step appends to an audit log. With a card manifest the log is the separate file named by `gate.audit_log`, next to the store; it is hash-chained but not anchored. If the store is unavailable or corrupt, sends stop: refusal is the default in every failure mode.

## Rotating the store

To start a fresh store at the same path (for example after an incident, or to cap its size), do these four steps with the card stopped and nothing executing:

1. **Archive the old file.** Move the store (and, if you keep it, its audit file) out of the way, for example `card_store.jsonl` → `card_store.2026-12.jsonl`. Do not edit it in place: an edited store is unreadable.
2. **Delete the matching anchor.** It sits next to the key file and is named `<store file name>.<16 hex characters>.anchor`; the hex part is derived from the store's resolved path, so each store has its own. Delete only that one. If you delete the anchor but keep a store that holds signed approvals, the gate refuses that store ("anchor is missing").
3. **Let the host decide once.** Nothing else is needed: the first host decision (approve or deny) on the new, empty store writes a new anchor and starts a new epoch.
4. **Old approvals stop working.** Every approval is signed over the store's identity and its epoch, so an approval copied from the old generation into the new store is refused as `denied_unsigned`, even under the same key at the same path. Requests still pending in the old store have to be made again.

This is tested by `tests/test_signed_approvals.py::test_an_approval_does_not_replay_into_a_rotated_store`. Anchors written before `7df5825` (named `<store file name>.anchor`, with no store identity or epoch) are not used by this version: a store holding signed approvals from then reads as "anchor is missing" and every send stops, fail closed. Rebuild with these steps (see the breaking-change entry in [CHANGELOG.md](CHANGELOG.md)).

## Limits

- **It only governs tools routed through it.** A card that also holds a direct posting credential can walk around the gate. The checklist covers this: cards must not hold send-capable credentials at all.
- **Known gaps are tracked as tests.** `docs/THREAT_MODEL.md` lists every threat with its status, and each open gap is a strict `xfail` test in `tests/test_llm06.py`.
- **It is not the sandbox.** The gate governs outbound sends, not what card code may run. Hosts still sandbox execution; this spec is the missing second layer, not a replacement for the first.
- **Approval quality is on the human.** The gate guarantees a human sees the real content and destination before anything leaves. It cannot make them read it.
- **The reference gate is not yet a hardened security control.** Known gaps, tracked in issue #4: a gate opened with `allow_unsigned=True` executes unsigned approvals from a store that has never been signed, so only a keyed executor gives this guarantee (the default keyless gate refuses to approve or execute). The key only helps if the card cannot read it, so card code must run in another process or sandbox without access to the key file or the anchor (code in the host's own process can still approve, T1); anyone who can write the anchor's directory can roll it back; the lock is a local file lock, so the store must not be shared across hosts without a database-backed store; CLI approver identity is recorded as given, not authenticated (T14).

## Security

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md). The threat model, the open gaps and the deployment rules for hosts are in [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md). Product context is in [docs/PRODUCT.md](docs/PRODUCT.md), and the change history is in [CHANGELOG.md](CHANGELOG.md).

## Series

This is the second pack in a small series on send rights for agents. The first, [agent-send-gate](https://github.com/HUIIIM/agent-send-gate), is the general tool-layer template this gate is derived from; this pack takes the same rule into feed-native skill cards, where distribution is one tap and trust has to travel with the card.

## Licence

MIT. Copyright (c) 2026 Jiahui Miao. See [LICENSE](LICENSE); derived code is credited in [NOTICE](NOTICE).

Built by [vertciti](https://vertciti.com).

---

Jiahui Miao — Participates in 3GPP working on 6G core network standards; founder of vertciti, building [N=1 personal AI infrastructure](https://vertciti.com/en/answers/n1-personal-ai/).
