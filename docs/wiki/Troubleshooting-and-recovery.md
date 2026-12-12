# Troubleshooting and recovery

**An inbox is empty.** Verify `BUS_DIR` and the recipient spelling. Try `read --open --all-hours --to NAME` to check for older pending work. Add the thread and type filters when you need a narrower view. A recipient’s own DONE hides work from `--open`. Another recipient’s DONE leaves that work visible to them.

**A post returned a busy or write error.** Check the exit code and its message. A post that reports a lock failure returns no ID. Give the other command time to finish.

**A post lost its output.** A diagnostic can report that the post was stored and give its message ID. If you supplied `--request-id`, retry with the same sender, key, fields, and body to recover the original ID. For an unkeyed post with an uncertain result, check the thread for the matching sender, time, and body before trying again.

**An `ack`, `done`, or `seen` command lost its `ok` output.** Check standard error. When CurrierForge detects unavailable output before the write, it skips the receipt. If writing the confirmation fails after the receipt is recorded, the command exits nonzero and reports the recorded outcome when standard error is available. Restore working output and repeat the same command with the same store, original message ID, and `--from` label. A repeat confirms the receipt with `ok` and leaves the existing row alone.

**A file is missing or text looks wrong.** Pass the path using its native shell format and quote paths with spaces. Save the input file as UTF-8. Use `--body-file` for multiline notes and exact line endings. The normal inbox displays terminal controls as text. Use `read --raw` when an automated consumer needs the original bytes.

**A date filter or upgrade reports an invalid timestamp.** The diagnostic identifies the stored event. Date-filtered reads validate timestamps before writing their results. An upgrade that cannot reindex the old timestamps leaves the original store format intact. Work on a backup copy for recovery.

**The database reports a recovery error.** Pause writers and readers, save a copy of the complete store directory, and work on the copy. Keep the database and any adjacent journal together. A verified backup can be opened in an isolated directory before it becomes active again. [SQLite recovery guidance](https://www.sqlite.org/recovery.html)

**A recipient received no wake.** Check the external notification tool. A CurrierForge message ID or read receipt is a record on the bus.
