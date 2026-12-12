# Add opt-in incremental inbox polling to CurrierForge

> Historical snapshot from 12 December 2026. Local paths and run identifiers have been anonymized. Results apply to the build tested at the time.

Repeated reads returned the same message bodies. The new inbox command returns metadata for events after the caller's saved position. Fetch retrieves one visible event by ID when its body is needed.

## How it works

- Run `inbox --to BOT` to start at the beginning. Pass `--after POSITION` on later polls. The default page holds up to 50 visible events and `--limit` accepts 1 through 200.
- A nonempty page returns one JSON line with the event list and the new position. An empty successful poll emits zero bytes. Keep the prior position until the complete page is parsed and every event is handled. Retrying from the prior position can replay a page.
- `fetch MSGID --to BOT` prints the requested event. `--raw` uses the existing raw format. A missing or invisible ID returns the same error with empty standard output.
- Labels are trimmed and case-sensitive. Directed events, broadcasts and valid receipts follow the existing routing rules. A receipt can reach the original sender and the original audience. Acknowledgment and completion still use their explicit commands. `read --open --all-hours --to BOT` still shows the open backlog.

The position is tied to the requesting label and an event ID. The command verifies that the anchor still exists and is visible, then seeks forward by SQLite insertion order in the same read transaction. A copy containing that visible anchor can continue the shared history. A malformed position, different label or missing anchor fails instead of moving the checkpoint.

## Comparison

The original CLI is cheaper for a single full catch-up on the measured workload. Incremental polling reduces repeated delivery, and targeted fetch lets a caller retrieve only the bodies it needs.

An independent 100-message run had 10 initially visible events. It compared four checks in one store, fetching every new visible body once for the incremental path. Counts use `o200k_base` and exclude platform wrappers and billing. The candidate core pin matched the current worktree when the run was recorded.

| Check | `read` stdout tokens | `inbox` and `fetch` stdout tokens | `read` including commands | `inbox` and `fetch` including commands |
| --- | ---: | ---: | ---: | ---: |
| Initial catch-up | 1,053 | 1,824 | 1,067 | 2,358 |
| No changes | 1,053 | 0 | 1,067 | 93 |
| Unrelated event appended | 1,053 | 0 | 1,067 | 93 |
| Visible event appended | 1,159 | 262 | 1,173 | 408 |
| Total | 4,318 | 2,086 | 4,374 | 2,952 |

The `read` path made 4 CLI calls. The incremental path made 15, including exact fetches. Commands include the checkpoint and message IDs. Job `Run 9490692` exited `0`.

### Reproducible comparison on the final candidate

A separate fixture gave the same recipient three short messages and one 59,400-byte body. One unrelated message stayed out of both outputs. The two pinned builds read identical starting content, then each received the same new short message. The table counts only stdout, with `o200k_base` applied separately to each command's output.

| Workload and command | Calls | Stdout bytes | Stdout tokens |
| --- | ---: | ---: | ---: |
| Initial catch-up, `read` | 1 | 60,223 | 11,585 |
| Initial metadata only, `inbox` | 1 | 787 | 351 |
| Initial catch-up, `inbox` plus all four fetches | 5 | 61,010 | 11,936 |
| No new messages, `read` | 1 | 60,223 | 11,585 |
| No new messages, `inbox` from saved position | 1 | 0 | 0 |
| One new message, `read` | 1 | 60,428 | 11,672 |
| One new message, `inbox` plus one fetch | 2 | 506 | 242 |

The full catch-up returned identical bodies at a cost of 351 extra stdout tokens for the incremental path. The next empty poll carried no model-visible output. When one message arrived, the incremental path returned the new body once, and the snapshot path repeated the four older bodies. [Reproduction command and measurements](test-author/comparison.md) · [Benchmark script](test-author/compare_inbox.py) · [Raw counts and query plans](test-author/comparison.json)

## Verification

- Five focused tests ran against the frozen baseline. Windows and WSL (Ubuntu-24.04 registration) each exited `1` with nine expected failures for missing commands, zero errors and zero skips. Baseline checks
- A pinned disposable probe and four existing routing, historical-receipt and open-backlog checks passed on each runtime. The probe compared database bytes, checked missing-store polling and broken output, and verified the normal and raw fetch output. Focused implementation checks · Probe source
- Both observed SQLite plans use a row ID range seek for paging and unique message ID lookups for the checkpoint, fetch and parent joins. A SQLite authorizer recorded no body reads during checkpoint validation or paging. The result limit caps visible entries, and a poll with an unchanged position can reexamine an unrelated suffix.

- On the exact candidate, all five focused checks passed on both runtimes. Full suites passed on Windows with 39 passed and 8 skipped, and on WSL (Ubuntu-24.04 registration) with 43 passed and 4 skipped. All four runs exited `0`. The five new checks include insertion order across timestamp changes, replay and resume, late receipts on old tasks, invalid positions, correct routing, and exact fetch of long bodies. The page test delivered 210 visible records across five pages with 210 hidden records and verified the 200-event limit. Full verification and run receipts
- The Windows-led sequential NTFS handoff passed. Both full suites skipped the three opt-in simultaneous NTFS checks. Windows skipped five POSIX output cases and WSL skipped the Windows-led handoff. A separate Windows probe of a WSL network-style path hit the prior build's SQLite busy error before a comparison could run. Console samples

- Independent review approved tree `1e317561cf3dc9baea67bd99a993d237843e2db9` with one documentation note. A disposable WSL (Ubuntu-24.04 registration) probe reproduced nonzero read-only polls with empty output after a writer was interrupted. The writable copy rolled back the unfinished write, retained the committed rows and resumed from the retained position. The CLI reference now documents that recovery. The runtime and tests match the reviewed bytes, so the existing suite results still cover the runtime and were reused. Native Debian remains unverified for this candidate. Independent review · Review probe

## Candidate

- Base `10f395a9d7a11a85314fea7797ddc4162d9bb2e8` in the isolated worktree `currierforge-inbox`, branch `build/currierforge-inbox-10f395a9`.
- Final candidate tree `69d98e6ba436fff4e11dee7205752a093da15547`, pinned with a temporary Git index. The three changes remain unstaged. `git diff 10f395a9d7a11a85314fea7797ddc4162d9bb2e8 69d98e6ba436fff4e11dee7205752a093da15547` reproduces the full diff. `git diff 1e317561cf3dc9baea67bd99a993d237843e2db9 69d98e6ba436fff4e11dee7205752a093da15547` shows the CLI reference addition on its own.
- The three changed blobs match the candidate files exactly. Core SHA-256 `ef39aae99ca033798b8b2263b7a96ab636c64bcfaa96d867f9e2f1f310c42493`. Tests `932677d9df3cbe48e80339758fb5895fd660a90d2062185866a34bb49002ce38`. CLI reference `b55e832e5b00a08460766096cc15496a20ef4f5a50e75d11f6df7e5bf0eb9f96`. Core and test hashes also match both isolated test copies.
- The diff adds 383 lines and removes 21 across the three files. The review follow-up adds six lines to the CLI reference. Whitespace checks for the full diff and the documentation delta exited `0`. The original checkout, tested ZIP, draft and wiki patch were verified at their previous pins.
- Changed paths `currierforge.py`, `test_currierforge.py` and `docs/wiki/CLI-reference.md`.
- The comparison and checks used disposable stores. The proposed commands add no dependency or schema change. Simultaneous Windows and WSL writes to one NTFS store remain unsupported.
