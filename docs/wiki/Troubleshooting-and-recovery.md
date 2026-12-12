# Troubleshooting and recovery

**An inbox is empty.** Verify `BUS_DIR` and the recipient spelling. Try `read --all-hours` to check older records, then reapply the thread and type filters. A recipient’s own DONE hides work from `--open`. Another recipient’s DONE leaves that work visible to them.

**A post returned a busy or write error.** Check the exit code and its message. A post that reports a lock failure returns no ID. Give the other command time to finish. For a command interrupted while returning its output, look for the work in its thread before trying again.

**A file is missing or text looks wrong.** Pass the path using its native shell format and quote paths with spaces. Save the input file as UTF-8. Use `--body-file` for multiline notes and exact line endings. The normal inbox displays terminal controls as text. Use `read --raw` when an automated consumer needs the original bytes.

**The database reports a recovery error.** Pause writers and readers, save a copy of the complete store directory, and work on the copy. Keep the database and any adjacent journal together. A verified backup can be opened in an isolated directory before it becomes active again. [SQLite recovery guidance](https://www.sqlite.org/recovery.html)

**A recipient received no wake.** Check the external notification tool. A CurrierForge message ID or read receipt is a record on the bus.
