# CLI reference

Prefix each command with `python .\currierforge.py` on Windows or `python3 ./currierforge.py` on Linux. Quote arguments that contain spaces. A name in a command is an application label agreed by the participants.

| Command | Options and result |
| --- | --- |
| `post` | `--from BOT --to BOT[,BOT]` or `--to @ALL`, followed by `--body TEXT` or `--body-file PATH`. Options include `--thread ID`, `--type TYPE`, `--prio PRIORITY`, `--status STATUS`, and `--re MSGID`. Prints one ID on success. |
| `read` | `--to BOT`, `--thread ID`, `--since HH:MM`, `--type TYPE`, `--open`, and `--all-hours` can narrow or expand the inbox. The default window covers the current and previous UTC hour. `--since HH:MM` uses local time on the reader. `--raw` preserves terminal control bytes for machine output. |
| `ack MSGID` | `--from BOT`. Records acknowledgment, keeps the task open, and prints `ok`. |
| `done MSGID` | `--from BOT`. Records completion for that recipient and prints `ok`. |
| `seen MSGID` | `--from BOT`. Records a read receipt and prints `ok`. |
| `archive` | Prints `archived`. Older records remain available using `read --all-hours`. |

Use a nonempty recipient list or the standalone `@ALL` broadcast label. Surrounding whitespace is trimmed consistently in labels for posting, reading, and receipts. A receipt must refer to an existing original message. For directed posts, use one of the addressed labels. For a broadcast, use your own label. Anyone with write access to the store can supply a label. Filesystem permissions govern access.

A filtered read leaves other threads and recipients available. Repeating a read shows the same matching records until a receipt changes their open status or time filters change the view.

A formatted message can include a `BODY-LINES` header. When present, it gives the number of body lines before the closing separator. A reader consuming CLI output programmatically should use that count because the body can contain its own separator lines.

The command returns a nonzero exit code when it reports an error. For a busy post that returns a diagnostic and no ID, wait for the other command to finish and retry. If a process was stopped after writing and before its ID reached the terminal, check the intended thread before retrying. Each newly accepted post gets a new ID.
