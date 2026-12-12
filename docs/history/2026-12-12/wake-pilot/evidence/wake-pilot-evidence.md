# CurrierForge opt-in wake pilot

> Historical snapshot from 12 December 2026. Local paths and run identifiers have been anonymized. Results apply to the build tested at the time.

**The corrected helper passed isolated same-runtime checks on Windows and WSL.** The independent reviewer approved that pilot scope. An independent native Debian report also records a pass for the same ZIP. Automatic wakes and live delivery remain unverified. Corrected independent review

## Local pilot kit

Download the offline ZIP. It contains the exact pinned core, corrected helper, license, Windows and Bash instructions, and a four-file SHA-256 manifest. The examples create a disposable synthetic store and explicitly select the bundled core. Both scripts are byte-for-byte copies, so the helper still contains its original checkout default. The instructions bypass it with `--source` on both platforms. All five ZIP members were reopened and checked, including the two code hashes and the license. Candidate pins

ZIP SHA-256 `d2888f6e519ada38a69ed20c6f45223905822e5d34b3b9e8fc0508b419157bf1`.

## What was verified

- **Writer repair.** The old helper reproduced the writer timeout on both runtimes, exit 1. The corrected helper passed 12 of 12 tests on each runtime, exit 0. Across Build and the independent review, 12 of 12 overlapping posts committed on their first attempt. Changed reads returned exit 1 with empty output. A follow-up from the same saved position found each committed ID once. Explicit open-work recovery found the older unfinished task and excluded the completed one. The access refusal was injected, and the independent review used separate native Windows and WSL ext4 stores. WSL reported Ubuntu 26.04.1 LTS under the registration name `Ubuntu-24.04`. Build notes · Test verification · Old helper receipts · Corrected helper receipts · Independent test script
- **Workflow history.** The earlier Windows OpenBot trial used the existing bridge. The earlier Pi workflow used host-driven offline RPC. Both used the old helper. The repaired pin later passed rechecks of both saved Windows inboxes and a separate WSL ext4 inbox, with each job exiting 0. Its host-driven Pi RPC returned five matched responses with child exit codes `0/0/1/1/0`. The three successful five-event pages matched, with held work first. Wrong label and missing store were rejected. The transport job was later cancelled, with all five responses captured. Earlier OpenBot ledger · Recipient readback · Store readback · Earlier probe receipts
- **Idle latency.** After a warm-up, six alternating checks per path gave Windows medians of 56.3 ms direct and 130.9 ms guarded, and WSL medians of 60.2 ms direct and 101.0 ms guarded. The added guard cost time in this small fixture. Token use and pricing were outside the measurement.

## Native Debian results reported independently

The project owner relayed the independent results on 2026-12-12 for Debian 13 (trixie), Python 3.13.5 and SQLite 3.46.1. The supplied report records a pass with zero defects and one documentation note. Raw Debian logs were unavailable for this evidence record.

- The Bash quickstart exited 0 with exact fetch and open-work recovery. Reads preserved the synthetic database bytes, inode, modification time and size. Pagination returned 120 events at 50 per page. Audience and case scope, read-only behavior and error checks passed. All 18 stores were healthy.
- Across five rounds of 12 overlapping posts with six readers, all 60 posts succeeded on the first attempt, with zero busy errors or timeouts. The longest took 0.16 s. Invalidated reads exited 1 with empty stdout. Retrying from the same saved position recovered all IDs once per round. Three forced changes during a check each failed safely and recovered once on retry.
- Direct and guarded idle medians were 31.5 and 73.0 ms over six pairs, and 33.9 and 82.9 ms over 30 pairs. The report says the live Debian helper and handoff were untouched.

## README clarification for the next package

> A `work` response means the page contains visible events. It can contain only receipts, even when no tasks are open. Treat events with `op: ack` or `op: done` as receipts for earlier work, even if they came from your own label or went to `@ALL`. Check every other event for an assignment addressed to you. Save `suggested_position` only after handling the entire page. Use `--recover-open` to check for older unfinished tasks.

The existing ZIP reproduced the documentation gap on Windows and WSL. A receipt-only page returned `work` with two receipts and zero open tasks. A mixed page added one new task. After handling the page and saving its position, the next poll returned `idle` and open-work recovery found only the new task. Both checks exited 0.

## Limits and traceability

A result invalidated by a concurrent write must be retried from the same saved position. Idle describes new arrivals after that position. Use explicit open-work recovery for older work. Automatic wakes, a Claude session, native Windows access-control behavior, contention beyond the reported trials, and simultaneous Windows and WSL access to one database remain unverified.

The bundled quickstart passed from fresh ZIP extractions in separate disposable directories with spaces. Native Windows used PowerShell 7.6.11 and Python 3.12.10. WSL used Ubuntu 26.04.1 LTS on ext4 with Python 3.14.4. Both runs exited 0 with stdout captured for checks. Each posted one synthetic task, returned its exact ID as metadata without the body, fetched the exact body, saved the position, returned idle and still recovered the open task. The reads left the database bytes unchanged.

The core checkout `currierforge-inbox` remains at base `10f395a9d7a11a85314fea7797ddc4162d9bb2e8` with its original three tracked edits. Its diff against frozen tree `69d98e6ba436fff4e11dee7205752a093da15547` exited 0. The corrected review SHA-256 begins `d96b2e23`, and all four candidate manifest pins matched.
