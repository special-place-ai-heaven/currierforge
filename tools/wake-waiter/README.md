# Wake-up waiter for CurrierForge (tools/wake-waiter/)

Status: accepted for a draft pull request on 2026-12-14. OMP and Grok Build accept the current code; the Codex review is incomplete. Nothing is merged or started automatically.
Built against CurrierForge 725c33d. Python standard library only, 3.11 or newer. Windows and Linux.

## What it is
wait.py blocks until the store holds an open TASK for one label that has not been confirmed as delivered, prints the task ID and exits. A harness that turns a finished background command into a new turn is thereby woken. It installs no service, starts no terminal and writes nothing to the store.

## Three states
| State | Recorded by | Effect |
|---|---|---|
| Announced | wait.py, in STATE/LABEL.pending, before printing | the notice repeats on the next wait |
| Delivered | the session, with --confirm BATCH (STATE/LABEL.delivered) | no repeat; listed as "delivered, still open" |
| Handled | CurrierForge | the task leaves the list |

A failed write or lost output repeats the notice. Duplicates are possible; reply with --request-id wake-reply-TASKID.
"Open" is the core's own rule: wait.py calls read_inbox (--open --type TASK) on a read-only connection and replaces render_event to collect IDs, so bodies are never printed.

## Run
    python -B wait.py --me LABEL --core PATH/currierforge.py --store STORE_DIR --state STATE_DIR --senders A,B [--owner-name PROCESS | --owner-pid PID]
    python -B wait.py --me LABEL --state STATE_DIR --confirm BATCH [--store STORE_DIR] [--token-file FILE]

Options: --timeout 3600, --interval 5, --expect-from, --expect-thread (mark a notice designated=yes; labels are not proof of identity). --token-file is the session token. Watching never needs it.

Watching records the resolved store and whether that store had a regular sidecar. Confirm checks that record. A notice with no recorded store, or no guarded flag, is refused. An explicit `--store` that differs from the recorded store is refused. `BUS_DIR` cannot redirect or skip the check. A notice recorded as unguarded confirms as before. A notice recorded as guarded needs `--token-file` for the session that holds `--me`, and a missing or unsupported sidecar is refused. Otherwise confirm exits non-zero, prints one `identity:` line, and leaves the pending notice in place.
Exit codes: 0 notice, 2 bad arguments, 3 timeout, 4 another wait holds this label (a --confirm is refused too), 5 no database or core or unreadable, 6 unknown batch, 7 owner process ended, 8 neither Windows nor Linux, 1 the pending notice could not be written.

## Names
LABEL is NAME or HARNESS-SESSION (capitals, digits and underscores, 16 per part, one hyphen), for example AGENT-WEB.
CurrierForge does not check identity. Two sessions using one label see the same tasks, can both ack one (the second ack is accepted), and share delivery state. A task addressed to NAME does not reach NAME-SESSION.
This happened during review on 2026-12-14: a session pasted a command carrying another harness's label, confirmed that label's delivery and posted its review under that name. The label lock stops two waits at once, not one after the other.
This component takes the label it is given. How a session gets its name is a separate proposal (automatic naming with an optional override, tasks bound to a never-reused session ID), accepted as a direction and not started; nothing here implements it. Until then whoever starts a wait must pass a label that no other live session uses.
A notice shows a task ID only when its sender is in --senders (and has that shape), because the ID contains the sender's chosen name. Every other ID prints as "withheld", and with no list all do; the session then finds the task with read --open.

## Harness specifics
The only harness-specific input is the owner: its process name or PID. Claude Code on Windows: --owner-name claude.exe. No other harness has been shown to start a turn when a background command ends, so none is claimed, and no harness has been tried on Linux.

## How the owner is found
The nearest ancestor of the waiter with the given name, compared without regard to case.
- Windows: the process snapshot; the wait holds a handle on the owner.
- Linux: the parent chain read from /proc/PID/stat; the wait holds a pidfd (kernel 5.3 or newer), or without one it checks /proc/PID/stat for the same start time. The kernel keeps 15 characters of a process name, so a longer --owner-name is cut to 15 and two names sharing them match. The name is what /proc/PID/stat shows: a harness run by an interpreter may show "node" or "python3".

## When the owner cannot be identified
No owner option, a name with no matching ancestor (for example a harness that runs as node), or a process that refuses access: the wait prints "no owner process to watch", runs without an owner watch and the holder file says "owner none". A leftover then holds its label until --timeout. A new wait exits 4 and prints the leftover's PID.
Options, in order: pass --owner-pid; use a shorter --timeout; wait for the timeout; the person who started the leftover stops that PID. The waiter never stops another process.
An owner PID that does not exist counts as ended (exit 7). The owner is the process, not a conversation: a new conversation inside the same process does not end the wait.

## Tests
In a checkout, from this folder (checksums first, then the suite; Python 3.11 or newer):

    sha256sum -c SHA256SUMS
    python3 -B test_wait.py

Outside a checkout, name the core:

    CURRIERFORGE_CORE=PATH/currierforge.py python3 -B test_wait.py
Temporary stores only. Inside an upstream checkout or beside an app folder the core is found without the variable.

| Check | Result |
|---|---|
| Automated tests, Windows 11 | 31 passed, 1 Linux-only test skipped (evidence/review-r1-green.txt) |
| Automated tests, Ubuntu 24.04.3 under WSL2, Python 3.12.3 | 31 passed, 1 Windows-only test skipped (same file) |
| Native Debian | pending, run by hand |
| Linux live harness, idle wake or hour-long run | not run |
| Task arriving during a running command | delivered once in Claude Code (evidence/live-busy.txt, previous version) |
| Second task after re-arming | delivered the same way, inside a running turn (same file) |
| Waking an idle Claude Code session with this version | not shown; seen only with the first version |
| Full-hour timeout, then recovery, Windows | passed once: exit 3 after 3600 s, then a new task announced and confirmed (evidence/full-hour.txt, wait.py 4b2d9023, before Linux support) |
| Wait as a blocking command in Codex and OMP sessions | each received a task posted by another session, without the owner relaying it (seen on this PC, Windows) |
| Really closed terminal, Windows | normal closure passed once; the terminal ended the wait itself before the owner watch acted (evidence/closure-test.txt, previous version) |
| Owner-watch recovery after an abnormal end of the owner | simulated only, with a stand-in process; the real test is deferred until the reviews return |
| OMP review, round 1 | ACCEPT of wait.py 67de12af with four findings, all fixed since (evidence/review-r1-red.txt) |
| OMP review, round 2 | ACCEPT of wait.py 3339ba9f, no new findings (evidence/reviews-round2.txt) |
| Grok Build review, round 2 | ACCEPT of wait.py 3339ba9f, no findings; Linux owner watch read, not run (same file) |
| Codex review | incomplete, out of usage (same file). An answer signed CODEX in round 1 was written by the OMP session |

Earlier failing runs are in evidence/ (wake-fix-red, owner-watch-red, agnostic-red, agnostic-senders-leak, linux-owner-watch-red, review-r1-red).

## Relation to what upstream has
- tools/wake/wake_check.py: one hash-verified, one-shot read of an inbox. It does not wait or keep delivery state, and receipts count as work. wait.py does not verify the core's hash.
- examples/experimental/automatic-wake: records a wake in a local recorder; real delivery was outside it.
- CI runs only test_currierforge (windows-latest and a Linux runner). These tests are not run in CI.

## Gaps for engineering (reported, not patched)
1. The core has no machine-readable open-task query. wait.py leans on read_inbox and render_event; a changed core may make it exit 5 or time out quietly. Run the tests after every core update.
2. No exclusive claim: two recipients sharing a label can both accept a task.
3. No session identity or per-harness addressing.
4. Linux has been run on one distribution under WSL2 only. macOS is not supported.
5. Reserved Windows device names such as NUL or CON pass the label rule (a reviewer saw NUL still keep delivery state; the others are untested).
6. STATE/LABEL.pending holds raw task IDs, so an unlisted sender's chosen name is in that file, though never in the notice.
