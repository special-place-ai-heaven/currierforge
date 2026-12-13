# Debian bus adapter

Use this adapter on a local Linux filesystem when you need the legacy Bash command style, a saved inbox position or a one-time import. It requires Bash, Python 3.11 or later with SQLite, and Linux file locking. For native Windows use the [portable CLI](../../README.md). Keep a single runtime in charge of each store.

## Try a task and a linked answer

From the repository root in Bash, use an empty private directory for this rehearsal. The adapter prints wake instructions for the caller. It does not send notifications.

```bash
if scratch="$(mktemp -d)" &&
   [[ -n "$scratch" && -d "$scratch" ]] &&
   export BUS_DIR="$scratch"; then
  adapter=./examples/debian-adapter/bus.sh
  posted="$(bash "$adapter" post --from ALICE --to BOB --wake BOB --type TASK \
    --thread demo --request-id demo-task --body 'Check the sample')"
  task="$(printf '%s\n' "$posted" | head -n 1)"
  printf '%s\n' "$posted"
  bash "$adapter" wakecheck --to BOB
  bash "$adapter" read --to BOB
  bash "$adapter" ack "$task" --from BOB
  bash "$adapter" post --from BOB --to ALICE --wake ALICE --type ANSWER \
    --thread demo --re "$task" --request-id demo-answer --body 'Sample checked'
  bash "$adapter" done "$task" --from BOB
  bash "$adapter" read --to ALICE --all --all-hours
else
  echo 'Could not prepare the demo store' >&2
  false
fi
```

The first line of the task output contains its message ID. For a named `ANSWER`, supply the original `TASK` or direct `QUESTION` ID with `--re`. The person replying must have been addressed on the original. Set both `--to` and `--wake` to its sender. A receipt records progress silently.

Repeat the answer with the same request key and identical fields to recover its ID. The adapter checks `wakes.log` to suppress a repeat wake for that ID. Keep the log with the store. A log entry records an intended wake. If the caller lost the output, check delivery separately before sending another notification.

| Adapter result | Meaning |
| --- | --- |
| 0 | The command succeeded. For `wakecheck`, the count is positive. |
| 1 | A successful `wakecheck` found no new actionable messages. |
| 2 | The command failed. Read the diagnostic, correct the cause and retry from the last saved position. |
| 3 | A receipt command could not find the referenced message. |

A regular `read --to NAME` saves the recipient's position after each successful page. A failed page can repeat. A filtered read advances the same position past messages it leaves out. To inspect one thread without skipping other work, use a snapshot such as `read --to NAME --all --all-hours --thread demo`. Use `read --to NAME --recover-open` to find older open work without changing the position.

A fresh inbox checks the current and previous UTC hours, including across daylight saving changes. An imported position of zero starts at the beginning of history. The same applies if no earlier message was visible to that recipient. Both `wakecheck` and the first regular read can then find older unread work.

Normal reads and recovery escape terminal control characters. To capture exact bytes for a program, redirect `read --to NAME --recover-open --raw` to a private file. The adapter refuses raw output to a terminal. Treat the captured bytes as untrusted data.

The adapter checks the repository's [core](../../currierforge.py) and [one-shot reader](../../tools/wake/wake_check.py) against reviewed SHA-256 digests. A source change requires a new review and matching pins. Treat a failed verification as a failed operation. Avoid changing files in a checkout while a command runs.

## Existing Debian r2 installations

Stage a complete, reviewed checkout alongside the existing installation. Run the [regression tests](#run-the-regression-tests) from the new checkout with disposable data only. Keep its [importer](cf_import_debian.py), pinned core and reader together. Copying the importer into the old flat directory breaks the relative paths, and the old reader fails the digest check.

Leave the running installation, routing and store unchanged. This update requires no history replay. The import rehearsal below is optional and uses a separate synthetic fixture.

## Rehearse a legacy import

Use a quiescent, offline copy of the legacy history. Choose a new destination and a separate private directory for dispute details. Keep both outside the legacy directory and the checkout. The following example assumes `LEGACY` points to a synthetic legacy fixture.

```bash
(
  : "${LEGACY:?Set LEGACY to the offline fixture directory}"
  [[ -d "$LEGACY" ]] || { echo 'Missing fixture directory' >&2; exit 1; }
  scratch="$(mktemp -d)" || exit 1
  [[ -n "$scratch" && -d "$scratch" ]] || exit 1
  mkdir -m 700 -- "$scratch/private" || exit 1
  printf 'Rehearsal directory: %s\n' "$scratch"
  importer=./examples/debian-adapter/cf_import_debian.py
  python3 -B "$importer" import --legacy "$LEGACY" \
    --store "$scratch/store" --private-dir "$scratch/private" &&
  python3 -B "$importer" reconcile --legacy "$LEGACY" \
    --store "$scratch/store" --private-dir "$scratch/private"
)
```

Check the source path and copy before importing. Supply at least one complete message or `READ` receipt in a `BUS-YYYY-MM-DD-HH.md` file at the top level or under `archive/`, or in a `queue/*.msg` file. Use UTF-8 and end each line with a newline. Each message must close with a `===` line in the file where it started, even when an archive and a current file cover the same hour. If a file is incomplete, recover the original bytes from the offline source before retrying. Adding a delimiter by hand could hide missing work.

If a header includes `BODY-LINES`, it must appear once and contain a positive decimal count of up to 18 digits with no leading zero. Blank lines, literal `===` lines and copied headings all count as body lines. A separate `===` must follow the counted text. For example, a three-line body containing `First`, `===` and `Third` needs a fourth line for the closing delimiter.

**Check uncounted messages against an independent record.** Without `BODY-LINES`, the importer takes the next `===` line as the end of the body. It rejects a complete embedded header with a recognized message ID. If the first message lost its closing line and the next ID is malformed, the importer can silently include the second message in the first body. Reconciliation uses the same parser and can pass in that case. Compare expected IDs, message boundaries and open tasks with a trusted backup or sender records. Stop if anything is missing or combined and recover the original files before retrying.

Keep each saved inbox position with the history it came from. A unique accepted message ID can identify the last message read even when the byte offset is stale. If the ID occurs more than once, the importer needs the start of a known hour or the start or end of a matching record in that hour. Otherwise it stops before publishing the store.

For a byte position, count the archived file first and then the current file for that hour. Zero means the start of the hour. The exact end of the combined files is valid. Without a usable ID, a position inside a message, beyond the file or in a missing hour resets the inbox to the beginning of history. This can repeat earlier work. Check `invalid_legacy_cursor_offsets` in the reconciliation report even when the command succeeds. Investigate any resets against the original offline copy.

Review tasks with multiple recipients before comparing the results. The import preserves the legacy ledger's task-wide completion rule. If one addressed recipient marked a task `DONE` or `REJECTED` in the ledger, it closes for everyone. In a new CurrierForge task, each recipient can finish separately. A ledger `ACK` alone leaves work open.

Run reconciliation immediately after import, before any regular or filtered read, post or receipt. A read can advance a saved inbox position. The check compares positions with their expected starting points and cannot tell later progress from a skipped message. If a reader has already advanced, repeat the rehearsal in a new disposable store. Leave the existing positions intact.

The store's `.import-provenance.json` records hashes of the parsed history, imported database and private `disputes.jsonl`. Reconciliation verifies the hashes and checks the database even when there are no recipients. A mismatch fails the check even if the open task counts agree. These hashes detect changes but do not authenticate the source. Earlier imports lack this record and cannot pass this check.

Inspect the aggregate counts and review any disputes privately. A duplicate record does not explain a missing original. Resolve unexplained differences and check rejected recipient labels before considering a switch. This example leaves your installed callers alone.

An existing destination prevents import. A competing importer holds a persistent lock file. Leave that file in place. If writing the private dispute report fails, correct the private destination and retry the import. Keep the original history and any unrelated partial directories intact.

## Run the regression tests

```bash
python3 -B -m unittest discover -s examples/debian-adapter -p 'test_*.py' -v
```

The tests use disposable fixtures. See the [deployment design](../../docs/deployment-plan.md) for the separate proposal to exchange tasks across machines.
