# Migration and rollback

Keep the older Bash bus and CurrierForge in separate directories. Set `BUS_DIR` explicitly. The portable CLI starts with a SQLite store. For an offline copy of Debian hourly files and queued messages, follow the [Debian import rehearsal](../../examples/debian-adapter/README.md#rehearse-a-legacy-import). Check the source independently and reconcile before the first ordinary read or write.

## Start fresh without importing history

1. Pause the old workflow and list the tasks still open for each recipient. Take a consistent backup of the old helper and its complete store, including the archive and pending queue.
2. Start the pilot with synthetic messages and receipts in a new directory. Check both directions of the handoff and agree on one active store before real work resumes.
3. Keep the old snapshot to look up historic IDs. If a task needs moving, agree with its recipients, post it to the new store, and keep a record of the old and new IDs. Receipts follow the ID they were issued for.
4. To roll back before admitting new work, pause the pilot and return operators to the matching old helper and old checkpoint. If CurrierForge has accepted work, pause both flows, preserve its full store, and reconcile outstanding tasks and receipts before reopening an older flow. Use CurrierForge to recover its database and keep the older helper pointed at its matching store.

## Upgrade an existing SQLite store

Before opening an existing CurrierForge store with this version, stop all callers and copy the complete store. Check the upgrade on a copy first. The first writable open (including `read`) upgrades schema versions 1 and 2 to version 3 and adds the request-key table. Version 2 already uses UTC buckets. For the version 1 preview, the same transaction also recalculates the local-hour buckets in UTC. If a version 1 timestamp cannot be read with its offset, the transaction rolls back and reports the affected event.

Roll back with the older program and its matching pre-upgrade checkpoint. Preserve the upgraded store separately, then reconcile messages and receipts accepted after the checkpoint before resuming work. Versions 1 and 2 refuse the upgraded database. A request key can recover an ID only from a store that has recorded the key. Posts accepted before the upgrade have no request key.

Receipts with no valid original target or with a sender outside the addressed audience remain in the database for recovery. They stay out of current and historical inboxes and cannot close a task. Standalone preview status broadcasts with a placeholder reference stay visible as original posts.
