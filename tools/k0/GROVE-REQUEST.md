# K0 request: native Debian 13 run

Use this when the container evidence from `.github/workflows/k0.yml` is not accepted. It repeats the same checks on a real Debian 13 host, with a real restart.

## What to check out

| Item | Value |
|---|---|
| Repository | `special-place-ai-heaven/currierforge` |
| Branch | `feat/k0-account-identity` |
| Revision | `<REVISION: full commit ID, filled in when the branch is committed>` |
| `tools/k0/identity.py` SHA-256 | `<FILL AT COMMIT>` |
| `tools/k0/test_identity.py` SHA-256 | `<FILL AT COMMIT>` |
| `_relay_store.py` SHA-256 | `<FILL AT COMMIT>` |

Confirm before running:

```sh
git rev-parse HEAD
sha256sum tools/k0/identity.py tools/k0/test_identity.py _relay_store.py
```

Both outputs must equal the table. Stop if they differ.

## Host

- Debian 13 (trixie), installed on the machine. Not a container and not WSL.
- Packages `python3` and `openssl` from Debian.
- Two ordinary accounts without sudo rights. The commands call them `k0a` and `k0b`.
- A directory on a local disk (ext4 or xfs, not tmpfs and not a network share). The commands use `/var/lib/k0`.
- No live store, no real credential. Every key is made during the test and expires after two days.

Prepare once, as root:

```sh
useradd -m k0a
useradd -m k0b
install -d -o k0a -g k0a -m 0755 /var/lib/k0
install -d -o k0a -g k0a -m 0700 /var/lib/k0/tmp
install -d -o k0b -g k0b -m 0700 /var/lib/k0-b
cat /etc/os-release; python3 --version; openssl version; findmnt -T /var/lib/k0
```

`SRC` is the checkout. Both accounts must be able to read it.

## Commands and expected results

| Step | Command | Expected |
|---|---|---|
| 1. Same account | `runuser -u k0a -- env TMPDIR=/var/lib/k0/tmp python3 -B $SRC/tools/k0/test_identity.py -v` | Exit 0. Last line `OK (skipped=2)`. The two skips are `PersistedIdentity` and `OtherAccount`. |
| 2. Store | `runuser -u k0a -- env TMPDIR=/var/lib/k0/tmp python3 -B $SRC/tools/k0/test_identity.py provision /var/lib/k0/store /var/lib/k0/certificate.pem` | Exit 0, no output. `/var/lib/k0/store` has mode 0700 and its files have mode 0600, all owned by `k0a`. |
| 3. Restart | `systemctl reboot` | The host comes back. |
| 4. Load after restart | `runuser -u k0a -- env TMPDIR=/var/lib/k0/tmp K0_PERSISTED_STORE=/var/lib/k0/store K0_PERSISTED_CERTIFICATE=/var/lib/k0/certificate.pem python3 -B $SRC/tools/k0/test_identity.py -v PersistedIdentity` | Exit 0. `Ran 1 test`, `OK`, no `skipped`. |
| 5. Other account | `runuser -u k0b -- env TMPDIR=/var/lib/k0-b K0_FOREIGN_STORE=/var/lib/k0/store python3 -B $SRC/tools/k0/test_identity.py -v OtherAccount` | Exit 0. `Ran 1 test`, `OK`, no `skipped`. |
| 6. Other account, by hand | `runuser -u k0b -- cat /var/lib/k0/store/key.pem` | `Permission denied`. |

Send back the complete output of each step, the output of the prepare block, and the two confirmation outputs.

Clean up afterwards, as root: `userdel -r k0a; userdel -r k0b; rm -r /var/lib/k0 /var/lib/k0-b`.

## What this does not cover

- **Windows restart.** The Windows job proves a new process and a new sign-in session of a second account. It does not restart Windows. A real restart of a Windows machine with the store in place is still open.
- **Root.** On Debian the passphrase is kept readable in a file that only the account can open. Root, and anyone who reads a backup of that directory, can open the key.
- **Same account.** Every program that runs under the account can load the identity. Separate agents need separate OS accounts.
- **A skip is not a pass.** If a step reports a skipped test, the step failed.
