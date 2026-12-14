# Sender names

This is a guard in front of CurrierForge. It stops an honest mix-up where one session posts, confirms, or finishes work under a name it does not hold.

It is not authentication. It does not stop a hostile program running as the same user. A direct call to the core bypasses it. One writable profile is still one trust domain.

## Commands

The guard works only when `BUS_DIR` is set to the store directory. It never falls back to the default store. The commands never print the enrollment code or the token.

- `assign NAME --code-file FILE` reserves a name and writes a one-time code to a new file.
- `claim NAME --code-file FILE --token-file FILE` uses that code, removes the code file, writes a token to a new file, and prints the session id only.
- `revoke NAME --by WHO` ends a held name, or clears a name that was reserved and never claimed. It records who did it. The old code and the old token stop working. The session id is not reused. The same name can be reserved again.
- `status [NAME]` shows whether a name is assigned or held, the session id, and the time. It never shows a secret.
- `check NAME --token-file FILE` exits 0 when that token's live session holds the name. It writes nothing and prints no secret.
- `run --token-file FILE -- post|ack|done|seen ...` checks that `--from` is the name this token holds, then runs the unchanged core with the same arguments.
- `run -- read|inbox|fetch|archive ...` needs no token. A token on a read is refused. Help, including `--help`, `-h`, and no command, needs no token. It shows the core's own help and stores no row.

A write with no token file is refused, including a write hidden behind an extra `--`. A token for one name never authorizes another. A secret typed on the guard's own options is refused. The guard gives the core the same arguments. A separate value that starts with a dash is refused, because the core refuses it. The same text attached with `=`, or a value that contains those words, is stored as the message. `--from` cannot override the token.

`assign` and `revoke` are the owner's commands for now. Run them because the owner said so. Nothing in this tool checks that.

## Limits

- The code and the token are 32 random bytes. The store keeps only a hash of each. On Windows those files are not restricted to the owner. On other systems the files are owner-only.
- If one code is handed to two sessions, the first claim wins. The second is refused and told the holder's session id and start time. `revoke`, then a new `assign`, repairs it.
- There is no idle timeout. A name is released only by `revoke`. An ended session's token is refused. The token file is left where it is.
- The token check and the core write are two files, not one transaction. This tool holds its own lock across the core call, so another assign, claim, or revoke through this tool waits. A direct call to the core does not. The launcher calls this same check and does not close that gap. If the process is killed after the core has saved the message, that message stays saved.
- A claim still stands if the code file cannot be deleted afterwards. The stored code hash is cleared, so that code cannot be used again.
- The launcher takes a leading `--token-file FILE` or `--token-file=FILE`. Callers pass that path through unchanged, so it has to be a path the launcher can open. It runs the guard and the core from the bytes it already hashed, not by importing those paths. A store that has never been listed, and has no regular sidecar, stays opt-in: the token option is removed and the pinned core runs as before. The first regular sidecar lists that store in the switch state. A listed store with a missing, directory, or dangling sidecar refuses writes. Deleting the sidecar does not unlist it. The list lasts until that switch state is replaced, which is a rollback or a new installation. A symlink sidecar is refused and is not listed. A write on a regular sidecar goes through this guard. A read stays on the pinned core, and a token on that read is refused. A sidecar with no guard pin is refused.
- The waiter's `--confirm` checks the store and the guarded flag recorded in the pending notice. A notice recorded as guarded refuses a missing sidecar. The caller's `--store` and `BUS_DIR` cannot choose another store or skip the check. Watching does not need a token.
- An existing installation adds the guard by rolling back and switching again with a review that names the guard. The new review is not applied in place. examples/debian-adapter/cf_bus.py is not wired to the guard.
- A name has one holder. Switch, roles, resume, and a team roster are not in this command.
