# Local installer

This step installs CurrierForge on one computer. It does not pair, sync or use the network.

Copy `profiles/windows.example.toml` or `profiles/debian.example.toml` and replace the placeholders. Keep the copy outside the clone. `profiles/vps.example.toml` is for a later step. `plan` refuses it here because its relay mode is not `none`.

```text
python deploy/setup.py plan --profile PROFILE
python deploy/setup.py apply --profile PROFILE
python deploy/setup.py doctor --profile PROFILE --local
python deploy/setup.py undo --profile PROFILE
```

Use Python 3.11 or later with SQLite support. On Debian, type `python3` instead of `python` in all four commands.

`plan` only reads. `apply` writes a private copy at `core/currierforge.py`, `manifest.json` and an empty `projects/PROJECT/store` directory inside `state_dir`. The manifest records `sync_database_created` as false. No sync database is created. Use a separate directory for each project. Both `plan` and `apply` refuse a different project with `project_mismatch`, including during an upgrade.

A second `apply` leaves a healthy installation unchanged. It preserves any edits you made to a managed file. When the reviewed core is newer and the installed file still matches the manifest, the previous bytes are kept under `previous/` before the new copy is written.

On Linux, `state_dir` is mode `0700`. On Windows, `apply` checks and repairs the access lists on the state directory, managed directories, manifest and managed files, including on repeat runs. Each list must block inheritance from its parent and grant full control only to the installing user. `doctor --local` reports a failed privacy check if these permissions change. Repairs leave ownership and parent directories alone.

Administrators and the system account can still take ownership. When running elevated, the installer also accepts the Administrators group as the default owner. Ownership alone then cannot distinguish another administrator's directory. The installer still refuses a nonempty directory without its manifest.

Use a fully absolute `state_dir` with a drive letter on Windows. The installer checks both the supplied and resolved paths. It refuses paths inside the clone, paths that overlap the default store, and paths through symbolic links or Windows junctions.

The installer refuses a UNC path, a Windows drive that is remote, unknown or missing, and a Linux path on a network or host-shared mount. A remote disk that presents itself as a local fixed disk, such as iSCSI or a network block device, is not detected.

`apply`, `doctor` and `undo` run one at a time for each `state_dir`. `plan` takes no lock. A command waits about 30 seconds for its turn, then refuses without changing anything. That limit covers only the wait, not the running command. When several commands wait, the later ones can time out even though the installer is working normally. Run them again. The lock writes no file and ends with the process.

The lock coordinates installer commands only. It does not stop a person or another program. Nobody should change anything in `state_dir` while any installer command runs, `plan` included.

On Linux the lock is on the parent of `state_dir`. Commands for other state directories under the same parent therefore wait for each other, and so does any other program that locks that directory. Your account must be able to read the parent. Choose a parent on a local disk that only accounts you trust can change, and do not move, replace or unmount it while a command runs. The lock does not protect against an account that swaps the parent.

If a first apply is killed after it creates the directories and before it writes `manifest.json`, the installer then refuses that directory. When it holds nothing you need, remove the directory yourself and run apply again.

An upgrade first records its old and new hashes as `pending` in `manifest.json`. It then replaces the backup, the core and finally `manifest.json`, which clears the record. If a step fails, apply puts the earlier files back. If it cannot, it names the file it could not restore or remove, and the record stays. Only one earlier version is kept.

If an upgrade is killed, or the record stays after a failure, run `apply` again from the same clone version. Until then, `undo` refuses and `doctor` fails. Apply finishes the upgrade only when every file matches the record and the files it already replaced belong to you and are still private. Otherwise it refuses and leaves the files alone.

If it refuses because `previous/core/currierforge.py` changed, make sure no installer command is running and nothing else is editing these files. Copy your version to a safe place outside `state_dir` first. Then compare the SHA-256 of `core/currierforge.py` with the hashes in `manifest.json`:

- **Core matches `files`, and `files` lists no backup:** move your version out, leave the backup path empty and run `apply` again.
- **Core matches `files`, and `files` lists a backup:** put back either the exact bytes of that listed backup, or a private copy whose hash matches the backup in `pending`. An empty path is refused. If you no longer have the listed backup, first check that the SHA-256 of the current core equals the backup hash in `pending`. Only then use a private copy of that core as the backup. Run `apply` again.
- **Core matches `pending`:** only a private backup whose hash matches the backup in `pending` works. An empty path and the older listed backup are both refused. Run `apply` again once it is in place.

A private copy is a regular file that your account owns, with no other hard links. On Linux its mode is `0600`. On Windows it needs the same protected, owner-only access list that the installer sets. A file you copy in normally inherits its access list instead, and `apply` refuses it.

If you do not have the required bytes, cannot make the copy private or are not sure which case applies, stop. Keep every file, including `manifest.json`, exactly as it is, and do not run `apply` or `undo` again.

Without a `pending` record, the installer never treats a file as its own because the contents match. When such a file blocks an upgrade, `apply` does not refuse. It exits 0 with `status` `ok`, lists the file in `kept` and does not upgrade. With a `pending` record that does not match, `apply` refuses and exits 2. If you placed a copy at `previous/core/currierforge.py` and `files` lists no backup, apply keeps your copy and does not upgrade until you move it elsewhere. If `files` lists a backup and you changed it, moving it is not enough. Save your version elsewhere, then put back the exact listed bytes. If you do not have them, leave everything in place and stop. An upgrade killed by an earlier draft of this installer left no record, so its files are kept as your edits.

One case cannot be told apart: during an interrupted upgrade, a private copy you place there with exactly the recorded bytes is taken for the installer's own backup.

Each file is first written beside its target under a unique name ending in `.new`. Apply deletes only the ones it created. A killed apply can leave one behind. `undo` keeps and reports it, and you can delete it when no installer command is running.

The installer acts only on a `manifest.json` with the exact files, directories and project that it writes. Otherwise `plan`, `apply` and `undo` refuse, and `doctor` fails without running the managed copy. This check does not prove who wrote the manifest.

`doctor --local` checks Python 3.11 or newer, reports that interpreter's SQLite version, and checks free space, managed hashes and directory privacy. It posts one synthetic task through the managed copy, using a disposable store under `state_dir`, and deletes that store. It does not open the project store. An optional `--body-file` supplies that task's bytes. `--paired` is refused.

If doctor is killed, a directory whose name starts with `doctor-` can remain under `state_dir`. `undo` keeps that directory and reports it.

The installer does not use `BUS_DIR` to choose where to write. It sets `BUS_DIR` only for the doctor check's own child, and points `HOME`, `USERPROFILE`, `LOCALAPPDATA` and `XDG_STATE_HOME` at that child's scratch directory. The child gets only those, the temporary directory settings and the few system variables Python needs to start. It ignores your `PYTHON` settings. If it cannot start, `doctor` reports `startup_failed` under `round_trip`.

A profile in this step has `runtime` `windows` or `linux`, `relay.mode` `none` and `memory.mode` `disabled`. `trust_anchor_ref` and every `[secrets]` value must be `env:NAME` or `file:PATH`. A file path cannot be blank. Those references are not opened and are not printed.

`undo` deletes a managed file only when its bytes still match the manifest. It keeps and reports project data, edited files and unmanaged directories, even empty ones. It retains the manifest while those items remain, so you can run `undo` again. When nothing remains, it removes `state_dir`. If any directory cannot be read, `undo` refuses and removes nothing.

If a directory cannot be removed, or a file appears there while `undo` runs, `undo` exits 1 with `status` `fail` and says why. It keeps `manifest.json`, or tries to put it back. Run `undo` again only when the message says so. It never writes over a `manifest.json` that someone else put there, and does not put its own back if `state_dir` was replaced. The message says when the manifest could not be put back. On Linux that includes a failure to set its mode to `0600`. On Windows, `undo` puts the manifest back but does not report a failure to tighten its access list. The next `apply` checks and repairs that list.

If `undo` is killed after it removes the manifest, or cannot put it back, `state_dir` can remain without a manifest. Do not assume it is empty. Make sure no installer command is running and nothing else is writing there, then list everything in it, hidden files included. Move anything you find to a safe place. `undo` refuses a directory without a manifest, and `apply` accepts one only when it is completely empty. Remove the directory yourself only after you have confirmed that it is empty.
