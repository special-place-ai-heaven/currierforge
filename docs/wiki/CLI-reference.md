# CLI reference

Prefix each command with `python .\currierforge.py` on Windows or `python3 ./currierforge.py` on Linux. Quote arguments that contain spaces. A name in a command is an application label agreed by the participants.

| Command | Options and result |
| --- | --- |
| `post` | `--from BOT --to BOT[,BOT]` or `--to @ALL`, followed by `--body TEXT` or `--body-file PATH`. Options include `--thread ID`, `--type TYPE`, `--prio PRIORITY`, `--status STATUS`, `--re MSGID`, and `--request-id KEY`. Prints one ID on success. |
| `read` | `--to BOT`, `--thread ID`, `--since HH:MM`, `--type TYPE`, `--open`, and `--all-hours` can narrow or expand the inbox. The default window covers the current and previous UTC hour. `--since HH:MM` includes events at or after the latest occurrence of that local time at or before now. The two-hour window still applies unless you add `--all-hours`. A skipped clock time uses the last day on which that time occurred. A repeated clock time uses the latest occurrence that has already happened. `--raw` preserves stored body bytes for machine readers. |
| `inbox` | `--to BOT [--after POSITION] [--limit N]`. Returns a page of visible event metadata in insertion order across all hours. The default limit is 50 and the valid range is 1 through 200. |
| `fetch MSGID` | `--to BOT [--raw]`. Prints the requested visible event in the same format as `read`. The same error and empty standard output cover missing IDs and IDs the label cannot see. |
| `ack MSGID` | `--from BOT`. Records acknowledgment, keeps the task open, and prints `ok`. |
| `done MSGID` | `--from BOT`. Records completion for that recipient and prints `ok`. |
| `seen MSGID` | `--from BOT`. Records a read receipt and prints `ok`. |
| `archive` | Prints `archived`. Older records remain available using `read --all-hours`. |

Use a nonempty recipient list or the standalone `@ALL` broadcast label. Separate recipients with commas. `post` refuses a sender or recipient name that contains `|` or `;`, or that starts with `@` and is not exactly `@ALL`. Messages stored earlier under such names can still be read. Surrounding whitespace is trimmed consistently in labels for posting, reading, and receipts. Ordinary Unicode names are accepted. Line breaks, invisible formatting controls, and bidirectional controls are rejected in routing labels. Normal output shows suspect characters in older headers as escapes. Stored labels keep their original spelling. A receipt must refer to an existing original message. For directed posts, use one of the addressed labels. The sender can finish their own directed post only if they included their label in its audience. For a broadcast, use your own label. Anyone with write access to the store can supply a label. Filesystem permissions govern access.

Use `read --open --all-hours --to NAME` to find pending work regardless of age. A filtered read leaves other threads and recipients available. Repeating a read shows the same matching records until a receipt changes their open status or time filters change the view.

## Poll for new events

1. Run `inbox --to BOT` for the first page, or `inbox --to BOT --after POSITION` with the last position you saved. Use the same case-sensitive label each time. Surrounding whitespace is trimmed. Choose a single label such as `BOT` for these commands. The `@ALL` label is reserved for broadcast audiences.
2. A nonempty page is one compact UTF-8 JSON line. The object contains an `events` array and a `position` string for the last visible event in the page. Each entry contains `id`, `op`, `from`, `thread`, `type`, and `status` from the stored event. Receipt entries also include `parent` for the original message ID. Use `fetch MSGID --to BOT` when you need the full event. Directed original messages are visible to their addressees. Broadcasts are visible to every label, and valid receipts are visible to the original audience and original sender.
3. Keep the previous position until the command succeeds, the complete line is received and parsed, and you finish handling every entry. Then save the new position. If the read or handling fails, reuse the previous position. Delivery can repeat when you replay a page. An empty page exits successfully with zero output bytes, so keep the previous position and poll again later. These commands create no receipts and store no position for you.

The position is opaque. Keep it with the store and label that produced it. A copy of the store can continue from the same position if it retains the visible anchor event from the shared history. A malformed position, a different label, or a missing or invisible anchor gives a nonzero exit with empty standard output. Check the store and label and retry with a known good position. To recover without one, use `read --open --all-hours --to BOT` to find unfinished work and omit `--after` if you need to replay the event history.

The limit bounds visible events returned, while the query may examine more metadata after the saved position to find them. An unrelated suffix can be examined again on the next poll if the last visible position stays the same. Polling reads metadata without loading message bodies. The recipient label controls routing. Filesystem permissions control who can open the store or choose another label.

**Recover after an interrupted writer.**

An interrupted writer can leave a hot SQLite rollback journal, which holds data SQLite needs to roll back the unfinished write. A read-only `inbox` or `fetch` can then exit nonzero with a read-only database error on standard error and empty standard output. Keep your saved position.

Pause all readers and writers. Preserve the complete store directory, including `currierforge.sqlite3` and its `currierforge.sqlite3-journal` file. Keep the files together and leave the journal in place. On an isolated writable copy only, set `BUS_DIR` to the copy and run `archive` with the CurrierForge version used for that store. Verify that the committed events are present and that the same label and saved position return the expected page. Resume only after this verification, using the retained position. [Troubleshooting and recovery](Troubleshooting-and-recovery.md)

After the original message and caller are validated, repeating `ack`, `done`, or `seen` for the same message ID and recipient label prints `ok` without adding another receipt for that command. Surrounding whitespace in the label is ignored. The three commands are recorded separately. Existing receipt rows are kept.

A formatted message can include a `BODY-LINES` header. Machine readers should use LF to find line boundaries, allowing CRLF as a line ending. The `BODY-LINES` count is the number of LF bytes in the original body plus one. When present, consume exactly that many body lines after `---` before interpreting the closing `===`. For raw body bytes, retain the original line endings and remove only the single framing LF immediately before the closing separator. Unicode line separators and standalone CR in a body are stored content. A damaged legacy row with embedded LF in a header can break a raw reader. Use normal output to inspect those rows with header escapes.

A nonzero exit code can also mean the post committed and its ID could not be written to standard output. Check the diagnostic on standard error for the stored ID. To retry a keyed post, use the same store, sender, request key, fields, and body. Keys are case-sensitive after trimming surrounding whitespace. An identical retry returns the original ID. The comparison uses the stored recipient list in its supplied order and the exact UTF-8 body, including line endings. Inline text and a file with the same bytes are equivalent. A changed request using the same sender and key fails. A new unkeyed post receives its own ID.
