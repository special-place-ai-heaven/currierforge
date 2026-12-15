# Offline handoff and version 1 message fixtures

Use one synthetic task to check two different claims. **A0 runs the real local CLI** against two disposable stores. **A1 checks a proposed exchange format** and simulates failures with fixed inputs. A passing A1 describes how a future client and relay must behave. It gives no evidence of network delivery, authentication, durable remote storage or notifications.

## Run from the repository root

Use Python 3.11 or newer with SQLite and a writable private local temporary directory. No installation, accounts, shared folder, message history or network connection is required. Leave the two stores separate. The scenario supplies its own store paths to the CLI. A1 includes the local A0 checks.

### Windows PowerShell

```powershell
python -B -m tests.deployment.scenario A0
python -B -m tests.deployment.scenario A1
python -B -m tests.deployment.scenario V2
python -B -m unittest -v tests.deployment.test_offline
```

### Debian

```bash
python3 -B -m tests.deployment.scenario A0
python3 -B -m tests.deployment.scenario A1
python3 -B -m tests.deployment.scenario V2
python3 -B -m unittest -v tests.deployment.test_offline
```

Each scenario writes one JSON result. Check the process exit code as well as the status. The following examples show only selected fields. The `real` and `simulated` sections keep observations from the local CLI separate from fixture expectations.

| Exit | Example fields | Meaning |
| --- | --- | --- |
| 0 | `{"case":"A1","status":"pass"}` | All requested checks completed. |
| 1 | `{"case":"A1","status":"fail","error":"page_byte_limit"}` | A behavior differed from the contract. |
| 2 | `{"case":"A1","status":"invalid","error":"invalid_setup"}` | The invocation or setup was invalid. Check the case, checkout, interpreter and temporary storage. |

Keep reports free of message text, local paths and generated IDs. Compare logical identities and exact bytes inside the run. Each new database can assign different IDs.

## A0 · Local evidence

Post the task with a request key and a UTF-8 body file. The body includes non-ASCII text, CRLF, a literal `===` separator and a final LF. Read open work across all hours, inspect an inbox page with a limit of one and fetch the visible event. Compare the raw framed body without decoding line endings or stripping trailing whitespace. An identical retry must keep the original ID. Check both stores using local-only controls so that silently sharing one database fails the scenario.

See the [local CLI reference](wiki/CLI-reference.md) for snapshot, paging and receipt behavior. The [deployment proposal](deployment-plan.md#delivery-contract) describes the future network boundary.

## A1 · Proposed message contract

Use the [portable vectors](../tests/deployment/fixtures/v1.json) as data. The JSON file is a container for examples. Measure the encoded object inside it, excluding indentation and any newline added by a file editor.

Encode a message as one compact UTF-8 JSON object, with keys sorted in ascending order, no insignificant whitespace, no ASCII escaping of ordinary Unicode and no trailing newline. Preserve array order. Reject duplicate, unknown and missing fields, invalid UTF-8 and noncanonical encodings. For the Python reference use `json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")`. Check the input against that encoding after validating field types.

These rules cover this fixed schema only. All field names are ASCII. Use unsigned decimal integers without leading zeros. Escape double quotes and backslashes, leave forward slashes literal and reject control characters in headers. Reject a byte-order mark before a JSON object. Preserve a leading byte-order mark *inside the decoded body* as content. Never normalize Unicode. For example, precomposed `é` and `e` followed by U+0301 are different bytes, including in a retry.

| Field | Rule |
| --- | --- |
| `v` | Integer 1. Reject other versions and booleans. |
| `project`, `sender`, `request_id` | These three values identify a request. Different projects may reuse the same sender and key. |
| `to` | Ordered, nonempty list of named recipients. Reject duplicate, broadcast, unknown or ambiguous destinations. |
| `type`, `thread`, `priority`, `status` | TASK, QUESTION or ANSWER. Use a nonempty thread, `normal` or `high` priority and `OPEN` status. |
| `parent` | Null for a new TASK or direct QUESTION. An ANSWER refers to the original event in the same project. |
| `body_b64` | Standard padded base64 of the original nonempty UTF-8 bytes. No line wrapping, replacement characters from decoding errors or newline conversion. |

### Portable field limits

Measure decoded field values in UTF-8 bytes before JSON escaping. Count the escaped form toward the complete object budget. These limits are inclusive.

| Value | Bound |
| --- | --- |
| Project, sender, recipient and other actor labels | 1 to 64 bytes each |
| Named recipients | 1 to 16 distinct labels |
| Thread | 1 to 512 bytes |
| Other IDs, including device, relay, event, delivery, parent and request | 1 to 128 bytes each when present |
| Cursor | 1 to 1,024 ASCII bytes |
| Generation, entry position and confirmation through position | Integers from 1 through 9,007,199,254,740,991 |
| Starting position and empty-page cursor position | Same range with zero also allowed |

The integer ceiling preserves exact positions in clients that use binary64 numbers. Never wrap a position. Stop and reconcile before exhaustion. Use nonempty single-line text for IDs and threads. Reject surrounding whitespace, control and format characters, and Unicode line and paragraph separators. Routing uses stable labels. A display name is never an address.

**Local command budget.** Check the whole argument list before applying a message, including the executable, script, options and absolute paths. For both platforms use Windows quoting (`subprocess.list2cmdline`), count UTF-16 code units and include one terminating NUL. Refuse more than 8,192 units. This conservative fixture budget keeps path and quoting overhead visible even on a host with more room. Do not truncate or change a stored field. Hold an item that cannot be applied locally at the last safe position.

Pass body bytes to the core through a private file with `--body-file`. Keep them out of the command line. Use dedicated local temporary directories, an explicit disposable store and a child environment limited to the required OS and temporary-directory settings. Never inherit a live bus path or credentials. The maximum-size example checks a real keyed post and raw fetch from a path containing spaces.

### Body bytes through local tools

The portable body is the exact content of the original UTF-8 file. Local tools do not all keep it.

| Input | Body that is stored |
| --- | --- |
| Core `--body-file` | The file's bytes unchanged, including a leading byte-order mark, CRLF, lone CR and every final LF. An empty file or invalid UTF-8 is refused. |
| Core `--body` | The text as the shell passed it. The shell can change quoting and newlines first, so this is no evidence of a file's bytes. |
| Debian adapter `--body-file` | CRLF and lone CR become LF, then every trailing LF is removed. A file of newlines alone becomes empty and is refused. |
| Debian adapter `--body` | The text as the shell passed it, without that conversion. |

**Two separate size limits.** The adapter accepts at most 3,000 UTF-8 bytes for a TASK, QUESTION or ANSWER, counted after its conversion. Its 6,000-byte limit for REVIEW is local only, because REVIEW is not a version 1 type. The portable limit is 1,048,576 bytes for the whole canonical envelope, including metadata and base64. Meeting one limit does not show that the other is met.

**Keep the bytes or refuse the transfer.** These rules apply to a future client. This contract provides no transport.

1. Before any inbox insertion or change of position, check that the local route keeps every byte and accepts the full size. The adapter does not. If no suitable route exists, refuse the transfer and leave the inbox, queue and confirmation position unchanged.
2. Write the decoded `body_b64` bytes to a private file and post it with the core's `--body-file`.
3. Run `fetch ID --to LABEL --raw` and capture the output as bytes. Compare the complete framed output, with the unchanged decoded body between the `---` line and the final `===` line. One LF after the body, before the closing `===` line, is framing. It is separate from any trailing LFs in the original. Do not split on separators, because a body can contain them.
4. On any difference, do not record the mapping or confirm the item. Hold it at the last safe position.

Never repair newlines, add or remove a final LF, or resend adjusted text. Changed bytes are a different body and conflict under the same request key.

### Trusted inputs and local compatibility

**Version 1 is limited to the owner’s private virtual server (VPS) and trusted operators.** Require mutual TLS (mTLS) in transit, encrypted relay storage and encrypted backups. The relay and its trusted operator can read message content. Version 1 excludes end-to-end encryption (E2EE). These are design requirements. The offline checks neither implement nor verify those protections.

Reopen A1 before changing hosts, trusting a different kind of operator or requiring confidentiality from the server. Reassess envelope size, recipient changes, key rotation, recovery and compatibility before extending the design.

All agents with access to one writable profile share one trust domain. Separate mutually untrusted actors by OS account or a trusted broker before using this design. Neither an inbox filter nor a label isolates writers on the same profile. The rule above still holds for this version. The relay will register several actors on one device, each on its own paired seat, as the [deployment proposal](deployment-plan.md#4-seats-actors-and-sessions) describes. That authenticates a seat to the relay. It does not isolate two agents that can write the same local profile.

**Version 1 fixture scope.** The version 1 fixture still gives every actor one device, and no two actors share a device. It has no seat, no session ID and no handover envelope. Those checks are in the version 2 vectors. A1 and its expected results stay unchanged.

The fixture registration supplies the project, device and permitted actor independently of the submitted message. Compare the claimed project and sender against that registration. Check the recipient on a receipt the same way. Reject forged labels, even if an identically named actor exists in another project. These are policy examples with synthetic principals. No device credential is issued or authenticated.

Use the portable subset `[A-Z][A-Z0-9_-]*` for project and agent labels. Exclude Windows device names such as `CON`, `NUL`, `COM1` and `LPT1`. Reject case aliases, whitespace, commas, path components, control characters and invisible formatting. Do not repair input by trimming or changing its case. Preserve the exact spelling of other header fields across the local CLI boundary. The local CLI and Debian adapter each allow some additional names. No local naming rule changes here.

Validate the entire audience before admission. Each recipient must resolve to one allowed device. A TASK can have several recipients. A direct QUESTION has exactly one. A named ANSWER requires the exact parent event ID in the same project, a matching thread, an addressed actor and the original sender as sole destination. A local helper gains no remote permission from a delegation. A denial leaves the queue and confirmation position unchanged.

**Assignment.** Resolve every recipient at one route revision and commit all assignments or none. Preserve both endpoints of each assignment, including the project, actors, devices and permission to send that message type in that direction. Recipients receive the original immutable envelope including the full ordered audience. They can see the other named recipients. Do not include registration records or device credentials.

Check the original assignment and current permission before returning a page, applying an item, confirming delivery, looking up a parent or accepting a reply or receipt. An active device registration alone is insufficient. If the original route is withdrawn or either endpoint moves, pause pending work and refuse new returns against that assignment. Never deliver an earlier answer or receipt to the replacement device. Resolve or cancel held entries explicitly before resuming the stream. A later entry cannot bypass the stopped position.

**Parent lookup.** Order predecessors first when possible. Before linking an answer or applying a receipt, verify the expected original local ID, store of origin and SHA-256 digest of the canonical original envelope against the preserved mapping. A matching name alone cannot establish identity. If the original is missing, permit a separate authorized lookup of that exact event. The lookup cannot advance the delivery position. A missing, mismatched or denied original holds the child and its successors. Resume only once the exact original and its authority are verified.

**Route outcomes.** Check syntax before routing. Malformed input fails decoding. For valid messages, `unknown_route` means a recipient has no destination and `ambiguous_route` means it has several. Use `forbidden` for a principal, sender, project, edge or parent mismatch. The separate `route_defense` examples bypass decoding to check the policy in isolation, including the `broadcast` denial. Stop automatic retries after an identity error, a conflicting request or a stale cursor. Retry a temporary disconnection with the same request key.

**Receipts.** A separate version 1 object has exactly `v`, `project`, `event`, `recipient` and `action`. Use `seen`, `ACK` or `DONE` with the original event ID. Track each action by project, original event, recipient and action. Repeating the same action has one effect. Seen and ACK leave work open. DONE closes it for that recipient alone. An answer does not imply completion. A delivery confirmation records transfer and cannot substitute for any of these actions.

## Full delivery page

The following example is the canonical empty first page. It carries the starting position forward. It differs from the local CLI, which emits zero bytes for an empty inbox page.

```json
{"after":0,"cursor":"WyJyMSIsIkEiLCJyaWdodCIsMSwwXQ","entries":[],"scope":{"device":"right","generation":1,"project":"A","relay_id":"r1"},"v":1}
```

| Field | Meaning |
| --- | --- |
| `scope` | Permanent relay identity, project, receiving device and paging generation. Validate against the registered destination. |
| `after` | Last contiguous position requested, initially zero. The first entry has position `after + 1`. |
| `entries` | Ordered delivery records. Each has exactly `position`, `delivery_id`, `event_id`, `kind` and `payload`. The kind is `message` or `receipt`. |
| `cursor` | Continuation after the last returned position, or after the unchanged starting position for an empty page. |

An event has its own permanent ID. Identify each delivery by relay, project, destination device and delivery ID. The same delivery ID text can appear on another device. A generation change invalidates the cursor and preserves the delivery and event identities. A receipt is a new event whose payload names the original in `event`. An answer carries the original in `parent`. Keep these references distinct from the generated IDs in each local database. Use the permanent relay, project and event tuple for replay across a generation change.

For deterministic vectors, encode the canonical array `[relay_id,project,device,generation,last_position]` in URL-safe base64 without padding. Treat the cursor as opaque. This encoding supplies no proof of authorization or integrity. Refuse a different scope or an old generation. A cursor indicates what was returned, never what was committed. Confirm only a contiguous, durably applied prefix in that scope. If positions 1 and 2 arrived but only 1 committed, confirm 1 and resume there. Never acknowledge 2 first.

**Validate before applying.** Start with the received bytes. Enforce the full page byte limit and reject duplicate fields, alternate encodings and noncanonical JSON before any local effect. Check the version, exact fields, requested scope, starting position and count. Verify contiguous positions, unique delivery and event identities, every payload, the assigned destination and the final cursor. Compare each entry with its authorized original. A bad receipt at the end of a mixed page invalidates the entire page, including a valid first message.

A valid batch can still stop during apply. Recheck authority and local parent mappings before each effect and confirm only the committed prefix.

### Confirmation and errors

A cumulative confirmation has exactly `v`, `scope` and `through`. The scope matches the page. A valid example follows.

```json
{"scope":{"device":"right","generation":1,"project":"A","relay_id":"r1"},"through":1,"v":1}
```

Decode the complete canonical UTF-8 confirmation before changing state. Reject duplicate or extra fields, alternate encodings and out-of-range values. Check field bounds, then active authority, then scope. Deny a revoked actor. Reject a stale generation or different relay, project or device. A valid repeated watermark at or below the confirmed position is a replay. An overlapping confirmation advances only the new contiguous suffix, never beyond what was issued and durably applied. Reject gaps. An empty page requires no confirmation. After a lost response, retry the same confirmation. Neither a cursor nor a client-supplied position can authorize an advance.

Return only a fixed response such as `{"error":"forbidden","v":1}`. The error is one of `forbidden`, `stale`, `gap`, `conflict`, `invalid` or `reconcile`. Do not include message bodies, names, IDs, internal route reasons or clues about foreign records. Distinguish unknown and ambiguous destinations only inside the trusted checks. Return the same denial for unauthorized access regardless of record existence.

### Local SQLite relay

The local Python relay opens a dedicated private store with `Relay(path, relay_id=..., routes=..., credentials=...)`. The host supplies the routes and a mapping from `(project, device)` to the SHA-256 digest of each independently generated, 32-byte disposable credential. `relay.authenticate(project=..., device=..., credential=...)` returns a session bound to the registered actor for that exact device and project. A credential for an unregistered or ambiguous device is unusable. Closing the relay invalidates its sessions. The host supplies the current trusted configuration when it reopens.

The session submits canonical envelopes and receipts, pulls canonical pages and confirms a contiguous prefix. `session.apply(scope=..., position=...)` selects one issued position on that session's current stream. The relay uses its exact saved envelope and assignment to write a local inbox entry, application proof and position in one transaction. Repeating an intact application returns `replay`. Confirmation and linked returns recheck the application. No caller-supplied payload or claim can create that proof.

A new linked ANSWER, seen, ACK or DONE requires the exact parent to be durably applied by the addressed recipient. The parent can still be unconfirmed. An authorized parent that has yet to be applied returns `gap` without changes. Contradictory saved evidence returns `reconcile`, and an unauthorized assignment returns `forbidden`. The proof covers application to this local SQLite inbox. A separate external inbox, transport and remote authentication are future integrations.

The relay samples the host's UTC clock for submissions and confirmations. The retention window remains inclusive through 30 days after the last first confirmation. Clock rollback behind the relevant saved history requires reconciliation. An observed retirement remains recorded across reopen and cannot be undone by changing the clock.

Use an absolute local path in an owner-controlled directory. The relay opens a WAL-mode database on native Linux ext-family storage or a fixed Windows NTFS volume. Linux requires a 0700 store directory, 0600 database and sidecars, and trusted ancestors that other accounts cannot replace. On NTFS, the store directory and files require owner-only access, including inherited protection for sidecars. The relay pins the directory chain with native handles until SQLite closes so a writable temporary ancestor cannot be renamed or substituted during use. It refuses reparse points, unsafe files and paths that cannot be pinned. An existing unsupported or older draft store requires reconciliation before reuse. The host account, system clock and operator-supplied configuration are trusted. A writer with the host's filesystem rights or a coherent rollback of all stored evidence is outside the relay's integrity checks.

## Proposed limits and boundary cases

| Limit | Inclusive rule | Why this boundary |
| --- | --- | --- |
| One envelope | 1,048,576 bytes including metadata and base64 | Bounds a single item while leaving room for substantial text. A larger body needs a separate design. |
| Requested page count | Default 50, integer 1 through 200 | Matches the existing local inbox count range. JSON strings, fractions and booleans are invalid even when they resemble integers. The default applies only when the count is omitted. Explicit null and empty values are invalid. |
| One page | 4,194,304 bytes including all framing | Caps the encoded batch independently of the count. The local CLI pages metadata only. This proposed ceiling applies to full fixture envelopes. |
| Duplicate recognition | While any delivery is pending, then through 2,592,000 seconds after the last delivery confirmation | Covers a 30-day replay window without expiring work during disconnection. Retaining retired identities requires additional storage. |

**Null in the count vectors.** In the version 1 fixture, the `boundaries.counts` pair `[null,50]` is only a marker that tells the test harness to omit the count. It does not make null a valid count in a request.

**Measure the encoded bytes.** For a body of *n* bytes, base64 takes `4 × ceil(n / 3)` bytes. The sample TASK with an empty base64 field has 170 bytes of metadata and JSON framing. With those fields unchanged, at most 786,303 source bytes fit. The empty field is for arithmetic only. Vary a legal metadata field by one ASCII byte to hit an exact ceiling and the first rejected byte, since base64 grows in steps of four.

**Return a safe prefix.** Measure the complete canonical page, including scope, delivery and event IDs, positions, receipt or message payloads, the candidate cursor and every JSON delimiter. Include no trailing newline. Recompute the cursor for the last included entry, even when adding a digit changes its size. Four maximum-size envelopes exhaust the page budget before framing. Stop before the first entry that would exceed either bound. Start the next page with that entry, even if a smaller successor could fit. If even the empty frame or the first entry alone cannot fit, report an error. Returning an empty page in that case would strand pending work. Reject an invalid first entry. Check a page of exactly 4,194,304 bytes and a candidate one byte larger. A single legal envelope always fits. Even allowing twice the byte length for quote and backslash escaping, the four 128-byte IDs in the scope and entry use at most 1,024 bytes together. The 64-byte project label, 1,024-byte cursor, numbers and fixed JSON syntax keep that single entry’s framing below 4,096 bytes.

**Retire keys without forgetting them.** At admission, bind the project, sender and request key to the original event ID and a snapshot of its canonical bytes. Keep that binding across restarts. A different example name or a lost acceptance response must never create another delivery. Compare all immutable fields, including audience order and exact body bytes. While pending or in the replay window, an identical request returns its original identity. Changed content under the same key conflicts. The final confirmation time is fixed once. Neither retries nor repeated confirmations extend it.

If the current clock is uncertain or precedes the recorded final confirmation, pause for reconciliation. Never use a negative elapsed time to reopen the replay window. Apply the same rule to a restored snapshot with uncertain time or negative age.

For final confirmation at UTC second `T`, identical retries at `T + 2,591,999` and `T + 2,592,000` replay. At `T + 2,592,001`, even an identical retry returns `stale`. Never treat a retired key as a new send. Retain a permanent, project-scoped record of retired request identities after the full response expires. Keep that record, pending requests, reply mappings and in-window results in the backup and recovery policy. Restore the intervening records before accepting retries. If history is incomplete or a backup is outside the supported window, suspend automatic replay for the affected scope until reconciled. The restore vectors use the snapshot age in seconds, whether intervening history is complete, and whether state rolled back. With complete history inside the window, resume normally or replay the pending prefix after rollback. In either case, check the original identity and immutable envelope before applying any item again. A1 models these decisions with a fixed clock. Storage and recovery mechanisms belong to later work.

## Recovery rules for future clients

An intact store has a stable profile, store identity and history. Check all three before polling or applying. An empty inbox alone cannot establish that the expected store exists. These rules describe required outcomes. The examples simulate selected cases in memory.

| Interruption | Resume rule |
| --- | --- |
| Sender lost the acceptance response | Keep the original outbox request and key. Recover its assigned event before materializing the sender’s local copy. Never issue a replacement request. |
| Incoming message before local insertion | Record inbound intent, direction, identity and immutable content first. Derive a stable local request key from the permanent relay, project and event tuple. |
| Local post committed before mapping | Replay the same keyed post against the intact store. Recover its original ID, commit the mapping and record any notification intent separately. A notification retry must never insert again. |
| Receipt observed before mapping | Hold it durably or retain the observation position until the original is mapped. Record inbound receipt intent before applying it. Polling must recognize that intent even after a crash and must never export an imported receipt or post. |
| Relay restored, local history intact | Reject old cursors. Compare pending events to the retained mappings, reuse the original IDs and confirm again in the new generation. |
| Client or both sides restored | Verify the original core rows, keys, mapping and history. A keyed retry cannot reproduce a lost local ID in a replacement store. Pause for an explicit disposition of lost or changed identities. |

Automatic recovery requires a snapshot at most 30 days old, intact originals and continuous independent coverage from that snapshot through the latest assignments, revocations and confirmations. A snapshot alone cannot prove a key was never used. Missing records, uncertain time or incomplete authority history require reconciliation even within 30 days. Preserve the original final-confirmation time through restore and credential rotation. Keep reply and receipt references while dependencies exist. Never evict pending or retired identities to admit new work under storage pressure. Pause admission if capacity is exhausted.

### Check the whole destination queue before appending

Before accepting a new message, reply or receipt, check all its destinations before the first write. Each existing queue entry must match one retained assignment for that event, recipient and original position. Every retained assignment for the destination must appear exactly once in that slot. Check the saved position against the full queue length, even after rollback. A new inbox can start empty. A missing or empty queue with a retained predecessor requires reconciliation.

For example, after confirming item 1 and restoring the saved position to zero, append the next item at position 2 only if item 1 is still in place. If any destination fails, return `reconcile` without recording the request, event, sender copy, receipt identity or any assignment or queue change. This includes a failure at the last destination. Leave unrelated streams alone. A replay does not append another item.

### Check restored deliveries before confirming

For each delivery under review, check every assigned recipient’s queue, including recipients who have already confirmed. The queue must be a list containing that event exactly once. A saved position must be an integer from zero through the queue length. Reject booleans. A recipient with no assignments can have an empty inbox. A missing queue for an assigned event requires reconciliation, even when another recipient has already confirmed it.

For example, if one recipient has confirmed a task and the other still has it queued, the task can remain pending. A restored position of zero can coexist with retained confirmation times. Check each event against its originally assigned place in the queue. If the first entry disappears, the second cannot become the first after rollback. Hold affected deliveries and their successors without changing state. Keep incoming receipts from being exported while their delivery evidence is incomplete.

Before treating a delivery as a replay, check its own local ID, destination store, SHA-256 digest of the canonical payload and parent link against the original assignment and retained evidence. A task without a parent needs an explicit null link. For an answer or receipt, also verify the referenced original independently. A missing or damaged mapping contradicts any surviving proof that the item was applied. Pause for reconciliation without inserting a replacement.

An incoming receipt can have one recorded intent and no effect if the first application stopped before commit. Resume that operation once. A completed receipt must have exactly one inbound intent, one matching local record and one effect on the correct original. Missing, duplicate or contradictory evidence after completion requires reconciliation. Never export an incoming receipt back to its sender.

Before applying the next delivery, check every item through the saved position. Before accepting a new or repeated confirmation, check every item through the requested position, even without redelivery. Check both the local records and the confirmation history. A saved position alone proves neither. If item 2 is damaged, refuse the entire confirmation through 2 without changing any record, position or time. A separate confirmation through an intact item 1 can succeed. Keep item 2 and its successors on hold.

Each already confirmed delivery needs a time for its assigned recipient. Accept only nonnegative integer times for actual recipients. A fully confirmed message needs a final time equal to the latest recipient time. A partially confirmed message and a DONE receipt have no message final time. Missing or contradictory evidence requires reconciliation. Applying a successor checks these records without consulting a clock. A confirmation also requires a known time at least as late as every retained time in the requested range.

For multiple recipients, the retry window starts when the last recipient first confirms delivery. Restoring a saved position or starting a new generation cannot reset that time. For example, after final confirmation at UTC second 10, reconfirming at 20 keeps the cutoff at 2,592,010. At 2,592,011 the request is stale. An unknown time or a reading earlier than the retained confirmation requires reconciliation before changing any record.

## Review the simulated transitions

| Event | Required observation |
| --- | --- |
| Disconnect with two ordered messages | Both stay pending in their original order. Local-only work stays local. |
| Commit the first item, then lose confirmation | The original mapping survives the simulated restart. A retry reuses it. |
| Replay the first and receive the next | One logical effect per item. A confirmation cannot jump over a missing predecessor. |
| Return an answer and receipts | The parent resolves to the corresponding local original. A duplicate receipt cannot close a different recipient’s work. |
| Reverse the direction with a direct QUESTION | Apply the same parent and audience rules. |
| Reject a malformed, unauthorized, conflicting or stale request | Preserve the last safe position and all earlier accepted work. Require reconciliation for stale identity or missing history. |

## Version 2 · Seats, sessions and handover

`tests/deployment/fixtures/v2.json` sits beside the version 1 fixture. The vectors cover two actors on one device who each receive only their own deliveries, a sender label the authenticated seat is not registered for, a label registered to receive on two seats, a revoked seat beside a live sibling, a revoked device, a label whose only receiving seat is revoked or on a revoked device, a repeated recipient, the same labels in another project, and a cursor or confirmation presented by another seat. They also cover session issue and reuse, an ended or revoked session, ACK binding, and a later session after an owner reassignment. A request that carries a session key, including a null value, is refused. A new ID is issued only for a live seat on a live device in that project. A session of another seat, a session of another project, and a live session whose seat or device has since been revoked are refused. DONE with no ACK on record is refused. After reassignment the previous holder's DONE is refused, and only the named session of the same actor and seat can finish the work. The fixture's session IDs are readable placeholders, and a real relay issues unpredictable IDs. A handover body round-trips. A branch name has no length limit of its own and is bounded by the envelope. The single name @ is refused, the one place this check is stricter than git check-ref-format --branch, because that command treats @ as shorthand for HEAD. A name that contains `@{`, such as `@{-1}`, is refused too: git reads that form as a reference to another branch or an earlier position, never as a branch name. The summary is message text: nonempty UTF-8 that is not whitespace alone, newlines allowed, no NUL and no surrogates, bounded by the 1,048,576-byte envelope budget rather than the 128-byte ID limit. A well-formed handover whose commit is not on the named branch is reconcile. An uncommitted flag is shown before anything else, and the body carries no changes. Case V2 compares these observations with the fixture and fails when they differ.

Run case V2 from the repository root.

### Windows PowerShell

```powershell
python -B -m tests.deployment.scenario V2
```

### Debian

```bash
python3 -B -m tests.deployment.scenario V2
```

V2 is still offline. It proves nothing about network delivery or authentication.

## Decisions before implementation

- **Local transport.** The 1 MiB wire ceiling is independent of OS command-line limits. The Debian adapter also caps TASK, QUESTION and ANSWER bodies at 3,000 bytes and normalizes body files, as [Body bytes through local tools](#body-bytes-through-local-tools) describes. Use the core's byte-preserving file input and raw fetch for the entire fixture range. Keep remote-sized composition and retrieval out of the adapter until its compatibility is resolved. Before exchange, verify the wire version, core schema, local adapter capabilities and sync-state version. Refuse incompatible peers before consuming work. Local-only use must remain available.
- **Device and cursor checks.** Define how certificates map to authorized actors and how to verify cursor integrity before accepting traffic. Fixture registration and base64 encoding cannot perform these jobs. The decided mapping is one device certificate, one key per paired seat, and a registration per seat that lists its actor labels. A cursor is then scoped to the project, seat and server generation. The exact certificate fields and the cursor integrity check are still open.
- **Handover envelope.** A handover between computers is an ordinary task whose body carries the repository identifier, branch, pushed commit and an uncommitted flag. It needs no new wire field or operation. The version 2 vectors fix that body's encoding. No client reads it until the review accepts the fixture.
- **Recovery.** Define the durable storage, backup coverage and capacity for retired keys. If restoring a snapshot would lose later confirmations or retired identities, keep replay paused until the missing state is reconciled. A rollback must not move the final confirmation forward or reopen an expired retry window.

## Independent review before integration

The G0 review requires five independent reviewers to accept the same commit, tree, fixture digest and expected results. Run the offline examples and independent tests on disposable Windows and native Debian 13 installations. Record commit, tree, interpreter, commands, exit codes, skipped cases and redacted results. Review the byte representation, replay ordering, clean setup, both directions, per-recipient completion, project isolation and denied routes. Resolve disagreements and rerun affected cases against the same candidate. Missing checks or skipped platforms stay open.

The [G0 review packet](g0-review-packet.md) names the candidate, the checks for each reviewer and the pass criteria. It also lists what this section leaves undefined.

This gate precedes relay and sync development. Later integration tests must repeat the scenario with real delivery and recovery. No part of this fixture enables pairing, changes the installed CLI or authorizes a deployment.
