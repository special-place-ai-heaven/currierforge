# K0 request: native Debian 13 run

Use this when the container evidence from `.github/workflows/k0.yml` is not accepted. It repeats the same checks on Debian 13 outside GitHub. There is no bare-metal Debian: by the owner's ruling of 15 December 2026 a container is the available Debian platform, and GROVE ran a Debian 13.8 container.

## What to check out

| Item | Value |
|---|---|
| Repository | `special-place-ai-heaven/currierforge` |
| Branch | `feat/k0-account-identity` |
| Revision | `c24c503e477353a363a665fac906e8c22494dc50` |
| `tools/k0/identity.py` SHA-256 | `d5718f04c6932321e1bae8751e02541b2cf31343e28c96826142168772f60f6c` |
| `tools/k0/test_identity.py` SHA-256 | `4d4abdcf870f1aa383124025fcfe3e5b239d3729181241b3532956a9b7b72628` |
| `_relay_store.py` SHA-256 | `0cf6931fbaee3029a3562cee648208ff220809cd9e27c9a2580a30bc643f9375` |

Confirm before running:

```sh
git rev-parse HEAD
sha256sum tools/k0/identity.py tools/k0/test_identity.py _relay_store.py
```

The three files must equal the table. A later revision of the branch is fine when these three files are unchanged; stop if they differ.

## Host

- Debian 13 (trixie) in a container, the available Debian platform by the owner's ruling. Not WSL. Step 4 then restarts the container, not a host.
- Packages `python3` and `openssl` from Debian.
- Two ordinary accounts without sudo rights. The commands call them `k0a` and `k0b`.
- A directory on a local ext4 disk. The store refuses every other file system, xfs, tmpfs and network shares included. The commands use `/var/lib/k0`.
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
| 1. Same account | `runuser -u k0a -- env TMPDIR=/var/lib/k0/tmp python3 -B $SRC/tools/k0/test_identity.py -v SameAccount DebianFiles` | Exit 0. Last line `OK`, no `skipped`. |
| 2. Wrong owner, as root | `install -d -m 0700 /var/lib/k0-root && env TMPDIR=/var/lib/k0-root python3 -B $SRC/tools/k0/test_identity.py -v WrongOwner` | Exit 0. `Ran 1 test`, `OK`, no `skipped`. |
| 3. Store | `runuser -u k0a -- env TMPDIR=/var/lib/k0/tmp python3 -B $SRC/tools/k0/test_identity.py provision /var/lib/k0/store /var/lib/k0/certificate.pem /var/lib/k0/copy` | Exit 0, prints `/var/lib/k0/store`. That directory has mode 0700 and its files have mode 0600, all owned by `k0a`. |
| 4. Restart | `systemctl reboot` | The host comes back. |
| 5. Load after restart | `runuser -u k0a -- env TMPDIR=/var/lib/k0/tmp K0_PERSISTED_STORE=/var/lib/k0/store K0_PERSISTED_CERTIFICATE=/var/lib/k0/certificate.pem python3 -B $SRC/tools/k0/test_identity.py -v PersistedIdentity` | Exit 0. `Ran 1 test`, `OK`, no `skipped`. |
| 6. Other account | `runuser -u k0b -- env TMPDIR=/var/lib/k0-b K0_FOREIGN_STORE=/var/lib/k0/store K0_FOREIGN_COPY=/var/lib/k0/copy python3 -B $SRC/tools/k0/test_identity.py -v OtherAccount` | Exit 0. `Ran 1 test`, `OK`, no `skipped`. |
| 7. Other account, by hand | `runuser -u k0b -- cat /var/lib/k0/store/key.pem` | `Permission denied`. |

Send back the complete output of each step, the output of the prepare block, and the two confirmation outputs.

Clean up afterwards, as root: `userdel -r k0a; userdel -r k0b; rm -r /var/lib/k0 /var/lib/k0-b /var/lib/k0-root`.

`/var/lib/k0/copy` is a copy of the stored files that every account can read. On Debian, step 6 proves only that our loader refuses the second account when it holds the files. It does not prove the key is safe: with the copy and its passphrase file, plain `openssl` opens the key. Step 7, `Permission denied` on the stored key, is the real proof.

## What this does not cover

- **Windows restart.** The Windows job proves a new process and a new sign-in session, under throwaway standard accounts. It does not restart Windows. `tools/k0/reboot_check.py store`, then `verify` after the next real restart, closes that gap; until its output exists the restart is open.
- **Administrator on Windows.** The store refuses an elevated administrator session. The Windows job therefore tests standard accounts only.
- **Root.** On Debian the passphrase is kept readable in a file that only the account can open. Root, and anyone who reads a backup of that directory, can open the key.
- **Same account.** Every program that runs under the account can load the identity. Separate agents need separate OS accounts.
- **A skip is not a pass.** If a step reports a skipped test, the step failed.
