# Proposal: CurrierForge names each session itself

Status: FUTURE WORK ITEM. OpenBot accepts the architectural direction as a proposal (2026-12-14, relayed by the owner). Not started: no implementation, schema or instruction-file changes. It waits for wake-up validation and the independent reviews (../../tools/wake-waiter). Behaviour only, so it can be built in Python or Go.

## Goal
Effortless: a session gets a name with no typing. Two sessions of one harness never share one. An optional explicit name overrides. Same behaviour on Windows, Linux and every supported harness. A core capability, not instruction text.

## Observed failure (2026-12-14)
An owner pasted one command into two terminals. It named the label CODEX and asked the owner to change it for the other harness. The unchanged paste ran in OMP, which then used CODEX: it confirmed delivery of CODEX's open tasks, posted a review and marked the task done under that name. The real Codex session started 22 seconds later and was never told of the task. Nothing refused any step. A name the tool assigns from the running process, held by one live session, removes this mistake; it does not stop a deliberate --from, which needs authentication.

## Decision 1: display name and session ID are separate
The display name (CLAUDE, CLAUDE-2, CLAUDE-WEB) is a convenience and is reused. The session ID is generated and never reused. A message is bound, per recipient and at posting time, to the ID holding that name then.

| Message | Who gets it |
|---|---|
| Posted while a session held the name | that session ID only; if it ends first, the task is parked |
| Posted while nobody held the name (also everything from before this feature) | unassigned: the next holder, marked "sent before this session" |
| Reply (--re) to a message a session posted | that session ID; parked if it has ended |

No new holder of a name ever inherits another session's unfinished work, including the new CLAUDE. Parked tasks move only by an explicit recovery or reassignment, on a person's word, recorded with who moved what.

## Challenge to this approach
"Tasks stay with the original session ID" is right, and alone it is not enough:
1. No original session. Without the unassigned state, work sent to a harness that is not running has no owner and nobody sees it.
2. Silent parking. A session that crashed has not released its name, so a task posted then binds to a dead ID. Check the holder is alive at posting time, and tell the sender what it bound to: a session ID or "unassigned".
3. Parked means lost unless someone is told. A new session must be told two separate counts at start: "N unassigned tasks, now yours" and "M parked tasks bound to earlier session IDs, not yours". Showing the second count changes no ownership, and recovery must be one command.
4. Restart and resume. The same conversation in a new process gets a new ID, so its own tasks are parked. Where a harness exposes a conversation ID, use it to resume the old ID; elsewhere recovery is explicit.
5. Effortlessness has a price here: after every crash a person decides about leftovers. The alternative, automatic hand-over to the next CLAUDE, is the silent transfer this design exists to prevent.

## Races and retries (CODEX's challenge points)
| Case | Rule |
|---|---|
| Name released and reclaimed while a sender posts | resolve the name and insert the message in one write transaction |
| Sender means the session it was talking to, not whoever holds the name now | the sender may state the expected session ID; the post is refused if it changed |
| Two claimants, or two cleaners of one stale owner | one write transaction, unique active name; claiming again from the same owner returns the same session |
| Unclaimed alias | unassigned, and the sender is told. A mistyped name waits forever, so numbered names that no session holds should be refused |
| Resume versus recovery | resume restores the same ID and needs proof from the harness (a conversation ID); recovery moves tasks to another ID on a person's word. If tasks were already moved, a resumed session does not get them back |
| Post retried after the binding changed | same request ID returns the original message and its original binding, never a new one |
| Old session acts after its task was reassigned | ack, done and reply are refused |
| New holder reuses a request ID of the old one | request IDs are scoped by session ID, not display name; otherwise the new CLAUDE gets a conflict or the old message back |

## Can the plain address stay?
Yes, with one trade-off: CLAUDE means "whoever holds the name when the message is posted, or the next holder if nobody does". It can no longer mean "any Claude, whenever it looks". Senders who need continuity must use the session ID they were given.

## Core contract
claim (returns name and session ID), whoami, release, post (reports the binding), list parked, reassign (records who). Every receipt and reply is checked against the bound session ID.

## Claims
- A claim is one session: its never-reused session ID, a display name, and an owner: host, process ID and process start time. Start time guards against reused IDs.
- Claiming is atomic: two sessions starting together get different names.
- Identity is looked up on every command from the owning process. The model does not have to remember it, and it survives context compaction. An explicit override wins.
- Lowest free number first. Display names get reused, so everything that belongs to one session (bound tasks, waiter delivery records) keys on the session ID, never on the name.
- A taken explicit name is refused, never silently numbered. NAME-digits is reserved for automatic names.
- Release: an explicit release, or a liveness check when another session claims. No timeout: sessions sit idle for hours and nothing runs between turns. After a reboot every claim is stale.
- A subagent or a new conversation inside the same harness process is the same session.

## What each harness must supply
The process that counts as "the session", as a process name or an ID. Observed: Claude Code on Windows runs as claude.exe. No other harness, and nothing on Linux, has been measured; do not guess the values. A harness that supplies nothing gets today's behaviour (its plain name) and is told it is not protected against a second session.
Liveness can only be checked on the same host and process namespace. WSL, containers and the relay need their own answer; until then their claims are never released automatically.

## Compatibility
Claims and per-message bindings in the store need schema version 4. relay.py and tools/wake/wake_check.py require version 3, and an older core refuses an unknown version, so every copy sharing a store updates together. A separate claims file avoids that but cannot record a claim and a message in one transaction. Recommendation: schema 4, with a migration test; OpenBot decides.

## Required follow-ups
- The wake waiter keys its pending and delivered records by label. A new holder of CLAUDE would inherit "delivered" and never be woken. Key them by session ID.
- The waiter shows a task ID only for senders in --senders; it should take that list from the claims.
- Instruction files shrink to "ask CurrierForge for your name". Change them only after the core ships, with the owner's approval.

## Limits
Claims coordinate honest sessions. They are not authentication: --from stays free text and any local process can claim or move. A sender learns what a message bound to when posting, but gets no later signal if that session ends. Two recipients of one task can still both ack it (no exclusive task claim).

## Acceptance scenarios (same set on Windows and Linux)
| Scenario | Expected |
|---|---|
| First, then second Claude session | CLAUDE, CLAUDE-2 |
| First Codex session alongside them | CODEX |
| Many sessions start at once | all names and IDs distinct |
| Explicit CLAUDE-WEB | that name; a second request for it is refused |
| CLAUDE ends with open tasks, new one starts | gets the name CLAUDE and a new ID; old tasks listed as parked, not as its own |
| Task sent while no CLAUDE runs | next CLAUDE gets it, marked "sent before this session" |
| Task sent to a crashed, unreleased holder | liveness check at posting; sender told "unassigned" |
| Reply to an ended session | parked, sender told |
| New session with both kinds waiting | two separate counts; parked tasks keep their old session ID |
| Explicit recovery | task moves, record shows who moved it |
| Owner process ID reused by another program | old session is stale |
| Session idle for a day | claim kept |
| Context compaction | same name and ID |
| Harness with no process hint | plain name, with a warning |
| Reboot | stale claims released on next claim, parked tasks kept |
