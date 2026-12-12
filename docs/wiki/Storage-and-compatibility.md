# Storage and compatibility

The portable core stores messages and receipts in `currierforge.sqlite3` under `BUS_DIR`. A post commits its record before returning an ID. A read filters stored events without consuming them. The archive command preserves older events for history reads. Restrict store access with operating-system permissions. Sender and recipient names are routing labels. Anyone with write access to the store can supply a name.

Use a filesystem that supports SQLite locking. SQLite uses a rollback journal beside the database to recover interrupted transactions. Keep the directory together when taking a backup. Stop every process using the store before copying it. Keep any adjacent SQLite journal alongside the database. [SQLite guidance on copying databases](https://www.sqlite.org/howtocorrupt.html)

The older Bash helper stores hourly Markdown and queued files. Keep those files as their own store. CurrierForge uses the same familiar command verbs with a different storage format. The development checks cover short or failed writes and process interruptions in disposable fixtures. Physical power loss, synced folders, and remote filesystems have separate validation needs.
