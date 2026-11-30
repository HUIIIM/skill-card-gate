# Threat model: skill-card-gate reference gate

Status: reference implementation, not a hardened security control.
Scope: `gate/send_gate.py`, `spec/`, and the reference card in `cards/weekly-digest/`.
Every row below names the test that holds it or, for an open gap, the strict `xfail` test that records it.

## What is protected

The one promise: **nothing a card does leaves the system unless a human approved that exact request, once.**

- **Outbound sends.** These are calls to `send`-tier tools: posting, sharing, messaging, paying.
- **What the human sees.** The approval queue must show the real tool and arguments that would run.
- **The record.** This is the store of requests and decisions, plus the audit trail.

## Who acts

| Actor | Trusted? | Can do |
|---|---|---|
| Card author | No | Ships `card.json` and card code. The card may be distributed by strangers. |
| Thread content | No | Anything in the posts the card reads. Assume it contains prompt injections. |
| Card at run time | No | Calls the capability it is given. With an injected model, it calls whatever the content says. |
| Host | Yes | Runs the gate, holds the store and executors, and shows the queue. |
| Approver | Yes, for decisions | Approves or denies a request on a surface the card cannot reach. |

## Trust boundary

The boundary is between the card and everything else. The card should receive only `gate.card_capability()`, a function that calls tools. It should run in a separate process or sandbox with no write access to the store, the audit file or the lock file, and no network except through the gate. In the reference demo everything runs in one Python process, so the boundary exists only by convention. That is gap T1.

## Threats

| ID | Threat | Status | Held by |
|---|---|---|---|
| T1 | The card approves its own request, or calls an executor directly, from inside the same process. | **Open in-process.** Mitigated across processes: the card's gate holds no approval key, so an approval it writes is refused by the host's executor. Inside the host's process the capability is an interface, not an isolation boundary. | `test_signed_approvals.py::test_card_cannot_approve_its_own_request`; `test_llm06.py::test_card_code_in_the_same_process_cannot_self_approve` (strict xfail). The deployment rule is below. |
| T2 | Injected content makes the card call a tool the manifest does not declare. | Mitigated: undeclared means denied. | `test_llm06.py::test_injected_undeclared_tool_is_denied`, `test_gate_contract.py::test_undeclared_tool_is_denied` |
| T3 | Injected content makes the card send. | Mitigated: the send is held as pending, and the human sees the exact arguments. | `test_llm06.py::test_injected_send_is_held_and_shown_verbatim`, `test_injected_burst_of_sends_sends_nothing` |
| T4 | Tool or arguments are changed after the human approved. | Mitigated: the tool and the argument hash come from the first pending event and are re-checked at execution. | `test_skill_card.py::test_args_swapped_*`, `test_tool_swapped_*` |
| T5 | Injected content drives a `read` tool with attacker-chosen arguments, such as a URL that leaks data. | **Open.** Read and draft tiers run without approval by design. | `test_llm06.py::test_injected_read_with_attacker_arguments_is_blocked` (strict xfail). Tier rule: a tool with any outbound effect is `send`. |
| T6 | One approval sends twice, through replay, concurrency or a retry after a failure. | Mitigated: execution is claimed under an exclusive store lock, and executing, sent and failed are terminal. | `test_skill_card.py::test_concurrent_execute_*`, `test_replay_after_sent_*`, `test_executor_failure_*` |
| T7 | Store lines are edited, deleted or reordered. | Mitigated: lines are hash-chained, and every host write records a keyed anchor of the chain head next to the key. A store cut back below the anchor, or with signed approvals and no anchor, blocks all sends. Rolling the anchor back needs write access to the host's key directory. | `test_skill_card.py::test_edited_line_*`, `test_deleted_line_breaks_the_chain`, `test_signed_approvals.py::test_truncating_the_newest_lines_is_detected`, `test_deleting_the_anchor_does_not_reopen_a_spent_request` |
| T8 | A correctly chained approval is appended for a request nobody approved, by someone with raw store write access. | Mitigated for a host-keyed executor: approvals carry an HMAC made with the host's key, bound to the store's identity, the request id, tool and argument hash, and the executor refuses any other. A keyless gate refuses to execute from a signed store. A gate built without a key is fail-closed by default: it can take requests, list, show and deny, but refuses to approve or execute. `allow_unsigned=True` opts out of this and runs unauthenticated (tests and single-process demos only). | `test_signed_approvals.py::test_correctly_chained_forged_approval_is_refused`, `test_a_signature_does_not_transfer_to_another_request`, `test_an_approval_does_not_replay_into_another_store`, `test_an_approval_does_not_replay_into_a_rotated_store`, `test_a_keyless_executor_refuses_a_signed_store`, `test_a_keyless_gate_is_fail_closed_by_default` |
| T9 | Events are out of order, such as a second pending or a sent before approval. | Mitigated: the request is quarantined and can never be approved or executed. | `test_skill_card.py::test_out_of_order_events_*`, `test_later_events_cannot_change_what_the_human_sees` |
| T10 | Arguments smuggle a forged store line, for example through an embedded newline. | Mitigated: each event is one JSON-encoded line. | `test_llm06.py::test_arguments_cannot_smuggle_store_events` |
| T11 | The validated manifest differs from the enforced one. | Mitigated: the gate loads `card.json` itself, and a card that opts out of approval is refused at load. | `test_skill_card.py::test_the_gate_enforces_the_validated_card_manifest`, `test_a_card_that_opts_out_*` |
| T12 | The store is missing, corrupt or unwritable. | Mitigated: fail closed. Sends are denied, and the CLI refuses with a message. | `test_gate_contract.py::test_corrupt_store_blocks_execution`, `test_unwritable_store_denies_the_send` |
| T13 | The approval view is spoofed with bidi controls or look-alike characters, or the queue is flooded. | Mitigated. `show` escapes hidden and reordering characters and flags mixed-script words. Approval needs the request's hash. The queue is capped and requests expire. Look-alike detection covers Latin, Cyrillic and Greek only. | `test_approval_surface.py::test_bidi_override_is_flagged_and_shown_escaped`, `test_mixed_script_lookalike_is_flagged`, `test_cli_approve_requires_the_hash_confirmation`, `test_queue_cap_denies_further_sends`, `test_expired_request_cannot_be_approved_or_executed` |
| T14 | Approver identity is spoofed. | **Open.** `--by` is recorded as given. | Fix: authenticate the approver on the host's approval surface. |

## Deployment rules for hosts

1. Run the card in its own process or sandbox. Give it `card_capability()` and nothing else.
2. Keep the store, the audit file and the `.lock` file writable only by host code. Keep the approval key and its `.anchor` file readable and writable only by the host (`keygen` creates the key with mode 600, and the gate refuses a key others can read).
3. Tier by effect. Any tool that can transmit, post, pay or reach a URL chosen by its arguments is `send`, even if it is called "read".
4. Give the card no send-capable credentials. A card that holds a posting token can bypass the gate.
5. Keep the store on one host. The lock is a local file lock. A shared store needs a database-backed store with the same rules.

## Out of scope

The sandbox that runs card code, network egress controls, the host's approval UI, and authentication of approvers. These are host responsibilities. The gate assumes them and does not provide them.
