# Sender names

This is a guard in front of CurrierForge. It stops an honest mix-up where one session posts, confirms, or finishes work under a name it does not hold.

It is not authentication. It does not stop a hostile program running as the same user. A direct call to the core bypasses it. One writable profile is still one trust domain.

## Commands

The guard works only when `BUS_DIR` is set to the store directory. It never falls back to the default store. The commands never print the enrollment code or the token.

- `assign NAME --code-file FILE` reserves a name and writes a one-time code to a new file.
- `claim NAME --code-file FILE --token-file FILE` uses that code, removes the code file, writes a token to a new file, and prints the session id only.
- `revoke NAME --by WHO` ends that session and records who did it. The old token stops working. The session id is not reused.
- `status [NAME]` shows whether a name is assigned or held, the session id, and the time. It never shows a secret.
- `run --token-file FILE -- post|ack|done|seen ...` checks that `--from` is the name this token holds, then runs the unchanged core with the same arguments.
- `run -- read|inbox|fetch ...` needs no token. Reads are unchanged.

A write with no token file is refused. A token for one name never authorizes another. A secret typed on the command line is refused. `--from` cannot override the token.

## Limits

- The code and the token are 32 random bytes. The store keeps only a hash of each. The files are owner-only where the system allows.
- If one code is handed to two sessions, the first claim wins. The second is refused and told the holder's session id and start time. `revoke`, then a new `assign`, repairs it.
- There is no idle timeout. A name is released only by `revoke`. An ended session's token is refused. The token file is left where it is.
- The token check and the core write are two files, not one transaction. This tool holds its own lock across the core call, so another assign, claim, or revoke through this tool waits. A direct call to the core does not. If the process is killed after the core has saved the message, that message stays saved.
- A name has one holder. Switch, roles, resume, and a team roster are not in this command.
