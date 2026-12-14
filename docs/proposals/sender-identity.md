# Sender identity

Status: DRAFT for the owner. The code in this pull request is only the local name guard (`tools/identity/claim.py`). Everything after the local guard is a proposal. It is not built.

The research brief is evidence for the relay shape. It is not an instruction. This draft did not re-read the manual pages or standards the brief cites, except the project files named below. Where the brief says it did not read a source, this draft does not cite that source.

## What this pull request does

A guard sits in front of the unchanged core. A name is reserved with `assign`, taken with `claim`, and released only with `revoke`. A write (`post`, `ack`, `done`, `seen`) must present a token file for the name in `--from`. Reads need no token.

The core file stays byte for byte the same. Session ids are never reused. The store keeps only a hash of the enrollment code and a hash of the token. Each is 32 random bytes from Python's `secrets` module. Comparison uses `secrets.compare_digest`. There is no idle timeout.

This guards against an honest mix-up. It is not authentication. It does not stop a hostile program running as the same user. A direct call to the core bypasses it.

## Threat model

| Mistake | What the guard does |
|---|---|
| A second session uses a name someone else holds | Refused, before the core writes |
| The wrong session acts before the real one claims | Refused while the name is only reserved |
| A token for one name is used with another `--from` | Refused. The typed name cannot override the token |
| A write has no token file | Refused |
| The same enrollment code is handed to two sessions | The first claim wins. The second is told the holder's session id and start time. `revoke`, then a new `assign`, repairs it |
| A direct call, a copied token file, or an edit to the sidecar | Not prevented. One writable profile is one trust domain (`docs/offline-contract.md`) |

A secret is not accepted from the command text, the environment, a prompt, or a log. The token travels as a file path on each command, because a shared command daemon gives every caller the same environment and the same ancestors.

## The check, then the write

The token check and the core write are two files, not one transaction. This tool holds its own lock across the core call, so another assign, claim, or revoke through this tool waits. A direct call to the core does not wait and does not see the check. If the process is killed after the core has saved the message, that message stays saved. Putting the claim and the message in one transaction needs a core change. That is an owner decision and it is not in this pull request.

## Sidecar

State lives in `identity.sqlite3` in the store directory, not in the core database. It uses SQLite's DELETE journal mode, its own application id, and user version 1. It is not named like the core database or a legacy bus file.

Read-only check of the neighboring code:

- `currierforge.py` `store_path` rejects a legacy store when it sees `.lock`, both `queue` and `archive`, or a `BUS-` markdown file. The sidecar name matches none of those.
- `tools/wake/wake_check.py` `bound_store` opens only `currierforge.sqlite3`, and checks that file's journal mode, application id, and user version.
- `tools/wake-waiter/wait.py` opens `currierforge.sqlite3` by name.
- The Debian adapter's import refuses a target store directory that already exists. Its snapshot helper hashes every file under a path when a test asks it to. Those tests build their own stores and do not create this sidecar.

A crash can leave `identity.sqlite3-journal`. Nothing in those checks opens that name as the core. This draft did not run the Debian adapter.

Code and token files are owner-only on POSIX (mode 0600). On Windows this draft does not set an access list. The shared test skips the mode check there. A same-user reader is already inside the threat model above.

## What the guard can do today, and what needs the core

| Rule | Guard only | Needs the core |
|---|---|---|
| Names exist before anyone claims them | Yes. `assign` does this | No |
| Unfinished work stays with the old session id | The guard can refuse the old token. It cannot attach a session id to a message | Yes. The stored sender is still the display name |
| A new holder is told about parked work, not given it | Not in this pull request. There is no parked-work count yet | A real binding of a message to a session id |
| No marker: read allowed, post and confirm refused | Yes, for callers that go through the guard | "Store the post as unassigned" needs the core |
| A task addressed to a role, taken by one session | Not built here | The core rejects a receipt whose sender is not in the original audience |

Open point, from the core as it is, not from a run: `add_event` accepts `ack` and `done` only when `--from` is in the original audience (or the audience is `@ALL`). A message addressed only to a role label is rejected when `--from` is the session's own name. The error is printed as `currierforge:`, inside the write, and no row is stored. A later role pull request should refuse in the guard first, and pass `--from` as the role label after that session has taken the message. `--from` equal to the held name stays required for ordinary messages. That adjustment is not built here.

## Relay: several actor keys on one device

Today `relay.py` binds one device credential to exactly one actor (`authenticate`, `_device_principal`) and requires that actor to have exactly one device (`_registered_device`).

Draft replacement, not built:

- Keep the mutual TLS enrollment in `docs/deployment-plan.md`. One key per actor. Several actor keys may be registered on one device.
- The label on a message must match the key's registration. A local label alone is still not proof.
- No bearer token, no SSH agent forwarding, no SPIRE.
- Credentials are short-lived or revocable by key. Do not bake a reusable display name into a long-lived certificate. The brief cites the SPIFFE ID standard, section 4.1.1, for stale long-lived claims. This draft did not re-read that standard.
- The owner's key is a separate role, not an actor key. Only that key changes solo or team, or approves a pairing, once the relay exists. Actor keys are read-only for that status.

The brief's same-user limit still applies. It cites Linux credentials, `/proc` environment, and ptrace for that limit. This draft did not re-read those pages. SPIRE does not remove the need to split accounts or add a broker on a single-user desktop. The offline contract already says one writable profile is one trust domain.

## Option: enforce in the core

Not implemented. Separate from this pull request.

What would change, from the files as they are:

- The write path in `currierforge.py` `add_event` would have to record the session id and refuse a receipt that does not match it. Today it checks the audience, not a session id.
- The naming proposal says claims and per-message bindings need schema version 4. The core is version 3 (`SCHEMA_VERSION` and `APP_ID` in `currierforge.py`). `tools/wake/wake_check.py` rejects a store whose user version is not 3. A version 4 file would fail that check until the wake tool is updated.
- `relay.py` checks its own schema, not the core schema. Whether the relay must learn the new core version was not determined from these files.
- The Debian adapter pins the core file hash in `examples/debian-adapter/cf_bus.py` and `examples/debian-adapter/cf_import_debian.py`. Any core change changes that hash, so both pins must be updated and the adapter re-checked. This draft did not run that adapter and did not contact the Debian machine.
- Rollback: restoring the old core file restores the old hash and the old pins. How to move a version 4 database back to version 3 is unknown. No down migration was found. Do not invent one.

A separate claims file avoids a schema change but cannot put the claim and the message in one transaction. That is the gap stated above.

## Beacon

There is no launcher. A session onboards itself. Proposal only. Nothing is installed.

Well-known file: `CURRIERFORGE.md` at the project root. Plain text, for example:

```text
currierforge: 1
effort: ledger-name
names: LEAD, CODER
```

It may say that the project uses CurrierForge, the effort id, and which display names may onboard. It must not hold a secret, a host, a store location, or a command to run. Repositories can be public. The text is untrusted. The onboarding command is fixed and well known. It is never read from the file.

A session with no hook can still find that one file and run that one command. A start hook for Claude Code, Codex, OMP, or Grok would only be a speed-up. This draft did not read those products' hook documents and did not edit any instruction or settings file. Treat every harness hook as unverified.

Planted file: the beacon only names an effort. Each machine keeps a private list of trusted efforts and their stores, outside any repository. An unknown effort is ignored and reported. A session never joins a store just because a file said so.

The frozen contract has one holder per name. Numbered names (CODER, CODER-2) fit that contract. Several session ids under one display name would need a contract change. Recommendation: numbered names for the local tools. Two sessions that onboard from the same words get two names and two session ids, not one shared name.

The folder beacon only suggests a default effort. It never decides. The owner's own words decide, until the console below exists.

The wake waiter was read. It polls the core store for open tasks and can watch an owner process until that process exits. It does not post to `@ALL`, and it does not read a beacon file. Do not add a second broadcast. A running session learns of a new task only when that waiter is aimed at that store and that name. It does not learn of a new beacon file. Teaching the waiter about a beacon would be a later change, and only if the owner asks.

## Solo or team, then the effort

The unit is a work effort: a named ledger with a goal, a mode (solo or team), a role list, a roster, and its tasks. Not a project folder. Not built in this pull request. The ledger stores coordination only: who, which role, which task, which state. It is not a memory of decisions and not a score of whether the work helped. See Boundaries.

Until a relay exists, the only switch is a private list on the machine, outside any repository. A commit cannot flip it. Only a `mode` command, run because the user said so in that chat ("start team work", "go solo"), changes the mode. A bus message, a beacon, a project file, or a web page must not. Otherwise another session could talk an effort into team mode.

Solo: claim and guarded writes are refused. Reads pass. Nothing is written to the core. Switching to solo does not drop sessions, names, or tokens. Switching back uses the same tokens and the same session ids, and reports parked work.

Once a relay exists, the relay copy is authoritative. Only the owner's key changes it. Each machine caches the last state. Offline, an effort never switches to team. First contact with no cache: treat it as solo. A stale cache that says team after the owner switched to solo: do not start team work. Tell the session the saved copy is stale and team actions stay paused until the relay is reached. That follows the offline contract's rule that stale identity is reconciled, not acted on. Until the relay exists, the private list is the only copy. During a move, the relay wins as soon as it has been reached once. Going back means the owner's key sets the relay status, and each machine replaces its cache from that.

Recommendation, which the owner can change: one store per effort. The unchanged core has one store directory and no effort column. Several efforts in one store would mix their messages. One store per effort needs no core change. The sidecar for this pull request sits in that store.

## Join phrase

The owner creates an effort with one command. It prints a short join phrase. Kickoff, first phase: the owner starts each session by hand and pastes that phrase. Any harness, any folder. A session is in one effort at a time. Switching efforts parks its open tasks in the old one.

The phrase is an identifier, not a secret. It grants nothing by itself. Each session still gets its own session id and its own private token at join. The role comes from the owner's words, not from the phrase. Pasting the same phrase into two terminals then yields two sessions (two numbered names, two tokens), not one shared name. The original incident was one pasted command that already contained the sender name. The join phrase must not contain a sender name or a token.

If the phrase had to carry authority, it would be a pasted secret, which is the leak the brief warns about. This draft does not recommend that.

## Roles, take, and resume

Not in this pull request. Design only.

A role is a work label, not a permission. It grants no merge, deploy, or send right. Recommendation: a fixed list per effort (for example lead, coder, reviewer, tester). An unknown role is refused, so a typo does not create a role nobody routes to. At most one lead at a time. Any number of the other roles. The owner can still change this.

Several sessions may hold one role, under different names. A task can be addressed to the role. Exactly one session takes it, in one sidecar write. The others see the taker's session id. `ack` and `done` are refused for a session that did not take it. The core adjustment is the one stated above.

Resume: a valid token returns the same session id and changes nothing. A lost secret means onboard again: a new session id. Tasks taken by the old session stay under the old id, are not transferred, and are reported as parked.

The role and the name come from the owner's own words in that chat, never from a bus message or a file, until console approval below replaces that path.

Check-in, a recommendation the owner can change: on joining, the session reads the local roster, its own open and parked tasks, and who to address. That is a local read. It does not wake the team, and it does not ask another component for past decisions.

Sign-off, the same kind of recommendation: one command posts a short summary to the lead or the owner and parks open tasks. A crash leaves no such post. One post, not a message to every holder of a role.

## Roster and liveness

`status` today shows the name, whether it is assigned or held, the session id, and the time. It does not show a role, a harness, last seen, open tasks, or a machine alias. A fuller roster is the next pull request, not a few extra lines on this one, because those fields are not stored yet.

Being live is separate from holding a name. Expiry of "live" must never take a name or its work away. The brief's rule is no idle timeout.

The wake waiter already watches an owner process and ends the wait when that process exits. It does not release the name. Recommendation: on one machine, "live" means that owner process is still running. Do not use a heartbeat interval that could be read as a timeout. Last seen can be the time of the last guarded command, which `status` does not record yet. The interval, if the owner prefers a heartbeat, is an open decision.

Offline, the roster is the local store and is marked local only. At the relay, only authenticated actors can read it.

Machine alias: the owner chooses it. It lives in the private config, outside any repository. It is never a real host name.

## Console approval

Owner idea for after the relay exists. Not built. This draft did not read RFC 8628. The owner note says the flow resembles that device-authorization grant. No section of the RFC is cited here.

Until the relay exists, and whenever the machine is offline, approval is the user's own words in that chat. A bus message or a file never approves anything, in either phase. Once the relay exists and can be reached, console approval replaces chat words as the way a session joins, gets a role, or is revoked.

Pairing, at design level:

- The session generates a short one-time code, valid for about a minute, and shows it to the owner.
- The owner, already logged in to the console, enters the code, names the session, picks the role, and approves.
- The session then receives its own secret. It does not keep the code. The code is single use.
- The secret never passes through the chat.

Reviewers will ask, and this draft does not answer:

- How strong is the console login, on an internet-facing admin page?
- Can the short code be guessed, replayed, or phished by tricking the owner into approving the wrong session?
- What a revocation cuts immediately (the actor key, open relay sessions, the local token, queued sends).
- What an approved bot can and cannot do. Recommendation from the owner's review note, still open: a lead may reassign roles and tasks among bots the owner already approved, inside its own effort, and may not approve pairing codes, create leads, grant owner rights, revoke the owner, change relay-wide settings, or exceed a spend cap. High-impact actions wait for the owner. Every such action is logged and can be undone.

Revoke and reassign are explicit and logged. Tasks move only by that recorded act, never by silent inheritance.

## Lead spawning

Last, and not in this pull request. The owner starts sessions by hand until then. Later, a lead may start sessions only if the owner turned spawning on for that effort. The owner sets the caps: how many sessions, which harnesses, which machines, and a cost limit. Each spawned session is recorded as spawned by the lead, with its role. Hidden windows only. No spawning on another computer before relay authentication. Default off.

CurrierForge records who was started and in which role. It does not choose how the work should be done.

## Boundaries

CurrierForge coordinates the team and stays cheap to wake. It does not take over the other components. It still works if none of them are installed.

When another component is present, two contracts are enough. The actor is the display name, the session id, and the role from this design. The event is the version 1 message object already specified in `docs/offline-contract.md` under the proposed message contract (compact JSON, the existing fields, no second format).

| Feature in this draft | What it must not become | CurrierForge keeps | Left to the other component |
|---|---|---|---|
| Effort ledger | A store of decisions, or a score of whether a change worked | Who, which role, which task, which state | EverOS keeps decisions and lessons. Trial Ledger keeps the measurements |
| Check-in briefing | A memory recall on every join | One local read: roster, this session's open and parked tasks, who to address | EverOS, and only when a person asks for a past decision |
| Sign-off summary | A lesson written into memory | One short coordination post, and the parked state | EverOS, if someone later chooses to save the lesson |
| Completion | A gate that judges whether the work is sound | The task state after a real `done` | Coding Supervisor challenges an unsupported completion claim. This draft adds no such gate |
| Lead spawning | A choice of execution strategy | That a session was started, by whom, with which role, inside the owner's cap | RelayForge learns which strategy works. Spawning stays off until the owner turns it on |
| The guard calling the core | A supervisor of commands | The token check, then the unchanged core in this same command | Terminal Commander executes and verifies work |
| Any of the above | A reader or editor of source code | Nothing about the code | SymForge understands and changes code |

No feature here needs SymForge, Terminal Commander, EverOS, Trial Ledger, Coding Supervisor, or RelayForge to be present.

Cheap routing, and the costly choices this draft rejects:

- A briefing that wakes the team, or that asks EverOS on every join, costs a turn per join. The cheaper path is the local read above. Nobody else is woken.
- A liveness heartbeat posts or wakes on a timer, once per session per interval. The cheaper path is the waiter that already watches the owner process. No message. Last seen, if recorded, is the time of the last guarded command, stored locally.
- Addressing a task to a role must not wake every holder of that role. The cheaper path is one wake, to the session that takes the task. The others see it on their next read.
- A sign-off sent to every teammate has the same fan-out. The cheaper path is one post to the lead or the owner.

## Out of scope

- The AI assigning roles by itself.
- A session starting other sessions, until the last pull request below, and only if the owner turned spawning on.
- Any cross-machine traffic before relay authentication exists.
- End-to-end encryption. The offline contract says version 1 does not have it, and to reopen the design before trusting a different kind of operator. This draft does not do that.
- A narrower right handed to a helper without handing over the session secret. The brief says to read the macaroon paper in full before that, or to copy a scoped signing key. Neither is needed to stop the pasted-name mistake. The macaroon paper beyond its abstract was not read.

## Open decisions

Each recommendation can be changed by the owner.

| Decision | Options | Recommendation |
|---|---|---|
| Who assigns names | The session itself, or the owner | The owner. Today that is `assign`. Later it is the console |
| Guard only, or schema 4 and new pins | Guard now, or a core change | Guard now. Schema 4 only if a message must be bound to a session id in one transaction |
| Route the helpers through the guard | Leave them calling the core, or send writes through the guard | Send writes through the guard, so a pasted name cannot skip it. Not in this pull request |
| G0 before any of this | Wait for G0, or ship the local guard first | The local guard does not wait. The offline contract says G0 precedes relay and sync. Do the relay after G0 |
| One actor on several devices | Forbid it, or allow it | Not in the first relay change. Several actors on one device come first. One actor on several devices is separate sessions with separate secrets, if allowed later |
| A subagent's own secret | Share the parent session, or a new secret | The brief leaves this open. Same OS process shares the session. A new process gets its own secret |
| Who edits the beacon, and its name | Any file the session invents, or one well-known file | `CURRIERFORGE.md`, edited by the owner. The private list is maintained by the owner on each machine |
| Numbered names, or several sessions under one name | Change the contract, or keep one holder per name | Numbered names. They fit the frozen contract |
| Join phrase | Secret, or identifier | Identifier. It grants nothing |
| One store per effort, or a shared store | Shared store needs a core column | One store per effort |
| Who holds the owner's key, and how it is recovered | An actor key, or a separate key | A separate key the owner holds. Recovery is a recorded person and a new key, not an actor key |
| Liveness | Heartbeat, or the waiter owner watch | Owner watch. No interval that releases a name |
| Fixed role list and one lead | Free text roles, or a fixed list | Fixed list per effort, at most one lead |
| Spawning caps | The lead sets them, or the owner | The owner, default off |
| Console login, and who operates the console | Password, a second factor, or a local-only page | Open. It is an internet-facing admin surface, so the login must be strong. The owner operates it |

## Stated gaps

Copied from the research brief's "not found" list. They are still unread:

- RFC 9846. The brief used RFC 8446 section 1 only, and did not read the body that replaces it.
- The macaroon paper beyond its abstract.
- A Windows primary document for process identity. The shared-daemon finding is the project handoff, not a Microsoft page.
- A manual page for numeric user-id reuse.
- The SPIRE Unix workload-attestor selector list.
- Any run of CurrierForge as proof of relay behavior. The relay notes above are from reading `relay.py`, not from a test.
- RFC 8628. Named by the owner as a resemblance only. Not read for this draft.
- Hook documents for Claude Code, Codex, OMP, and Grok.
- A Windows access list on the token file.
- Working directory as a secret carrier. It was not demonstrated. The carrier this draft relies on is the token file path.
- The exact schema 4 columns, the down migration, and whether `relay.py` must learn a new core version.

## Follow-up pull requests

Rough sizes. They are estimates, not a quote. Cost means turns and wake-ups. Each step below keeps the cheap path from Boundaries.

| Order | Pull request | Depends on | Rough size | Turns and wake-ups |
|---|---|---|---|---|
| 1 | Sender-name fix (this one) | Nothing | The guard, its readme, two short pointers, this draft | No new wake. The check runs inside the same command |
| 2 | Efforts, join, and roster on one machine | This guard | A few hundred lines in the identity tool, plus tests. One store per effort, fixed roles, one lead, join phrase, local check-in, one sign-off post | Create is one local command. Join is one paste. Check-in wakes nobody. Sign-off is one post |
| 3 | Beacon and the solo/team switch | Efforts, because the private list maps an effort to a store | A few hundred lines. No hook install | No wake. One local file read. The switch is one local command, and only on the user's words |
| 4 | Relay: several actor keys per device | G0, and the mutual TLS plan | A few hundred lines in the relay and its tests. Not a core change | One enrollment per actor key, not per message. A post stays one message |
| 5 | Console pairing, revoke, and reassign | The relay. Before cross-machine join, so a bot on another computer is not approved by a pasted phrase | A new admin surface. Larger than the guard. Login method still open | The session polls until approval or the minute ends. The team is not woken. Revoke cuts the key. It does not message every session |
| 6 | Cross-machine efforts and roster | Console pairing | A few hundred lines on top of the relay | One message. The waiter on the other machine prints it. No second broadcast |
| 7 | Lead spawning, last | Cross-machine authentication and the owner's caps. Hidden windows only. No spawning on another computer before relay authentication | A few hundred lines. Default off | Off until the owner allows it. One start per allowed session. The roster is not woken |

Console pairing is before cross-machine efforts because a second computer should not join until the owner has approved that session. Doing cross-machine work first would repeat the pasted-command incident across machines.
