# Migration and rollback

Use a distinct directory for CurrierForge and the older Bash message bus. Set it explicitly with `BUS_DIR` for the pilot. The local release draft provides no history importer.

1. Pause the old workflow and list the tasks still open for each recipient. Take a consistent backup of the old helper and its complete store, including the archive and pending queue.
2. Start the pilot with synthetic messages and receipts in a new directory. Check both directions of the handoff and agree on one active store before real work resumes.
3. Keep the old snapshot to look up historic IDs. If a task needs moving, agree with its recipients, post it to the new store, and keep a record of the old and new IDs. Receipts follow the ID they were issued for.
4. To roll back before admitting new work, pause the pilot and return operators to the matching old helper and old checkpoint. If CurrierForge has accepted work, pause both flows, preserve its full store, and reconcile outstanding tasks and receipts before reopening an older flow. Use CurrierForge to recover its database and keep the older helper pointed at its matching store.

Recovery from a damaged older helper store belongs to the reviewed WSL repair. A retained legacy archive is a source for reconciliation. The portable core works with the new store.

If you used the earlier CurrierForge preview with local-hour buckets, close it and copy its complete store before opening it with this version. The first open upgrades the stored hour buckets to UTC in one transaction. To use the earlier preview again, use its matching pre-upgrade checkpoint and reconcile work accepted after the upgrade.

Preview receipts with a missing target, a receipt as their target, or a label outside the addressed audience remain in the database for recovery. They stay out of current and historical inboxes and cannot close a task.
