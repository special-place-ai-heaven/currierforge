# Offline outbox and local mapping

`outbox.py` keeps a durable record of what one actor sends and receives, and maps each relay event to one message in a local CurrierForge store. It is a library for a future client. It opens no network connection, pairs nothing and holds no credentials. The caller carries bytes to and from a relay. See the [offline contract](offline-contract.md) for the message format.

## Use

```python
from outbox import Outbox

with Outbox(outbox_file, relay_id="r1", project="A", device="left", actor="LEAD", store=store_directory) as box:
    position = box.enqueue(envelope)                     # saved before anything is sent
    for position, _ in box.pending():
        box.submit(position, session.submit)             # sent while the outbox is locked
        box.materialize(position)                        # the sender's local copy
    box.receive(event_id, raw_event)                     # saved before any local effect
    box.apply(event_id, still_assigned)                  # checked, posted through the core, then mapped
    box.capture()                                        # queue local seen, ack and done
```

- **Files.** Use absolute paths. `outbox_file` needs its own private directory, under the same storage rules as the [local relay](offline-contract.md#local-sqlite-relay). `store` is an existing private core directory. On Linux its mode must be `0700`. On Windows the outbox does not check the access list of `store`.
- **One outbox per actor.** Give each actor its own outbox file, even when several actors use one device or one core store.
- **After a restart.** Reopen with the same values, then work in this order. Repeating a completed call returns the same position or local ID.
  1. Call `box.recover(position, session.lookup)` for everything in `uncertain()`.
  2. Call `box.materialize(position)` for every position in `unfinished()["outgoing"]`. Until your own message has its local copy, applying a receipt or answer to it returns `gap`.
  3. With the local relay, call `session.pull()` without a cursor. It returns the first deliveries after the last confirmed one, at most 50 unless you set `limit`. Repeat `box.receive(...)`, `box.apply(...)` and `session.apply(...)` for each, in order. Then pull again with the `cursor` of that page, until a page has no entries. `unfinished()` is not enough here, because it no longer lists a delivery that the outbox finished just before the stop.
  4. Submit what is left in `pending()`, and materialize each one.
  5. Finish what is left in `unfinished()`.
- **With the local relay.** The [local relay](offline-contract.md#local-sqlite-relay) keeps its own record of what was applied. After `box.apply(...)` succeeds, call `session.apply(scope=..., position=...)` for the same delivery before you submit a reply or receipt to it. Otherwise the relay answers `gap`.

### Checking authority before a local effect

`apply(event_id, authorize)` needs a function that answers whether this actor may still receive the event. The outbox calls `authorize(event_id, raw)` once with the exact saved bytes, after its own checks. Only after `True` does it record that it starts, check the files, the history and all holds again, and write to the core.

| Answer | Result |
| --- | --- |
| `True` | The event is written to the core. |
| Any other value | `forbidden` |
| An error | The same error reaches you. |

After a refusal the core is unchanged, no attempt is recorded, the event is not on hold and it stays in `unfinished()`. Call `apply()` again when authority is back.

A copy in the core is not enough to skip the question, because another actor's outbox may have written it. The outbox skips it in only two cases: the event is already finished, or an earlier `apply()` on this outbox got `True` and was interrupted, and the copy now exists.

With the local relay, read the delivery again. The relay checks the current routes and raises `RelayError` with the code `forbidden` if the assignment was withdrawn. `before` is the cursor that ends just before this delivery, or `None` for the first one after the last confirmation:

```python
def still_assigned(event_id, raw):
    entry = json.loads(session.pull(cursor=before, limit=1))["entries"][0]
    return (entry["event_id"], entry["payload"]) == (event_id, json.loads(raw))
```

`materialize()` writes the sender's own copy and does not ask. Two limits remain:

- Authority can be withdrawn between the answer and the core write. This is normally a moment. If another client of the same outbox takes the lock in between, it can be about 10 seconds.
- Several outboxes can share one core store. If this outbox got `True` and stopped before its write, another actor's outbox then wrote the copy, and authority was withdrawn after that, the next `apply()` finishes without asking.

### Sending and recovering

- **`submit(position, send)`** is the way to send. It first saves a mark that the event may have been sent. Then it locks the outbox, checks the files, the history and all holds again, calls `send(raw)` once and saves the returned event ID. While it runs, no other client can add a hold. If the position is on hold, is behind a hold or refers to a message on hold, it returns `conflict` and does not call `send`.
- **`uncertain()`** lists the positions that were marked but have no event ID, with their exact bytes. It ignores holds, so nothing that may have been sent disappears from view.
- **`recover(position, lookup)`** asks the relay whether the exact original bytes were already accepted, and saves the event ID if so. It never sends, so it also works on and behind holds. It does not release a hold. A position that is itself on hold still blocks later ones. A receipt is finished once its event ID is saved. If it waited only because the message it refers to is on hold, later positions can then be sent, as if the interruption had not happened. `None` means that the relay did not accept the event. The position then stays listed, and you can submit it once nothing is on hold. After a device was replaced, the relay's lookup answers `forbidden` for events of the old device, and the position stays in `uncertain()`.
- If `lookup` is unavailable or fails, keep the position as it is and report it. Do not send it again past a hold.
- **`send`, `lookup` and `authorize` must return or raise within a bounded time.** The outbox has no timeout for them. You set the bound, for example on the relay session or the socket. While one of them runs, the outbox stays locked for every other client. Do not call the same outbox from inside them. Their own errors reach you unchanged. An error from another outbox puts nothing on hold here.
- If the relay refuses a send, the mark stays and the position remains in `uncertain()`. No call clears it. Only a saved event ID removes the position from that list.
- **`pending()` with `accept()`** does not protect against a hold that is added between reading and sending. Because it hands out bytes that can be sent, `pending()` marks every position it returns as possibly sent before it returns. If the relay accepted one and a hold then blocks `accept()`, the position stays in `uncertain()`, and `recover()` can save its event ID. So `uncertain()` can also list positions that were only read. Use `accept()` only to record an event ID that you already have.

With the local relay, pass `session.submit` and `session.lookup`. `session.lookup(raw)` reads only. It answers for the session's own actor, device and exact original bytes, and returns `stale` once the relay has recorded that the request expired.

## Errors

`OutboxError.code` is one of these values.

| Code | Meaning |
| --- | --- |
| `invalid` | The value, size, path or message type is not allowed. |
| `forbidden` | The project, sender, audience or parent does not permit this event, or `authorize` did not return `True`. |
| `gap` | An earlier step or the parent is not finished. Nothing changed. Try again later. |
| `conflict` | Evidence contradicts itself. When it concerns one event, that event stays on hold. |
| `reconcile` | Evidence is missing, or the core store or outbox file was replaced. Stop and investigate. |
| `incompatible` | The core store is not schema 3, or a command line would exceed 8,192 UTF-16 units. |
| `unavailable` | The core was busy, timed out or failed. Try the same call again. |

Every call first checks the profile, both files and all retained history. Saved events are numbered without gaps in each direction, and the highest number is stored separately. If any saved event is missing, the last one included, every call returns `reconcile` and no number is used again.

**One damaged record stops everything.** If proof of finished work is altered or lost, every call fails, also for unrelated events. The code is `conflict` when the proof was altered and `reconcile` when it is missing. The outbox does not skip the damaged record or work around it, because it cannot tell what else was lost. Stop, keep both files and investigate.

**Moved or replaced files.** The outbox checks that both paths still name the files it opened: when a transaction starts, just before and after it commits, during each core write, and around the exact comparison that follows a message. If one was renamed or replaced, the call returns `reconcile`.

**Several processes.** While the core writes a message or receipt, the outbox file stays locked. The holds are checked again under that lock, so a hold saved before the write stops it. Another call waits about 10 seconds for the lock, then returns `unavailable`. Try it again.

**Holds.** An event goes on hold when its evidence contradicts itself. Examples are other bytes for a known event ID, or a second event ID for a known inbound message or receipt. The saved bytes are never replaced. An unfinished reply or receipt also stops while the message it refers to is on hold. Nothing later in the same direction passes either kind of stop: `pending()` ends before it, and direct calls to `accept()`, `materialize()` and `apply()` return `conflict`. New events can still be saved behind it. Work that already finished keeps its local ID. There is no call that releases a hold.

Calling `enqueue()` with changed bytes under a used request key is refused with `conflict`. The original stays pending and is not put on hold.

## What it accepts

- **Exact bytes.** Messages go through the core's `--body-file`, and the complete raw output is compared. The limit is 1,048,576 bytes for the whole envelope. Nothing is trimmed, converted or split.
- **Not the Debian adapter.** The adapter changes newlines in body files and limits TASK, QUESTION and ANSWER to 3,000 bytes and REVIEW to 6,000. The outbox never calls it. REVIEW is not a version 1 type and is refused.
- **Receipts.** `capture()` takes only real `seen`, `ack` and `done` commands by this actor on imported messages. A STATUS post with a parent is not supported and is not sent. If a receipt's message is not mapped yet or is on hold, capture stops there and returns that receipt's local ID as `waiting`.
- **Audience.** A message that names its own sender as a recipient is refused whole. Nothing is dropped from an audience.

## Limits

- **Writes run in your process.** Posts and receipts use the core's own `cli()` and `add_event()` functions in the client's process, through a connection to the existing core file. If the client is killed, its write ends too, and SQLite rolls back what was not committed. If it is killed after the commit, a retry finds the local ID. Only the first setup and the exact comparison of a message still start the core as a separate process. Neither adds a message.
- **Depends on core functions.** A change to `cli()`, `add_event()` or how they begin a transaction needs a review here, not only a new core schema.
- **Slow sending.** Other calls on the same outbox wait while `submit()` sends. After about 10 seconds they return `unavailable`.
- **Rename at the last instant.** The operating system offers no way to check a file name and commit in one step. If a file is renamed in the instant between the last check and the commit, the commit lands in the renamed original. The outbox checks again right after each commit, so the call then returns `reconcile`. It does not report success. If the program is also killed in that instant, nobody sees that error. After a renamed core file, the next open returns `reconcile`. After a renamed outbox file, the next open finds nothing at the path and creates a new, empty outbox. If an outbox is unexpectedly empty, stop and look for the renamed file before you send anything.
- **Swapped during a write.** Once the core's write lock is held, and before anything changes, the outbox checks both files, the core version and any earlier copy again. It checks the files after each further step. A file that replaces the core after that point does not receive the write, because the connection stays on the original. The original can then hold a message that is not mapped, and the call returns `reconcile`.
- **Hold after a core write.** If a hold is added after the core has saved a message or receipt, but before the outbox has mapped it, the effect stays in the core without a mapping. A DONE saved this way still closes the work. The call returns `conflict`, also after a restart, because no call releases a hold.
- **No automatic restore.** A copied or restored outbox file or core store normally returns `reconcile`. Do not work around this. Resuming needs independent and continuous records since the snapshot, a certain clock, intact originals and a snapshot at most 30 days old. This library cannot check those conditions and has no restore call.
- **Rollback in place.** If both files keep their identity and are rolled back together to a consistent earlier state, the library cannot tell. The same applies if the core loses a post and its request key before the local ID was recorded, and no later history shows the loss. A retry then creates a new local ID.
- **Altered orphan.** If the core commits a post, its request key is lost and its text also changes before the ID is recorded, a retry does not recognize the old copy.
- **Same text twice.** Two saved events with identical text are kept apart by their request keys, in any retry order. After an interrupted attempt, an identical local post by the same sender that belongs to no saved event looks like a lost key. Every call then returns `reconcile`. This can also happen when another actor's outbox shares the core store and posts that text first.
- **Outbox version.** This is outbox format 4. Earlier drafts are refused with `reconcile`. Format 1 has no stored highest number, so a missing event could not be detected. Format 2 does not say whether a local copy already existed before an interrupted attempt. Format 3 does not say which events may have been sent. There is no conversion, because it would have to assume that nothing was lost. Keep the old file for investigation and do not replace it with a new one while it holds unfinished work.
- **Older shared stores.** The core refuses a directory that holds an old Bash store. That rule is inside a core function that reads `BUS_DIR`, so the outbox has its own copy of the four conditions. Change both together.
- **Core schema.** The outbox reads the core database directly and read-only to check keys and receipt IDs. All writes use the core's own writer. A new core schema needs a review here first.
- **Not included.** Page validation, position confirmation, the 30-day replay window, retries with delay and notifications belong to later work. Record every event on a page before confirming any of it.
- **Cost.** Each call rereads all retained history, so long histories make it slower.
- **Interrupted setup.** If the first open is killed, the outbox file can be incomplete and later opens return `reconcile`. Remove that file only if no call on it ever succeeded.
- **Leftover file.** A killed post can leave a private `body-` file beside the outbox. Delete it when no client is running.
