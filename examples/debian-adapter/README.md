# Debian bus adapter

Use this adapter on a local Linux filesystem when you need the legacy Bash command style, a saved inbox position or a one-time import. It requires Bash, Python 3.11 or later with SQLite, and Linux file locking. For native Windows use the [portable CLI](../../README.md). Keep a single runtime in charge of each store.

## Try a task and a linked answer

From the repository root in Bash, use an empty private directory for this rehearsal. The adapter prints wake instructions for the caller. It does not send notifications.

```bash
export BUS_DIR="$(mktemp -d)"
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
```

The first line of the task output contains its message ID. For a named `ANSWER`, supply the original `TASK` or direct `QUESTION` ID with `--re`. The person replying must have been addressed on the original. Set both `--to` and `--wake` to its sender. A receipt records progress silently.

Repeat the answer with the same request key and identical fields to recover its ID. The adapter checks `wakes.log` to suppress a repeat wake for that ID. Keep the log with the store. A log entry records an intended wake. If the caller lost the output, check delivery separately before sending another notification.

| Adapter result | Meaning |
| --- | --- |
| 0 | The command succeeded. For `wakecheck`, the count is positive. |
| 1 | A successful `wakecheck` found no new actionable messages. |
| 2 | The command failed. Read the diagnostic, correct the cause and retry from the last saved position. |
| 3 | A receipt command could not find the referenced message. |

A regular `read --to NAME` advances the recipient's position by successfully handled page. A failed page can repeat. Use `read --to NAME --all --all-hours` to inspect history without changing the position, or `read --to NAME --recover-open` to recover older open work. Use snapshot reads when filtering so a position read cannot skip unrelated messages.

The adapter checks the repository's [core](../../currierforge.py) and [one-shot reader](../../tools/wake/wake_check.py) against reviewed SHA-256 digests. A source change requires a new review and matching pins. Treat a failed verification as a failed operation. Avoid changing files in a checkout while a command runs.

## Existing Debian r2 installations

Stage a complete, reviewed checkout alongside the existing installation. Run the [regression tests](#run-the-regression-tests) from the new checkout with disposable data only. Keep its [importer](cf_import_debian.py), pinned core and reader together. Copying the importer into the old flat directory breaks the relative paths, and the old reader fails the digest check.

Leave the running installation, routing and store unchanged. This update requires no history replay. The import rehearsal below is optional and uses a separate synthetic fixture.

## Rehearse a legacy import

Use a quiescent, offline copy of the legacy history. Choose a new destination and a separate private directory for dispute details. Keep both outside the legacy directory and the checkout. The following example assumes `LEGACY` points to a synthetic legacy fixture.

```bash
: "${LEGACY:?Set LEGACY to the offline fixture directory}"
scratch="$(mktemp -d)"
mkdir -m 700 "$scratch/private"
importer=./examples/debian-adapter/cf_import_debian.py
python3 -B "$importer" import --legacy "$LEGACY" \
  --store "$scratch/store" --private-dir "$scratch/private" &&
python3 -B "$importer" reconcile --legacy "$LEGACY" \
  --store "$scratch/store" --private-dir "$scratch/private"
```

Check the source path and copy before importing. Supply at least one complete message or `READ` receipt in a `BUS-YYYY-MM-DD-HH.md` file at the top level or under `archive/`, or in a `queue/*.msg` file. Use UTF-8 and end each line with a newline. Each message must close with a `===` line in the file where it started, even when an archive and a current file cover the same hour. If a file is incomplete, recover the original bytes from the offline source before retrying. Adding a delimiter by hand could hide missing work.

If a header includes `BODY-LINES`, it must appear once and contain a positive decimal count of up to 18 digits with no leading zero. Blank lines, literal `===` lines and copied headings all count as body lines. A separate `===` must follow the counted text. For example, a three-line body containing `First`, `===` and `Third` needs a fourth line for the closing delimiter.

Inspect the aggregate counts and review any disputes privately. Reconciliation checks the target database even when there are no recipients, then compares open assignments by recipient. A successful comparison can include explained differences. Resolve unexplained differences before considering a switch. This example leaves your installed callers alone.

An existing destination prevents import. A competing importer holds a persistent lock file. Leave that file in place. If writing the private dispute report fails, correct the private destination and retry the import. Keep the original history and any unrelated partial directories intact.

## Run the regression tests

```bash
python3 -B -m unittest discover -s examples/debian-adapter -p 'test_*.py' -v
```

The tests use disposable fixtures. See the [deployment design](../../docs/deployment-plan.md) for the separate proposal to exchange tasks across machines.
