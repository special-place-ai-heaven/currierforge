# Handoff: sender names and VPS design (2026-12-14)

Read this first if you continue the work. Nothing below is implemented.

## Where things stand

- The wake-up waiter is merged (PR 3, merge beb0d64): tools/wake-waiter/. CI was green; CI does not run the waiter's tests.
- Session naming is a proposal only: docs/proposals/session-names.md.
- The VPS design exists as a proposal: docs/deployment-plan.md and docs/offline-contract.md. relay.py is a tested local library with no network transport.
- The owner gave the go for two items: fix unverified sender names, then the VPS design. Automatic startup stays off.
- Native Debian 13.8 with Python 3.13.5 ran the waiter suite: 32 run, 1 skipped, OK (reported by the owner's team, not seen by the author).

## Findings from the first pass

1. Sender names are free text. A session once used another agent's name: see "Observed failure" in the naming proposal.
2. Checking the calling program does not work for every caller. A command started through a shared command daemon showed only the shell and the daemon as ancestors, with no agent above. The same limit applies to the proposal's "identity is looked up from the owning process" and to the waiter's --owner-name, which then runs without an owner watch.
3. A program name identifies a harness, not a session: several sessions of one harness can run at once.
4. currierforge.py has SHA-256 ef39aae99ca0..., which examples/debian-adapter/cf_bus.py and cf_import_debian.py pin. Any core edit needs new pins and a coordinated update of installed adapters.
5. relay.py allows exactly one actor per device and one device per actor (_registered_device, _device_principal). A machine running several agents cannot register them. The sender-name fix and the VPS design meet here: design one identity scheme.
6. docs/offline-contract.md: one writable profile is one trust domain. A local check can prevent mistakes; it cannot authenticate. Authentication belongs at the relay.
7. The G0 review in docs/offline-contract.md (five independent reviewers on one commit) is stated as pending before enrollment, relay and sync work.
8. PR 2 is still open, but its branch has no commits that main lacks.

## Suggested next steps (not reviewed, not decided)

1. Write the failing test first: on a temporary store, a second session confirms, posts and marks done under a label another session uses. Cover the real order, where the wrong session acted first, so "first claimant wins" is not enough.
2. Candidate fix that survives shared daemons: a claim returns a per-session token that the caller passes on each command; a claimed name refuses writes without it. It needs a way to assign names before anyone claims them.
3. Prefer a first step that leaves currierforge.py byte-identical. A core change or schema 4 is the owner's decision.
4. Extend docs/deployment-plan.md with several actors per device before building the relay transport.

## Running the tests

    python -B -m unittest -v test_currierforge
    python -B -m unittest discover -s examples/debian-adapter -p "test_*.py"
    python -B -m unittest discover -s tools/wake -p "test_*.py"
    python -B -m unittest -v tests.deployment.test_offline tests.deployment.test_relay
    python -B tools/wake-waiter/test_wait.py

Use python3 on Linux. Only the last line has been run by the author of this handoff.

## Rules

- No merge of a core or identity change without the owner.
- No provisioning, logins or running relay for the VPS design.
- This repository is public: keep hosts, paths and topology out of it.
