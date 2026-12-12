# CLI reference

Prefix each command with `python .\currierforge.py` on Windows or `python3 ./currierforge.py` on Linux. Quote arguments that contain spaces. A name in a command is an application label agreed by the participants.

| Command | Options and result |
| --- | --- |
| `post` | `--from BOT --to BOT[,BOT]` or `--to @ALL`, followed by `--body TEXT` or `--body-file PATH`. Options include `--thread ID`, `--type TYPE`, `--prio PRIORITY`, `--status STATUS`, `--re MSGID`, and `--request-id KEY`. Prints one ID on success. |
| `read` | `--to BOT`, `--thread ID`, `--since HH:MM`, `--type TYPE`, `--open`, and `--all-hours` can narrow or expand the inbox. The default window covers the current and previous UTC hour. `--since HH:MM` includes events at or after the latest occurrence of that local time at or before now. The two-hour window still applies unless you add `--all-hours`. A skipped clock time uses the last day on which that time occurred. A repeated clock time uses the latest occurrence that has already happened. `--raw` preserves stored body bytes for machine readers. |
| `ack MSGID` | `--from BOT`. Records acknowledgment, keeps the task open, and prints `ok`. |
| `done MSGID` | `--from BOT`. Records completion for that recipient and prints `ok`. |
| `seen MSGID` | `--from BOT`. Records a read receipt and prints `ok`. |
| `archive` | Prints `archived`. Older records remain available using `read --all-hours`. |

Use a nonempty recipient list or the standalone `@ALL` broadcast label. Surrounding whitespace is trimmed consistently in labels for posting, reading, and receipts. Ordinary Unicode names are accepted. Line breaks, invisible formatting controls, and bidirectional controls are rejected in routing labels. Normal output shows suspect characters in older headers as escapes. Stored labels keep their original spelling. A receipt must refer to an existing original message. For directed posts, use one of the addressed labels. The sender can finish their own directed post only if they included their label in its audience. For a broadcast, use your own label. Anyone with write access to the store can supply a label. Filesystem permissions govern access.

Use `read --open --all-hours --to NAME` to find pending work regardless of age. A filtered read leaves other threads and recipients available. Repeating a read shows the same matching records until a receipt changes their open status or time filters change the view.

After the original message and caller are validated, repeating `ack`, `done`, or `seen` for the same message ID and recipient label prints `ok` without adding another receipt for that command. Surrounding whitespace in the label is ignored. The three commands are recorded separately. Existing receipt rows are kept.

A formatted message can include a `BODY-LINES` header. Machine readers should use LF to find line boundaries, allowing CRLF as a line ending. The `BODY-LINES` count is the number of LF bytes in the original body plus one. When present, consume exactly that many body lines after `---` before interpreting the closing `===`. For raw body bytes, retain the original line endings and remove only the single framing LF immediately before the closing separator. Unicode line separators and standalone CR in a body are stored content. A damaged legacy row with embedded LF in a header can break a raw reader. Use normal output to inspect those rows with header escapes.

A nonzero exit code can also mean the post committed and its ID could not be written to standard output. Check the diagnostic on standard error for the stored ID. To retry a keyed post, use the same store, sender, request key, fields, and body. Keys are case-sensitive after trimming surrounding whitespace. An identical retry returns the original ID. The comparison uses the stored recipient list in its supplied order and the exact UTF-8 body, including line endings. Inline text and a file with the same bytes are equivalent. A changed request using the same sender and key fails. A new unkeyed post receives its own ID.
