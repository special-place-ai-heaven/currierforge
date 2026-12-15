# K0 · One TLS identity for one OS account

`tools/k0/identity.py` keeps a disposable test identity, a private key with its certificate, so that one operating system account can use it for TLS after a restart. It is a proof for the account and key question. It enrolls nothing, contacts nothing and is not used by the core, relay or outbox. Use synthetic identities only.

## Use

```python
import ssl
from identity import load, new_passphrase, store

passphrase = new_passphrase()                  # give this to the tool that makes the key
store(directory, certificate=certificate_pem, key=encrypted_key_pem, passphrase=passphrase)

context = ssl.create_default_context(cafile=trusted_ca)
load(directory, context)                       # ready for a handshake with a client certificate
```

`directory` is the absolute path of a private directory for this identity alone. On Debian it must be on ext4 with mode `0700`. On Windows it must be on a fixed NTFS disk with owner-only access. `store` creates it if it is missing.

`store` takes a key that is **already encrypted** with the passphrase, in PKCS 8 PEM form. It refuses an unencrypted key, so this tool never holds a plaintext key file. Python's standard library can neither create nor encrypt a private key. K0 proves storage and use only. What creates the key on a real device is decided in A1. The tests and the reboot check use the `openssl` command, for testing only.

| Error | Meaning |
| --- | --- |
| `invalid` | `store` only: a bad argument, an unencrypted key, a wrong passphrase, or a key that does not match the certificate |
| `exists` | `store` only: the directory already holds an identity file |
| `refused` | The identity cannot be used: another account, a moved or copied directory, a changed file, a wrong owner or mode, a missing file, or an unsupported disk |

After any error from `load`, discard the SSL context.

## What is protected

| File | Content |
| --- | --- |
| `certificate.pem` | The certificate. It is public. |
| `key.pem` | The private key, encrypted with the passphrase |
| `passphrase.protected` | The passphrase, protected for the account and tied to this directory path, certificate and key file |

OpenSSL reads the encrypted key file and asks for the passphrase in memory. Neither the key nor the passphrase is written in plaintext to a temporary file, the command line or the environment. On Debian, `passphrase.protected` itself holds the readable passphrase, as described below.

**Windows.** Windows data protection (DPAPI) encrypts the passphrase for the current user. Another ordinary account cannot open it, even with a copy of all three files.

**Debian.** The protection is file ownership and permissions, not cryptography. The passphrase file lies next to the key, so anyone who can read one can read both. That includes root, a backup and a copied disk. The file also records the user ID and a checksum of the directory path, certificate and key, and `load` refuses if any of them differs. This catches damage and an accidental restore under another account or path. It does not stop an attacker who can edit the file.

In plain words: on Debian there is **no defense against root, against a backup or against a copied disk**. This is accepted for the manual pilot only. Binding the key to a TPM or a login keyring is decided again before the P1 pilot decision.

`load` refuses on Debian if the directory is not mode `0700` or a file is not mode `0600`, if either has another owner, is a symbolic link or is the wrong type, or if a file has a second hard link. Group or world access is refused by the same mode check.

## Check across a reboot

```text
python tools/k0/reboot_check.py store
python tools/k0/reboot_check.py verify
```

Use `python3` on Debian. Run `store` now and `verify` after the next restart, under the same account. `store` needs the `openssl` command, version 1.1.1 or later, on PATH. It refuses an `openssl` that lies in the current directory, so that a planted program cannot run. Both commands complete a local TLS handshake with the stored identity and print only `pass` or `refuse` and the time when the computer started. The check proves a reboot only if the two start times differ clearly. On Windows, a normal shutdown with fast startup is not a full restart, so choose **Restart**.

The throwaway identity is in `.currierforge-k0-reboot-check` in your user profile and expires after 90 days. `store` does not replace it. Delete that directory when you are done. Until `verify` has passed after a real restart, reboot stays an open evidence gap.

## Limits

- **One login is one trust boundary.** Every program and agent that runs under the same account can load the identity. Use separate OS accounts or a trusted broker to keep agents apart.
- **Memory.** While an identity is in use, its key is in the memory of that process. Python cannot reliably erase the passphrase from memory.
- **Administrators.** A Windows administrator or Debian root can act as the account and is not kept out.
- **Windows password resets and sign-in types.** If an administrator resets the account's password, Windows may no longer open the passphrase. Some sign-ins without a password, such as certain scheduled tasks and key-based remote sessions, may not be able to open it either. Unattended use after a reboot needs its own test.
- **Elevated Windows sessions** whose new files belong to the Administrators group are refused.
- **Fixed place.** The identity works only at the path where it was stored. If the directory or the user profile moves, make a new identity.
- **No rotation.** `store` does not replace an identity. Expiry, renewal, revocation and lost devices belong to enrollment.
- **Interrupted `store`.** If the program is killed while saving, some files can remain. `load` then refuses and `store` returns `exists`. Delete that directory and start again with a new key.
