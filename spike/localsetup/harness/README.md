# LOCALSETUP comparison harness

`compare.py` runs plan sections A and B against one target and writes one JSON result. The same script, inputs and checks apply to the Go prototype, the Rust prototype and the Python reference. It needs Python 3.11 or newer and nothing else.

The plan is `CurrierForge-LOCALSETUP-comparison-v2.md`. The harness measures. It does not build, choose or authorize anything.

## Target file

```json
{
  "name": "go-windows-x64",
  "artifact": "C:/spike/cf-go.exe",
  "command": ["{artifact}"],
  "setup": ["{artifact}", "setup"],
  "store": "%LOCALAPPDATA%/CurrierForge"
}
```

| Field | Meaning |
|---|---|
| `name` | Label in the result. |
| `artifact` | The executable. Its SHA-256, format, CPU and loader are read from the file. Omit for the reference. |
| `command` | How to start the target. The harness appends the CurrierForge arguments. |
| `prefix` | Optional. Put before every command, for example `docker exec` into the clean image where the target runs. The harness then stays outside that image. |
| `setup` | Section A only. The one documented setup command. |
| `store` | Section A only. Where setup must create the per-user store. |

The reference: `{"name": "reference", "command": ["/pinned/python", "-I", "-B", "/pinned/currierforge.py"]}`. Keep that interpreter and file outside the targets.

## What a prototype must provide

1. **The reference command line.** `post`, `read`, `inbox`, `fetch`, `ack`, `done` with the reference's options, output and exit codes. `BUS_DIR` selects the store.
2. **`CF_SPIKE_TRACE=FILE`.** On every writing connection, after initialization and before the first event write, append one JSON line: `{"application_id": 1129465415, "user_version": 3, "journal_mode": "delete", "synchronous": 2, "foreign_keys": 1, "busy_timeout_ms": 2000, "begin": "BEGIN IMMEDIATE"}`. Read each value from that connection. Do not print constants.
3. **`CF_SPIKE_STOP=before_commit` or `after_commit`.** End the process at that point of a post or receipt, without cleanup and without output.

Items 2 and 3 exist only for this comparison. Without them the two checks that need them report `fail`.

## Run

Section B, on any host, in a new work directory:

```sh
python -I -B compare.py b --target go.json --reference reference.json --work /var/tmp/spike-b --out b-go.json
```

Section A, once in each fresh profile (`A1`, then `A2` in another fresh profile):

```sh
/outside/python -I -B /outside/compare.py a --target go.json --label A1 --out /outside/results/a1-go.json
```

Section A uses the profile's default store. **Never run section A in a profile that has a real CurrierForge store.** The harness refuses the pristine check when the store already exists, but it does not protect that store from the later steps.

Exit code 0 means every measured criterion passed. `not measured` rows never count as a pass.

## What each section records

| Criterion | How |
|---|---|
| A: no excluded tool on PATH | Looks for Git, Python, Node, npm, compilers and `sqlite3` on PATH. |
| A1: no store before setup, one setup command | Runs `setup` once. The store must then exist outside the artifact's folder. |
| A2: handoff, restart, retry | Each step is a new process. Task with exact bytes from a UTF-8 path with spaces, ACK keeps it open, linked answer, DONE closes it, every keyed write and receipt repeated, changed bytes under one key refused. Then one task, one answer, one ACK, one DONE. |
| A3: owner-only access | Linux: directory `0700`, files `0600`. Windows: `icacls` shows only the current user and no inherited grant. |
| A3: no new console | Counts `OpenConsole.exe` before and after. |
| B: both exchange directions | Seed, close, copy with journals, extend with the other side, copy back, retry and append. Originals keep their hashes. |
| B: linked handoff in both directions | The handoff above with reference and candidate as the two parties. |
| B: same output as the reference | Exit code, stdout, stderr, raw fetch, open read, inbox and status read for seven body forms: plain, no final line feed, two final line feeds, CRLF, lone CR, separators, UTF-8 with a byte order mark. IDs and times are replaced by their order. |
| B: actual writer settings | From `CF_SPIKE_TRACE`. |
| B: invalid stores | Wrong application ID and future schema version: read, post and receipt refused, hashes and directory unchanged. |
| B: contention | Same key raced five times, changed bytes, distinct keys, duplicate receipts, a writer held past the two-second timeout, then one retry. |
| B: interrupted writes | `CF_SPIKE_STOP` before and after commit, for a post and a receipt, then retry, integrity and foreign key checks. |

Section B also records two more rows: whether a post with closed standard output behaves like the reference (Linux only, `not measured` on Windows), and what the running file reports through `version`.

## One table

`.github/workflows/localsetup-spike.yml` builds each prototype twice in two folders and runs both sections on five targets. `table.py build` records whether the two builds are the same file. `table.py merge RESULTS_DIR` writes one markdown table, five targets by the same criteria for Go and Rust, and exits 1 when a needed result is missing. A missing result reads `NO RESULT`, never a pass.

In the Linux rows the prototype runs inside a pinned Debian 13 or Alpine image with no network and nothing installed, as the runner's numeric user with an empty home. The harness and the Python reference stay on the runner and reach the prototype through `docker exec`. The first row of section A records that no Python is on the test user's PATH.

## Not measured here

These plan criteria need host tools or a person. Each appears in every result as `not measured`.

- Bundling proof beyond the file itself: link record, imports, runtime module loads, SQLite version, source ID and compile options, denied network, sidecars and downloads.
- Identical SHA-256 for the glibc and musl rows of one CPU. Compare the `artifact.sha256` values of the two results.
- A fresh standard-user profile, offline, without admin rights. The host must provide it.
- Settings, aliases, listeners and scheduled services unchanged by setup.
- Manual actions to first reply.

## Limits

- **Python on a pristine host.** Plan A allows only the verified executable. This harness is Python, so its interpreter must sit outside the profile and outside PATH. If that is not acceptable, section A needs a PowerShell and a POSIX shell version.
- **Counts come from a separate read-only inspector.** It reads the `events` and `post_requests` tables. It cannot attest a writer's connection settings. Only the trace can.
- **Windows access check** reads `icacls` text and compares the account name. A localized Windows or a domain account may need a stricter check.
- **Cursors and routing** are compared only through `read` and `inbox` output.
- **Self-check.** The Python reference run as both sides passes every check except the two that need the hooks.
