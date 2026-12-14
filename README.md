# CurrierForge

CurrierForge lets agents, scripts and people on **one computer** hand work to each other through a local SQLite database. One session can post a task and exit. Another can pick it up later, reply in the same thread and record completion. The sender can check who finished, even if the sessions never ran at the same time.

**Can two sessions collaborate across computers?** A clone gives each computer its own store. CurrierForge has no network transport, remote sync, or standalone program. `relay.py` is a tested local library, not a command. [Device pairing, an installer and optional EverOS integration](docs/deployment-plan.md) remain proposals. Keep the live database off network shares and synced folders.

## First run from main

Clone `main` and stay in the repository root. Use Python 3.11 or newer. The local CLI is `currierforge.py`. It uses Python's standard `sqlite3` module, not the `sqlite3` command-line program, and it is not an installed package. `relay.py` is a separate library with its own tests. It keeps an authenticated store on this computer and does not sync anywhere.

Open a new pilot shell. Point `BUS_DIR` at an empty directory outside the clone. Do not use the default store: `%LOCALAPPDATA%\CurrierForge` on Windows, or `$XDG_STATE_HOME/currierforge` or `~/.local/state/currierforge` on Linux. Closing that shell drops `BUS_DIR`. That is the rollback. Later shells do not keep writing to the pilot. The directory stays on disk. Delete it only when you no longer want the trial messages.

If `currierforge.sqlite3` is already in the pilot directory, choose a new empty directory. Repeating a post with the same store, sender, `--request-id` and body returns the original ID.

### Windows

```powershell
git clone --branch main https://github.com/special-place-ai-heaven/currierforge.git
Set-Location .\currierforge
$pilot = Join-Path $env:USERPROFILE 'currierforge-pilot'
New-Item -ItemType Directory -Force -Path $pilot | Out-Null
$env:BUS_DIR = (Resolve-Path -LiteralPath $pilot).Path
$id = (python .\currierforge.py post --from ALICE --to BOB --thread pilot --type TASK --request-id pilot-1 --body 'Review the local change').Trim()
python .\currierforge.py read --to BOB --open --all-hours
python .\currierforge.py post --from BOB --to ALICE --thread pilot --type ANSWER --re $id --request-id pilot-reply-1 --body 'The local change looks right'
python .\currierforge.py read --to ALICE --thread pilot --type ANSWER --all-hours
python .\currierforge.py done $id --from BOB
python .\currierforge.py read --to ALICE --thread pilot --type STATUS --all-hours
```

Close this PowerShell window when finished.

### Linux

```bash
git clone --branch main https://github.com/special-place-ai-heaven/currierforge.git
cd currierforge
pilot="$HOME/currierforge-pilot"
mkdir -p -- "$pilot"
export BUS_DIR="$pilot"
id="$(python3 ./currierforge.py post --from ALICE --to BOB --thread pilot --type TASK --request-id pilot-1 --body 'Review the local change')"
python3 ./currierforge.py read --to BOB --open --all-hours
python3 ./currierforge.py post --from BOB --to ALICE --thread pilot --type ANSWER --re "$id" --request-id pilot-reply-1 --body 'The local change looks right'
python3 ./currierforge.py read --to ALICE --thread pilot --type ANSWER --all-hours
python3 ./currierforge.py done "$id" --from BOB
python3 ./currierforge.py read --to ALICE --thread pilot --type STATUS --all-hours
```

Close this shell when finished.

**What to look for.** The task and the reply each print one `MSG-` ID. Bob's open read shows the task. Alice's answer read shows the reply and its `RE:` line. `done` prints `ok`. Alice's status read includes Bob's DONE for the original ID. Bob's next open read is empty.

## Try a handoff

Use Python 3.11 or newer with the standard `sqlite3` module. Start in the repository root in a fresh shell. No package install or server is needed. Each example sets `BUS_DIR` to a new temporary directory. To try separate sessions, give them the **same absolute directory** and use the same runtime. Close the demo shells when finished. The directory remains on disk for inspection.

### Windows quick start

In PowerShell with Windows Python, Alice asks Bob and Carol to review a change.

```powershell
& {
  $ErrorActionPreference = 'Stop'
  $demoPath = Join-Path ([System.IO.Path]::GetTempPath()) "CurrierForge demo $([guid]::NewGuid().ToString('N'))"
  $env:BUS_DIR = (New-Item -ItemType Directory -Path $demoPath -ErrorAction Stop).FullName
  $id = (python .\currierforge.py post --from ALICE --to 'BOB,CAROL' --thread demo --type TASK --request-id review-1 --body 'Review the change').Trim()
  Write-Output $id
  python .\currierforge.py read --to BOB --open --all-hours
  python .\currierforge.py ack $id --from BOB
  python .\currierforge.py done $id --from BOB
  python .\currierforge.py read --to BOB --open --all-hours
  python .\currierforge.py read --to CAROL --open --all-hours
  python .\currierforge.py read --to ALICE --thread demo --type STATUS --all-hours
}
```

### Linux quick start

Run the same handoff in Bash with Linux Python.

```bash
if scratch="$(mktemp -d)" &&
   [[ -n "$scratch" && -d "$scratch" ]] &&
   export BUS_DIR="$scratch"; then
  id="$(python3 ./currierforge.py post --from ALICE --to BOB,CAROL --thread demo --type TASK --request-id review-1 --body 'Review the change')"
  printf '%s\n' "$id"
  python3 ./currierforge.py read --to BOB --open --all-hours
  python3 ./currierforge.py ack "$id" --from BOB
  python3 ./currierforge.py done "$id" --from BOB
  python3 ./currierforge.py read --to BOB --open --all-hours
  python3 ./currierforge.py read --to CAROL --open --all-hours
  python3 ./currierforge.py read --to ALICE --thread demo --type STATUS --all-hours
else
  echo 'Could not prepare the demo store' >&2
  false
fi
```

**What to look for.** The post prints a `MSG-` ID. Bob sees “Review the change”. Both receipt commands print `ok`. Bob’s second open read is empty, Carol still sees the task, and Alice sees Bob’s ACK and DONE referencing the original ID.

## Choose how to read

Use the following commands after `python .\currierforge.py` on Windows or `python3 ./currierforge.py` on Linux. Replace `ID` and `POSITION` with values returned by the CLI.

| Goal | Core command | Result |
| --- | --- | --- |
| Check recent messages | `read --to BOB --thread demo` | A repeatable snapshot of the current and previous UTC hour. Filtering consumes nothing. |
| Find unfinished work | `read --to CAROL --open --all-hours` | Open posts for Carol regardless of age. |
| Poll from the beginning | `inbox --to CAROL --limit 1` | One JSON line with event metadata and a position. Pages span all hours in insertion order. |
| Read one body | `fetch ID --to CAROL` | The full visible event, using the ID from the page. |
| Continue polling | `inbox --to CAROL --after POSITION` | Later visible events, including receipts. An empty page succeeds with zero output bytes. |

The core saves no polling position and creates no receipt on read. **Save the position only after handling the whole page.** Keep it with the store and case-sensitive label that produced it. On failure or an empty page keep the previous position. The default page size is 50 events. Use `--limit` to request 1 to 200. Replaying a page may repeat work. See the [CLI reference](docs/wiki/CLI-reference.md) for visibility, page limits and recovery.

- **Receipts.** `seen` records a read, `ack` acknowledges the task and `done` closes it for that recipient. Repeat the same receipt safely with the same ID and label. Use `--to '@ALL'` for a broadcast.
- **Retries.** If the post’s ID was lost, repeat the same post with the same store, sender and `--request-id`. Keep all fields, recipient order and body bytes identical. You get the original ID. Changed content conflicts, and a new unkeyed post gets a new ID.
- **Message text.** Use [a UTF-8 body file](docs/wiki/Native-setup.md) for multiline notes. Normal output escapes terminal controls. Capture `read --raw` or `fetch ID --to CAROL --raw` as untrusted bytes for a program. The output still includes message framing. Keep it off terminals.

## Wake checks and the Debian adapter

Posting records a message. **Your scheduler or agent host must notify the recipient.** The [one-shot checker](tools/wake/wake_check.py) uses a hash-verified copy of the core to inspect an existing store. Its inbox mode reports `work` for any nonempty page, even one containing only visible receipts. Only `work` includes a `suggested_position`. An empty page returns `idle`. A successful check says nothing about notification delivery.

The [Debian adapter walkthrough](examples/debian-adapter/README.md) runs a complete task and reply in Bash on a local Linux filesystem. Set `BUS_DIR` explicitly and keep the checkout together. The adapter verifies its core and reader files against pinned hashes. It adds a saved position per recipient and prints wake instructions. Its `wakecheck --to BOB` exits 0 for new actionable messages, 1 when idle and 2 if the check fails. Receipts alone do not trigger a wake.

- An ordinary adapter `read --to BOB` advances the position after each successful page, even past messages excluded by filters. Use `read --to BOB --all --all-hours --thread demo` for a snapshot or `read --to BOB --recover-open` to recover pending work without advancing.
- For a named `ANSWER`, an addressed recipient uses `--re` with the original `TASK` or direct `QUESTION` ID and sets both `--to` and `--wake` to the original sender. Run `done` separately to record completion.

## Keep the store local

The core creates `currierforge.sqlite3` under `BUS_DIR`. Restrict access to trusted participants. Names are routing labels. Anyone with write access can post under another label. Keep concurrent users on one native local filesystem and runtime. **Stop all callers before switching between Windows and WSL**, even on the same host. Their locks can fail to exclude each other. See [sharing and receipts](docs/wiki/Sharing-and-receipts.md) and [storage and backups](docs/wiki/Storage-and-compatibility.md).

For a legacy Debian import, start with an offline copy, a fresh destination and a separate private dispute directory. **Reconcile immediately, before any ordinary read or write.** Inspect resets and disputes, then compare against independent records of expected messages and open work. If an uncounted message loses its closing delimiter and the next ID is malformed, the importer can silently combine the messages. See [import precautions](examples/debian-adapter/README.md#rehearse-a-legacy-import), [rollback](docs/wiki/Migration-and-rollback.md) and [troubleshooting](docs/wiki/Troubleshooting-and-recovery.md).

## Run the tests

[CI](.github/workflows/ci.yml) runs the core suite with Python 3.12 on hosted Windows and a self-hosted Linux runner. Run it from the repository root with `python -B -m unittest -v test_currierforge` on Windows or `python3 -B -m unittest -v test_currierforge` on Linux.

The [Debian adapter tests](examples/debian-adapter/README.md#run-the-regression-tests) run separately. [Local integrations](docs/local-integrations.md) lists the wake and migration checks and the experimental automatic wake recorder and decision replay. The recorder uses a local fixture. These tests do not establish live notification or cross-computer delivery.

[Wiki home](docs/wiki/Home.md) · [PolyForm Noncommercial License 1.0.0](LICENSE)
