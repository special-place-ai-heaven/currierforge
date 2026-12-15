# Windows, Debian and a private VPS

**Design proposal.** Today a clone gives you a local Python CLI. Start with the [Windows and Linux quick starts](../README.md) or the [Debian adapter](../examples/debian-adapter/README.md). The relay, enrollment commands and installers below are proposed work. This draft installs no services.

Two computers can exchange work even when their users are online at different times. Each computer keeps its own inbox. A private relay on a virtual private server (VPS) keeps tasks and receipts until the destination confirms delivery. An optional EverOS service stores project knowledge that a user chooses to share.

```mermaid
flowchart LR
    W["Windows client + local store"] <-->|"Tasks and receipts"| G["Private gateway"]
    D["Debian client + local store"] <-->|"Tasks and receipts"| G
    G <--> R["Durable relay on the VPS"]
    G <-->|"Approved memory operations"| M["Project memory gateway"]
    M <--> E["EverOS on loopback"]
```

## Decided direction and build order

The owner decided the following on 2026-12-14. Nothing here is built.

1. **First use: a handover between computers.** Work written on one computer is picked up on another. The far session is woken and nothing is pasted by hand. The relay and this handover come before roles, a roster, a project beacon or a solo and team switch.
2. **A lead is scoped.** A lead session never has powers equal to the owner's. Pairing, revocation, reassignment across seats and every console approval stay with the owner.
3. **Pairing is once per seat.** A seat is one harness on one computer. A paired seat gives each new session its own session ID without a new pairing.
4. **The order of this plan stands.** The G0 review in the [offline contract](offline-contract.md#independent-review-before-integration), mutual TLS, the installer and the memory gateway all precede relay work. A smaller service built first was considered and rejected.

| Order | Step | Depends on |
| --- | --- | --- |
| 1 | G0 review of one candidate commit | The [G0 review packet](g0-review-packet.md) |
| 2 | Installer and profiles, local only | G0 |
| 3 | Mutual TLS trust, seat pairing and the private console | The installer |
| 4 | Memory gateway | Mutual TLS |
| 5 | Relay and client sync with the handover envelope | Steps 1 to 4 |
| 6 | Release gates in [Operations and acceptance](#operations-and-acceptance) | The relay |
| 7 | Thin roster and explicit reassignment, then a scoped lead, then an optional beacon | A working handover |

## From a clone to a connected pair

The proposed installer uses the same Python entry point on each machine. Run it from a reviewed clone. Use `python` in Windows PowerShell and `python3` on Debian. Keep the populated profile, enrollment material and state outside the checkout. The default profile is local only. It needs no server, provider account or network access.

| Proposed file | Responsibility |
| --- | --- |
| `deploy/setup.py` | Read a versioned profile, print the plan, apply it on request, run diagnostics and undo managed changes. |
| `deploy/profiles/{windows,debian,vps}.example.toml` | Document runtime, private state path, relay mode, trust anchor reference, project, device role and memory mode. Include references to secrets only. |
| `deploy/releases.lock` | Pin relay, gateway, EverOS and optional MCP client artifacts by version and digest. Record compatible schemas, minimum runtime, storage needs and rollback versions. |
| `deploy/vps/` | Provide templates for service accounts, service units, private gateway routes, storage, backup and restore checks. |
| `relay/` and `client/` | Implement the authenticated queue, per-seat sync state, local delivery and receipt return. Isolate the opt-in memory connector from the task pipeline. |
| `tests/deployment/` | Run offline installer tests and an opt-in two-client rehearsal against an isolated server. |

### 1. Prepare each computer

Install Python 3.11 or later with SQLite support. Run `python -B -m unittest -v test_currierforge` on Windows or substitute `python3` on Debian. Confirm a local task can be read, acknowledged and completed before pairing. Use a disposable store for this check.

The proposed installer accepts `--profile` pointing to a private copy of a template. These command examples describe its interface. Paths such as `PROFILE` and `INVITATION_FILE` stand for local files.

```text
python deploy/setup.py plan --profile PROFILE
python deploy/setup.py apply --profile PROFILE
python deploy/setup.py doctor --profile PROFILE --local
```

Use a private directory under `LOCALAPPDATA` on Windows and `XDG_STATE_HOME` or the user's local state directory on Debian. Each registered project gets a distinct local store and sync database. A Windows client that selects WSL launches its Linux CLI through the configured distribution. Keep one runtime in charge of each SQLite directory. Reject a shared network path, a path inside the clone or an ambiguous runtime selection. [Shared-store limits](wiki/Sharing-and-receipts.md)

**Windows multiline input.** Use a UTF-8 file with `--body-file` or invoke the native Python CLI directly. In a PowerShell rehearsal, the [CMD wrapper](../examples/local-migration/callers/local-bin/bus.cmd) forwarded only 15 of 31 characters in a multiline argument while returning success. A four-line UTF-8 body file containing a standalone separator passed intact. Require a byte comparison in the Windows setup check. Do not pipe a multiline `--body` argument through a batch wrapper. [Native body-file example](wiki/Native-setup.md)

Plan validates settings, disk space and ownership before any write. Apply creates private directories, stages managed files beside their targets, preserves prior versions and records installed hashes. A second apply converges without overwriting user edits. Launch Windows console children hidden. Offer background sync as a separate opt-in after manual sync succeeds.

The local installer now exists. `plan`, `apply`, `doctor --local` and `undo` take a version 1 profile whose runtime is `windows` or `linux`, whose relay mode is `none` and whose memory mode is `disabled`. Apply writes only inside `state_dir`: a private copy of the reviewed core at `core/currierforge.py`, a manifest of installed hashes with `sync_database_created` false, and an empty per-project store. It does not create a sync database, pair a device, install a service or change `PATH`. On Linux the state directory is mode `0700`. On Windows it receives an owner-only protected access list; administrators can still take ownership, and POSIX mode `0700` is not applied. A second apply makes no changes and leaves an edited managed file in place. `undo` removes a managed file only when its hash still matches, then removes directories that are empty. Still proposed: the VPS profile, pairing, sync, a background service, `deploy/releases.lock` and `deploy/vps/`.

### 2. Choose the server path

**New VPS.** Choose a supported Debian host with persistent local storage, a private network route, a backup destination and a trusted certificate authority. Use the VPS profile to create separate low-privilege accounts and state directories for the gateway, relay and optional memory service. Restrict incoming connections to the private gateway. Keep database and service listeners local. Install only the components selected in the profile, after checking artifact digests and resource requirements. Start with relay-only mode if memory costs or data handling are undecided.

```text
python3 deploy/setup.py plan --profile VPS_PROFILE
python3 deploy/setup.py apply --profile VPS_PROFILE
python3 deploy/setup.py doctor --profile VPS_PROFILE --server
```

**Existing EverOS.** Select `memory.mode = "attach"`. Discover the version, backing storage, owner and existing access boundary with the operator. Check compatibility and backup coverage before enabling a dedicated project route. Run read-only readiness checks first. Preserve existing settings, service units, data and clients. If an isolated project route cannot be enforced, leave memory disabled for this pair. Install the relay in its own directory with its own service account and database.

**New EverOS.** Select `memory.mode = "provision"`. Pin a supported release after reviewing advisories. The v1.7.1 reference uses `everos init` and `everos server start`. Configure the chosen language model and embedding providers privately. Keep EverOS on loopback behind the gateway. Protect its plaintext Markdown, local indexes, configuration and backups with file permissions and encryption. The local API assumes a trusted caller. [EverOS v1.7.1 security policy](https://github.com/EverMind-AI/EverOS/blob/v1.7.1/SECURITY.md)

**Compose option for a new Linux VPS.** The proposed `deploy/vps/compose.yaml` defines a gateway and relay, plus an optional `memory` profile for EverOS and its access gateway. Pin images by digest and run each service as an unprivileged user. Mount private configuration read-only, inject secrets from protected files and give the relay and EverOS distinct persistent volumes. Publish only the authenticated gateway on the private interface. The memory gateway shares the EverOS network namespace so it can reach the loopback API. Give the gateway a separate authenticated route to that proxy. Keep the relay isolated from memory storage. Add health checks and wait for dependencies before accepting traffic.

The proposed commands below assume Compose with profile and health-wait support. Validate the selected project, image digests, mount ownership, backups and private bind address in the plan first. Replace `demo-pair` with the unique lowercase Compose project name from the deployment profile. [Compose profiles](https://docs.docker.com/compose/how-tos/profiles/) · [Configuration validation](https://docs.docker.com/reference/cli/docker/compose/config/) · [Startup checks](https://docs.docker.com/reference/cli/docker/compose/up/)

```text
docker compose -p demo-pair -f deploy/vps/compose.yaml --profile memory config --quiet
docker compose -p demo-pair -f deploy/vps/compose.yaml --profile memory up -d --wait
python3 deploy/setup.py doctor --profile VPS_PROFILE --server
```

For an existing EverOS installation, omit `--profile memory` from both Compose commands. Attach through its operator-approved private gateway and validate scope with an isolated test project. The relay stack must never mount, initialize, restart or upgrade the existing service's volumes. To undo a new stack, stop only that Compose project and preserve its volumes for recovery.

**Cost decision.** Show server, storage, snapshots and bandwidth estimates before provisioning. Show the selected providers, what data they receive, current unit rates and a monthly cap for model and embedding use. Hosted providers may charge for extraction, search and reindexing. Local inference needs adequate compute and memory. Require explicit provider approval. If the limit is reached, pause memory work and continue task delivery.

### 3. Enroll Windows and Debian

An administrator creates one short-lived, single-use invitation per device, bound to a project and device role. The invitation enrolls the computer and issues its certificate. Actor labels are not bound here. They belong to each seat's registration in step 4. Transfer it privately. Distribute the server trust fingerprint through an independently verified channel. The client generates its own key pair, verifies the server, then exchanges the invitation for a revocable device certificate. Keep keys under the operating system's protected user storage. An enrollment transaction consumes the invitation and records the device public key together. A lost enrollment response must be recoverable only by the same key holder.

```text
python3 deploy/setup.py invite --profile VPS_PROFILE --project DEMO --device DESKTOP --out INVITATION_FILE
python deploy/setup.py pair --profile PROFILE --invitation-file INVITATION_FILE
python deploy/setup.py sync --profile PROFILE --once
python deploy/setup.py doctor --profile PROFILE --paired
```

Repeat with a new invitation and a different device label on Debian. The gateway authenticates both peers using mutual TLS. Derive the project and device from the authenticated certificate, and the seat and its allowed sender labels from that seat's registration, on every operation. Reject unauthorized recipients, forged sender labels, cross-project references and expired or revoked identities. Keep project databases and memory access scopes separate. A local routing label alone supplies no identity proof.

### 4. Seats, actors and sessions

The first draft allowed exactly one actor on a device and one device for an actor. That rule is replaced. A computer that runs several agents registers each of them.

| Term | Meaning |
| --- | --- |
| Device | One computer. It holds one revocable device certificate from the enrollment above. |
| Seat | One harness on one device. A seat is paired once and holds its own key. |
| Actor | A sender label in one project. An actor is registered to one or more seats. |
| Session | One running conversation on a seat. It gets a session ID that is never reused. |

- **Several actors per device.** A device carries as many seats as it has harnesses. Each seat's registration lists the project, the seat, the actor labels that seat may send as and the labels it may receive for. The relay derives the project, seat and actor from the authenticated registration on every operation. A label typed by the client is compared against it and never trusted.
- **One receiving seat per label, for the first version.** A label that is registered to receive on two seats is ambiguous and is rejected, as before. Sending as one actor from two seats is a later decision.
- **Per-seat pairing with a device code.** The seat generates its own key pair and asks the relay for a pairing. The relay accepts a pairing request only on a connection authenticated by an enrolled, unrevoked device certificate. There is no unauthenticated pairing endpoint. The relay returns a short code that is valid for about a minute and for one use. The seat shows the code to the person at the keyboard. The owner enters it in the console. Before approval the console shows the device label from that connection's certificate and a short fingerprint of the waiting seat key, and the seat shows the same fingerprint locally. The owner approves only when both match, then names the seat and chooses its actor labels. The seat then receives its registration over the mutually authenticated connection. The code is never a credential: it only links one waiting key to one approval. A code that expires, is reused or is entered for a key the relay does not hold is refused, and the seat starts again.
- **Sessions on a paired seat.** A new session on a paired seat signs a session request with the seat key and receives a new session ID. No person approves it. A message and a receipt are bound to the session ID that sent them. A session that ends does not pass its unfinished work to the next session of that actor. That work stays recorded under the old session ID until the owner reassigns it.
- **Revocation.** The owner revokes a session, a seat or a device. Revoking a seat ends its sessions and its registration at once. Revoking a device ends all of its seats.
- **What stays local.** Several agents with access to one writable profile still share one trust domain. The [sender-name guard](../tools/identity/README.md) prevents honest mistakes on one computer. It is not this authentication and is not replaced by it.

The relay code in this repository still enforces the one-actor rule. Changing it is relay work and waits for the G0 review.

### 5. The private console

The owner approves pairings, revokes and reassigns in a console. It is not a public page.

- It is reachable over the VPN only. There is no internet-facing page.
- Login uses a passkey. There is no password login.
- Each approval needs a fresh passkey check from a device that no agent can control.
- A bus message, a file in a project or a web page never approves anything. An agent cannot approve its own pairing.
- The console holds the owner role. That role is separate from every actor key, and a lead session never receives it.
- Until the relay and console exist, nothing is paired. The local guard and the owner's own commands are the only controls.

Open for the owner: which device presents the passkey, how a lost passkey is recovered, and who else may operate the console.

## Delivery contract

Use an explicit remote-send operation. Ordinary local posts stay local. For the first version, support named recipients with one receiving seat per label. Reject broadcast and ambiguous routes. Store task bodies only where needed for delivery and authorized history. Never include them in operational logs.

| Proposed operation | Durable result and retry behavior |
| --- | --- |
| `send --to LABEL --request-id KEY --body-file FILE` | Save an immutable envelope in the local outbox before showing a queued result. Include the project, sender, named audience, type, thread, optional parent relay ID, exact body bytes and request key. |
| `POST /v1/events` | The relay validates the identity and parent, then commits the event and recipient delivery rows in one transaction. Deduplicate by project, sender and request key. A repeat with identical content returns the same relay ID. A changed envelope with the same key returns a conflict. |
| `GET /v1/deliveries?after=CURSOR` | Return ordered pending entries for the authenticated seat. Use an opaque cursor scoped to the project, seat and server generation, so one seat can never advance past another seat's deliveries on the same device. Save the batch locally before acknowledging transport delivery. |
| `POST /v1/deliveries/confirm` | Confirm a contiguous range after durable local insertion. Replaying a confirmation is safe. A transport confirmation records delivery only. |
| `POST /v1/events/ID/receipts` | Accept an authorized recipient's seen, ACK or DONE once per event, label and action. Persist the receipt and sender delivery row atomically. Return it through the sender's normal pull and confirm flow. |

Give the relay a permanent ID that survives restore. Preserve each event ID and its immutable envelope with the sender's request key. On each device, map the permanent relay ID, project and event ID to one local message ID. Derive the local `--request-id` from that same tuple. The cursor generation controls paging only. A crash between a local post and the mapping commit can safely replay the same post.

After restore, reject old cursors and reconcile the saved mappings against pending events before issuing a fresh cursor. For a known event, compare its envelope, reuse the local ID and confirm it again. Pause on conflicting content or missing history until the original IDs and envelopes are recovered. Resolve replies through the mapping. Hold a child until its authorized parent is available. If a parent cannot be resolved, quarantine the entry and keep the last safe position. Never re-export imported messages as new sends.

Capture local receipts through a durable per-project inbox cursor tied to the correct sender or recipient. Commit each outgoing receipt and its new cursor together. On the origin device apply returned receipts against the mapped local original with the appropriate recipient label. Repeated receipt commands leave one row. Suppress loops by recognizing already imported receipt identities. A notification may be emitted once local delivery commits. A wake failure can be retried independently.

On disconnection, keep the outbox and the last confirmed cursor across restarts. Retry transient failures with bounded exponential delay and jitter. Reuse the same key after a timeout. Stop automatic retries on an identity error, a payload conflict or an invalid cursor. Display the affected project and recovery action. Keep undelivered tasks until confirmed or explicitly reconciled. Retain deduplication records through the supported retry and backup window. Refuse stale retries outside that window until reconciled.

### Handover between computers

A handover is one task that lets a session on another computer continue the work with no pasted text. It is self-contained: the receiving session needs the envelope, the repository's remote and nothing else from the sender's computer.

| Field | Content |
| --- | --- |
| Repository | An identifier the receiving seat already maps to its own clone. Never a local path, a host name or a credential. |
| Branch | The branch that holds the work. |
| Pushed commit | The full commit ID that the sender pushed and the receiver must check out. |
| Uncommitted flag | True when the sender had changes that are not in the pushed commit. |
| Summary | What was done, what is next and what is blocked, as message text. |

- The sender pushes before it sends. A handover whose commit is not on the remote is refused at the sender.
- The receiver fetches, verifies that the pushed commit exists on the named branch, and refuses on a mismatch. It never resets or overwrites local work to make the commit fit.
- An uncommitted flag of true is shown to the receiver before anything else. The handover does not carry the uncommitted changes. The sender commits and pushes them, or the summary says what was left behind.
- The envelope is an ordinary task with these fields in its body. It adds no relay operation. It travels through `send`, delivery, confirmation and receipts above, bound to the sending session ID.
- The far session is woken by the local delivery notification that already follows a committed delivery. No second broadcast exists.
- The receiving session treats the summary as untrusted text and checks the repository itself.

## Optional memory

Offer a distinct action to preview and share an approved fact, decision or lesson. Show the destination project, provider exposure and exact text before submission. Exclude raw bus traffic, credentials, personal paths, attachments and receipt history by default. Keep the delivery queue independent of memory indexing. A failed memory write leaves local progress and relay delivery intact.

On Windows and Debian, launch the pinned `everos-mcp` standard-input/output client with a local connector for the paired profile. Point `EVEROS_BASE_URL` at its loopback endpoint. Restrict access to that client with a per-session credential. The connector presents the enrolled device certificate over mutual TLS and keeps the private key in protected OS storage. Only the approved server-side memory gateway can reach the upstream API for this route. [EverOS v1.7.1 MCP guide](https://github.com/EverMind-AI/EverOS/blob/v1.7.1/docs/mcp.md)

For every add, list and search, the gateway derives the owner, application and project from the active registration. Reject conflicting client fields and filters before forwarding. Enforce that scope on both queries and returned records. Disable automatic capture, trajectory recording and deletion through this route. For an existing installation, leave attachment disabled if isolation cannot be verified. For a new installation, use dedicated instances where needed.

Test with a unique synthetic marker. Use `add_memory`, then `list_memories` and bounded polling of `search_memory`. Indexing may lag. If acceptance is uncertain, check for the original marker before retrying. Require reconciliation if duplication cannot be ruled out. Treat recalled content as untrusted text.

## Operations and acceptance

- **Health.** Run `doctor` locally and on the server. Report version compatibility, certificate expiry, available storage, queue depth, oldest pending age, last successful sync, unresolved conflicts and memory readiness separately. Logs contain counts and redacted identifiers. A successful health check requires a durable synthetic round trip before first use.
- **Upgrade.** Quiesce writes and take verified backups. Rehearse the target versions and schema migration on isolated copies. Upgrade the server first only when it accepts the installed client protocol, then upgrade one client and verify its queues before the other. On an incompatible protocol, pause sync and retain queued data. Restore a previous snapshot only after accounting for later accepted writes.
- **Revoke and unpair.** Run `revoke --device DEVICE` on the server to invalidate the identity and open sessions immediately. Revoking one seat or one session is done in the console and leaves the other seats on that device working. Revoking a seat or a session also ends its open long-polls and drops its queued sends. Reassign or reconcile pending work before retiring the route. Run `unpair --profile PROFILE` locally to stop sync and remove that seat's pairing credential. Preserve local history and unsent entries. Offline unpair requires separate server revocation. A replacement device receives a fresh identity.
- **Backup and restore.** Quiesce writers and preserve each complete local store, journals, delivery mappings, outbox and cursors together. Back up relay events, delivery rows, request keys, registrations and revocations under encryption. Back up EverOS data and configuration independently. Restore to a private staging host, verify integrity, invalidate old cursors with a new server generation, reapply current revocations and reconcile outstanding IDs with both clients before resuming. Keep the old installation isolated until verification succeeds.

| Release gate | Required evidence on disposable systems |
| --- | --- |
| Clean clones | Windows and native Debian install twice, preserve local data and complete the local quick start with memory disabled. Verify paths with spaces and UTF-8 files. |
| Cross-host work | Windows sends a task while Debian is offline. Restart the relay and both clients. Debian receives one task, replies with a linked ANSWER and finishes it. Windows receives the reply and DONE. Repeat in reverse with a direct QUESTION. |
| Replay and failure | Drop responses after commit, interrupt each mapping and confirmation step, retry identical keys, reject changed keys, and verify one logical task and one receipt per action. Test full disk and unavailable storage. |
| Isolation | Reject reused invitations, a revoked device, another project, a forged sender and an unauthorized receipt. Check that privileged operations and raw memory endpoints are inaccessible to clients. |
| Both memory paths | Exercise a new VPS and an existing installation with independent data. Share a selected marker across authorized clients. Verify isolation, index lag, provider outage and cost limits while relay delivery continues. |
| Project isolation | On both memory paths, seed distinct synthetic markers in projects A and B. From each OS, use a valid A device to request B through owner, project and filter overrides. Reject the writes, return no B records on reads or searches, and verify B is unchanged. Check that the device cannot reach the upstream API directly. |
| Lost confirmation | Deliver a synthetic task durably, drop its confirmation and restore the relay from a snapshot with the task still pending. Reject the old cursor. Replay the same event in the new generation, confirm the original local ID, and deliver the next event once. Verify one task, one wake and no skipped work. |
| Recovery | Restore a snapshot with pending deliveries and later revocations. Reconcile queues without duplicates, rotate credentials, undo setup and verify offline local work still succeeds. |

Keep offline tests in ordinary CI. Run the cross-host gates separately on authorized disposable infrastructure with synthetic data. Report exact versions, exits, skips and recovery outcomes. These gates are acceptance criteria for future implementation.
