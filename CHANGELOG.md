# Changelog

All notable changes to this project are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) · Versioning: [SemVer](https://semver.org/).

To release: rename `[Unreleased]` to `[x.y.z] - YYYY-MM-DD`, merge, then push the tag `vx.y.z` on `main`.
The `release` workflow tests the tag, publishes a source archive, `SHA256SUMS`, an SPDX SBOM and a build-provenance attestation, and uses that section as the release notes.

## [Unreleased]

### Added
- CI: the `ivv-gate` workflow sets the commit status `ivv/verdict` on each pull request's head from the independent verdict comments. It uses the shared `standards/ivv_gate.py` from `HUIIIM/.github`, pinned to a commit. It never checks out or runs the pull request's code. The status binds merges only once `ivv/verdict` is a required check on `main`, which is a repository setting (issue #4, gate package item 2).

### Changed
- Dependabot groups every `github/codeql-action` update (init, analyze, upload-sarif) into one pull request. Separate bumps had left the steps on different versions, and CodeQL fails on that (#27, #28; earlier #17, #18).
- CI: `ivv-gate` now runs when the `ci` workflow completes for a pull request (`workflow_run`), instead of on `pull_request_target`. GitHub blocks `pull_request_target` by default on public repositories, so every pull-request run of the gate had ended in `startup_failure` and only verdict comments set `ivv/verdict` (issue #4, H5). The job still runs from the default branch, never checks out the pull request's code, and writes only the status.
- CI: the `ivv-gate` concurrency group is keyed on the head repository and branch (for `workflow_run`) or the PR number (for comments), so two fork PRs with the same branch name, or a branch named like a PR number, no longer cancel each other's gate run (assessor note on #33).
- Repository: `.claude/settings.json` turns off Claude Code's commit and PR attribution lines, sets the commit author and committer to the repository owner, and turns off commit signing through a SessionStart hook (hub ruling #96).

## [0.1.0] - 2026-12-07

First tagged release. It covers everything merged since the initial publication: pull requests #5 and #7 to #16 (issue #4 roadmap #1 to #10, issue #6 P1-1, P1-3 and N1 to N6e).

### Security
- Approvals are bound to the exact tool and arguments. The argument hash is re-checked at execution, and a swapped tool or swapped arguments are refused as `denied_tamper` (#5).
- Execution is claimed under an exclusive store lock. Replays and concurrent executes are denied, and a send whose executor raised is recorded as `failed` and never retried (#5).
- The request lifecycle only moves forward. A request's tool and arguments come from its first `pending` event, and out-of-order events quarantine the request (#7).
- Store lines are hash-chained. An edited, deleted or reordered line makes the store unreadable, which blocks every send (#7).
- The gate enforces the validated `card.json`. The separate `permissions.json` is gone, and a card that opts out of human approval is refused at load (#8).
- The validator applies the JSON Schema itself and refuses keywords it does not implement. It used to accept cards with unknown keys such as `run_without_gate` (#10).
- Approvals are signed with a host key the card never holds, and the executor refuses unsigned ones. A keyed anchor of the chain head, kept next to the key, makes truncating the newest store lines detectable (issue #6 P1-1, P1-3).
- The approval view escapes hidden and bidi characters and flags look-alike words. `approve` requires the request's hash. Requests expire after 24 hours, and at most 100 may wait (#11).

### Added
- CI: ruff, format check, mypy, the validator and pytest on Python 3.10 to 3.13, with SHA-pinned actions and hash-locked dev dependencies (#5).
- Restored gate contract tests, prompt-injection and excessive-agency tests, and `docs/THREAT_MODEL.md` (#9).
- `show` and `deny --reason` in the CLI, and `card_capability()`, the call-only handle for cards (#9, #11, #12).
- Spec v0.2: `spec_version`, an optional `publisher` (shape only, not verified), and `--against` to detect permission escalation between card versions (#12).
- Governance: CODEOWNERS, `.editorconfig`, Dependabot, gitleaks, CodeQL, dependency review, OpenSSF Scorecard, the release workflow, NOTICE, `docs/PRODUCT.md` and a Chinese README (#13).

### Changed
- **Breaking:** anchors written before `7df5825` (`<store>.anchor`, no store identity or epoch) are not compatible, and there is no migration: a store with signed approvals from then is refused ("anchor is missing"). On upgrade, rebuild them with the store-rotation procedure in the README, [Rotating the store](README.md#rotating-the-store) (issue #6 N6e).
- **Breaking:** a `SendGate` built without a host key is fail-closed. It still takes the card's calls and lets a human list, show and deny, but `approve` raises `GateError` and `execute_approved` is denied. Pass `allow_unsigned=True` to `SendGate` or `SendGate.from_files` to run unsigned on purpose (tests, single-process demos) (issue #6 N2).
- `approve` and `run_card.py execute` need `--key-file`; `python -m gate keygen` creates the key. The demo card's store is resolved next to `card.json`, not the current directory (issue #6 P2-7).
- `run_card.py execute` exits non-zero when it does not send, and prints usage when the id is missing (#11).
- `gate.audit_log` from `card.json` is honoured as a separate audit file next to the store (#8).
- Old stores written before #7 have no hash chain and now read as corrupt (fail closed).

### Fixed
- Release notes: the tag's section stops at the CHANGELOG's link-reference footer, and the notes are built right after the tests, before the archive, SBOM and attestation (#13 follow-up A and B).

## Initial publication (untagged) - 2026-11-06

### Added
- First publication: the card manifest schema, the validator, the send gate and the weekly-digest reference card.
