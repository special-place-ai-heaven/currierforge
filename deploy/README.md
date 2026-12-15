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

`apply` and `undo` run one at a time for each `state_dir`. A second command waits up to 30 seconds, then refuses. The lock writes no file and ends with the process. On Linux the installer locks the parent of `state_dir`, so your account must be able to read that parent.

If a first apply is killed after it creates the directories and before it writes `manifest.json`, the installer then refuses that directory. When it holds nothing you need, remove the directory yourself and run apply again.

An upgrade replaces the backup, then the core, then `manifest.json`. If a step fails, apply puts the earlier files back. If it cannot, it names the file it could not restore. If an upgrade is killed, or a file could not be restored, run `apply` again from the same clone version before you run `undo`. It finishes the upgrade when the files match the interrupted one exactly. Otherwise it treats them as your edits and keeps them. Only one earlier version is kept.

Each file is first written beside its target under a unique name ending in `.new`. Apply deletes only the ones it created. A killed apply can leave one behind. `undo` keeps and reports it, and you can delete it when no installer command is running.

The installer acts only on a `manifest.json` with the exact files, directories and project that it writes. Otherwise `plan`, `apply` and `undo` refuse, and `doctor` fails without running the managed copy. This check does not prove who wrote the manifest.

`doctor --local` checks Python 3.11 or newer, reports that interpreter's SQLite version, and checks free space, managed hashes and directory privacy. It posts one synthetic task through the managed copy, using a disposable store under `state_dir`, and deletes that store. It does not open the project store. An optional `--body-file` supplies that task's bytes. `--paired` is refused.

If doctor is killed, a directory whose name starts with `doctor-` can remain under `state_dir`. `undo` keeps that directory and reports it.

The installer does not use `BUS_DIR` to choose where to write. It sets `BUS_DIR` only for the doctor check's own child, and points `HOME`, `USERPROFILE`, `LOCALAPPDATA` and `XDG_STATE_HOME` at that child's scratch directory. The child gets only those, the temporary directory settings and the few system variables Python needs to start. It ignores your `PYTHON` settings. If it cannot start, `doctor` reports `startup_failed` under `round_trip`.

A profile in this step has `runtime` `windows` or `linux`, `relay.mode` `none` and `memory.mode` `disabled`. `trust_anchor_ref` and every `[secrets]` value must be `env:NAME` or `file:PATH`. A file path cannot be blank. Those references are not opened and are not printed.

`undo` deletes a managed file only when its bytes still match the manifest. It keeps and reports project data, edited files and unmanaged directories, even empty ones. It retains the manifest while those items remain, so you can run `undo` again. When nothing remains, it removes `state_dir`. If any directory cannot be read, `undo` refuses and removes nothing.
