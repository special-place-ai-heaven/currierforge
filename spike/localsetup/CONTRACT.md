# LOCALSETUP prototypes: shared command line

The Go and Rust prototypes follow this contract. The reference is `currierforge.py` at commit `98545b0`. Where this page is silent, the reference decides. The prototypes are evidence for a comparison. Neither is adopted.

## Commands

| Command | Arguments | Stdout on success |
| --- | --- | --- |
| `setup` | none | Two lines: `store ready: PATH`, then `next: "EXECUTABLE" post --from ALICE --to BOB --body "Hello"` |
| `post` | `--from` `--to` (required), `--thread` `--type` `--prio` `--status` `--re` `--request-id`, and one of `--body` or `--body-file` | The message ID and a line feed |
| `ack`, `done` | `MESSAGE_ID --from NAME` | `ok` and a line feed |
| `read` | `--to` `--thread` `--type` `--since HH:MM` `--open` `--all-hours` `--raw`, all optional | Frames, or `(no messages this hour)` |
| `inbox` | `--to NAME` (required), `--after POSITION` `--limit 1..200` | One JSON line, or nothing |
| `fetch` | `MESSAGE_ID --to NAME` (required), `--raw` | One frame |
| `version` | none | One JSON line: `candidate`, `toolchain`, `sqlite_version`, `sqlite_source_id`, `compile_options`. Read from the running SQLite. |
| `help`, `-h`, `--help`, no command | none | Help text |

Defaults, label rules, escaping, framing, order, positions and JSON form are those of the reference. `seen`, `archive` and the upgrade of version 1 and 2 stores are outside this experiment.

## Exit codes

| Code | Meaning | Stderr |
| --- | --- | --- |
| 0 | Success | Empty |
| 1 | The store or the request was refused, or the output failed | One line that starts with `currierforge: ` |
| 2 | Wrong command line | One line that starts with `currierforge: ` |
| 70 | `CF_SPIKE_STOP` ended the process | Empty |

Stdout is empty for codes 1, 2 and 70, unless output itself failed part way.

These messages are the same as in the reference, after the prefix:

- `empty body`
- `BUS_DIR is empty`
- `request ID conflicts with a different post by this sender`
- `receipt target must be an existing original message ID`
- `receipt sender is not a recipient of the original message`
- `message unavailable for this recipient`
- `invalid inbox position for this recipient and store`
- `store is not an empty or supported CurrierForge database`
- `store must use SQLite DELETE journal mode`
- `BUS_DIR is a legacy Bash store; choose a separate CurrierForge directory`
- `store busy; retry`
- `stdout is unavailable; post was not attempted`, or `receipt` or `output` instead of `post`

If stdout is closed when the program starts, `post`, `ack` and `done` are refused before they open the store. Other commands are refused when they have something to print. Stdout that points to the null device is accepted.

Compare only the exit code and the prefix for wrong command lines, file errors, text that is not UTF-8 and other SQLite errors. Their wording differs.

## Store

- `BUS_DIR` selects the store directory. Otherwise it is `%LOCALAPPDATA%\CurrierForge` on Windows, and `$XDG_STATE_HOME/currierforge` or `~/.local/state/currierforge` on Linux. The file is `currierforge.sqlite3`.
- A directory or database that the prototype creates is private. Linux: `0700` and `0600`. Windows: the current user is the owner and has the only grant, and it is not inherited.
- `setup` creates the store, or checks an existing one and changes no messages. It refuses a directory or database that is not private. It changes no PATH, alias, environment, service or listener.
- The other commands also create a missing store, as the reference does. They do not check the access of an existing one.
- Writers use journal mode `DELETE`, `synchronous = FULL`, `foreign_keys = ON`, a two-second busy timeout and `BEGIN IMMEDIATE`. `inbox` and `fetch` open the file read-only.
- A wrong application ID or a newer schema is refused and not changed. A version 1 or 2 store can be used with `inbox` and `fetch`. Other commands refuse it with exit code 1 and do not upgrade it.

## Hooks for the comparison

- `CF_SPIKE_TRACE=FILE`: `post`, `ack` and `done` append one JSON line right after `BEGIN IMMEDIATE` succeeds and before any write. Keys: `application_id`, `user_version`, `journal_mode`, `synchronous`, `foreign_keys`, `busy_timeout_ms`, `begin`. The values are read from that connection. `begin` is the statement that was executed.
- `CF_SPIKE_STOP=before_commit` or `after_commit`: the process ends there with code 70, without cleanup and output. This applies only when the command writes a new event, not to a replay. Any other value is refused with code 1.

## Known differences from the reference

- Arguments must be valid UTF-8. Otherwise the code is 1, also for a file name.
- `--` is refused. A value that starts with `-` follows the argparse rule: it is accepted if it is `-`, a negative number or contains a space. `--option=VALUE` accepts every value.
- `--limit` accepts decimal digits only.
- `BUS_DIR` expands `~` and `~/`, not `~name`.
- `read` with a closed stdout: the prototypes exit with 1 and the message above. The reference also exits with 1, but with a Python traceback.
